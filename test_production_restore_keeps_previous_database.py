"""A production import keeps the live database until the new one is proven, and puts it back on any failure."""
import contextlib
import gzip
import signal
import subprocess
from types import SimpleNamespace

import pytest

import restore
import stack_recovery as recovery
from test_restore_wm_inf_129 import CONTAINER, DB, USER, FakeChild, FakePostgres
from test_stack_recovery import FakeDocker, make_test_state

GIB = 1 << 30
PROJECT = "demo_production"
OLD_COPY = f"{DB}__prev_0123456789ab"
REAL_TRANSACTION = recovery.RecoveryTransaction


class ListingPostgres(FakePostgres):
    def run(self, args):
        if args[-1] == "SELECT datname FROM pg_database ORDER BY datname;":
            self.statements.append(args[-1])
            return "".join(f"{name}\n" for name in sorted(self.databases))
        return super().run(args)

    def copies(self):
        return sorted(name for name in self.databases if "__prev_" in name)

    def changes(self):
        return [sql for sql in self.statements if sql.startswith(("ALTER", "CREATE", "DROP", "SELECT pg_terminate"))]


class World:
    """The host as the restore sees it: one Postgres, its free disk and the three steps that can fail."""

    def __init__(self, tmp_path, monkeypatch):
        self.postgres = ListingPostgres({DB, "postgres"}, sizes={DB: 2 * GIB})
        self.free = 10 * GIB
        self.fail = None
        self.error = RuntimeError("synthetic failure")
        self.events = []
        self.dump = tmp_path / "dump.sql.gz"
        with gzip.open(self.dump, "wb") as stream:
            stream.write(b"-- synthetic dump\n" * 10)
        real_output = restore._psql_output
        monkeypatch.setattr(restore, "_psql_output",
                            lambda tx, cid, *args: self.postgres.run(args) if tx is None else real_output(tx, cid, *args))
        monkeypatch.setattr(restore, "find_db_container_id", lambda projects: (CONTAINER, PROJECT))
        monkeypatch.setattr(restore, "get_db_credentials", lambda cid: (USER, DB))
        monkeypatch.setattr(restore, "database_free_bytes", lambda cid: self.free)
        monkeypatch.setattr(restore, "stream_restore_from_local_file", self.load)
        monkeypatch.setattr(restore, "run_migrations", self.migrate)
        monkeypatch.setattr(restore, "assert_schema_healthy", self.check)

    def step(self, name):
        self.events.append(name)
        if self.fail == name:
            raise self.error

    def load(self, dump, container, user, name, tx=None):
        self.postgres.contents[name] = "half"
        self.step("import")
        self.postgres.contents[name] = "new"

    def migrate(self, project, tx=None):
        self.step("migrate")
        tx.update_phase("migration", "completed")

    def check(self, container, user, name, tx=None):
        self.step("check")
        tx.update_phase("checks", "completed")

    def restore(self, **overrides):
        args = dict(app="demo", target_env="production", dump_file=str(self.dump), operation_id="run-1",
                    auto_restart=True)
        args.update(overrides)
        return restore.mode_import_only(SimpleNamespace(**args))


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@pytest.fixture
def plain(world, monkeypatch):
    """The transaction reduced to what the restore calls, so the database behaviour is provable on every platform."""

    class Transaction:
        def __init__(self, project, app, operation_id, source, **options):
            stored = world.stored or {}
            self.pending_rollback = (stored.get("cutover") or {}).get("state") in recovery.CUTOVER_UNRESOLVED
            self.already_completed = (stored.get("operation_id") == operation_id and stored.get("status") == "completed"
                                      and stored.get("refresh") != "failed")
            self.unverified_data = world.unverified
            world.options = options
            self.record = stored if self.pending_rollback or self.already_completed else {
                "project": project, "app": app, "status": "recovery-required", "cutover": {}}
            world.events.append("transaction")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def exec_psql(self, container_id, *args, **kwargs):
            sql = args[-1]
            if sql.startswith("ALTER"):
                world.events.append("rename")
            return FakeChild(world.postgres.run(args))

        def begin_cutover(self):
            self.record["cutover"]["state"] = "running"

        def update_cutover(self, **fields):
            self.record["cutover"].update(fields)

        def mark_database_started(self):
            pass

        def update_phase(self, phase, status, error_code=None):
            self.record[phase] = status

        def stop_recovery_containers(self):
            pass

        def rollback_cutover(self, undo, *, failed_phase, check_backend_http, keep_blocked):
            undo()
            if not keep_blocked:
                self.record.update(status="completed", rollback="completed")

        def complete(self, **kwargs):
            world.events.append("complete")
            self.record["status"] = "completed"

    monkeypatch.setattr(restore.stack_recovery, "RecoveryTransaction", Transaction)
    monkeypatch.setattr(restore, "pending_repair_ids", lambda *a: [])
    world.stored = None  # the recovery record on disk
    world.unverified = False
    monkeypatch.setattr(restore.stack_recovery, "read_status", lambda project: world.stored)
    return world


def test_the_live_database_is_renamed_before_import_migration_and_check_and_the_copy_is_named(plain, capsys):
    assert plain.restore() == 0
    assert plain.events == ["transaction", "rename", "import", "migrate", "check", "complete"]
    [copy] = plain.postgres.copies()
    assert (plain.postgres.contents[DB], plain.postgres.contents[copy]) == ("new", "old")
    assert f"Kept copy of the previous database: {copy}" in capsys.readouterr().out
    assert "lock_timeout" not in plain.options, "production keeps the default wait for the recovery lock"


def test_the_dump_is_measured_uncompressed(world):
    assert restore.uncompressed_dump_bytes(world.dump) == len(b"-- synthetic dump\n" * 10)


def test_only_the_kept_copies_of_this_database_are_ever_removed(plain):
    lookalikes = {f"{DB}__prev_0123456789", f"{DB}__prev_0123456789abcd", f"{DB}__prev_0123456789AB",
                  f"{DB}__prev_zzzzzzzzzzzz", f"x{DB}__prev_0123456789ab"}
    plain.postgres.databases.update(lookalikes | {OLD_COPY})
    assert plain.restore() == 0
    assert lookalikes <= plain.postgres.databases and OLD_COPY not in plain.postgres.databases


def test_unverified_live_data_never_costs_the_older_copy(plain, capsys):
    plain.unverified = True
    plain.postgres.databases.add(OLD_COPY)
    plain.postgres.sizes[OLD_COPY] = 2 * GIB
    plain.free = 2 * GIB
    with pytest.raises(SystemExit):
        plain.restore()
    assert OLD_COPY in plain.postgres.databases and plain.postgres.changes() == []
    assert "Restore declined" in capsys.readouterr().out


@pytest.mark.parametrize("failed,error", [
    ("import", RuntimeError("partial import")),
    ("migrate", RuntimeError("migration")),
    ("check", SystemExit(1)),
    ("import", KeyboardInterrupt()),
    ("migrate", KeyboardInterrupt()),
    ("check", KeyboardInterrupt()),
])
def test_a_failure_or_interruption_after_the_rename_puts_the_old_database_back(plain, capsys, failed, error):
    plain.fail, plain.error = failed, error
    with pytest.raises(KeyboardInterrupt if isinstance(error, KeyboardInterrupt) else SystemExit):
        plain.restore()
    assert plain.postgres.databases == {DB, "postgres"} and plain.postgres.contents[DB] == "old"
    assert "complete" not in plain.events
    assert "The previous database is in place" in capsys.readouterr().out


def test_the_kept_copy_stays_until_the_next_successful_restore_removes_it(plain):
    assert plain.restore() == 0
    [first] = plain.postgres.copies()
    plain.fail = "migrate"
    with pytest.raises(SystemExit):
        plain.restore(operation_id="run-2")
    assert plain.postgres.copies() == [first], "a failed restore does not cost the older copy"
    plain.fail = None
    assert plain.restore(operation_id="run-3") == 0
    [latest] = plain.postgres.copies()
    assert latest != first


def test_the_older_copy_goes_early_only_when_its_place_is_needed(plain, capsys):
    plain.postgres.databases.add(OLD_COPY)
    plain.postgres.sizes[OLD_COPY] = 2 * GIB
    plain.free = 2 * GIB
    assert plain.restore() == 0
    assert OLD_COPY not in plain.postgres.databases and len(plain.postgres.copies()) == 1
    assert "its space is needed" in capsys.readouterr().out
    drop = next(i for i, sql in enumerate(plain.postgres.statements) if sql.startswith(f'DROP DATABASE IF EXISTS "{OLD_COPY}"'))
    assert drop < next(i for i, sql in enumerate(plain.postgres.statements) if sql.startswith("ALTER"))


def test_a_restore_that_does_not_fit_is_declined_before_any_change(plain, capsys):
    plain.postgres.databases.add(OLD_COPY)
    plain.free = GIB
    with pytest.raises(SystemExit):
        plain.restore()
    assert plain.events == [], "no transaction, so the application is never stopped"
    assert plain.postgres.changes() == []
    assert "Restore declined (insufficient_capacity)" in capsys.readouterr().out


def test_the_override_restores_without_a_kept_copy_and_says_so(plain, capsys):
    plain.free = 0
    assert plain.restore(without_kept_copy=True) == 0
    assert plain.postgres.copies() == [] and plain.postgres.contents[DB] == "new"
    assert not any(sql.startswith("ALTER") for sql in plain.postgres.statements)
    assert "Override --without-kept-copy" in capsys.readouterr().out


def test_staging_still_drops_and_imports_and_leaves_other_databases_alone(plain):
    plain.postgres.databases.add(OLD_COPY)
    plain.free = 0
    assert plain.restore(target_env="staging") == 0
    assert plain.postgres.statements == [f'DROP DATABASE IF EXISTS "{DB}" WITH (FORCE);', f'CREATE DATABASE "{DB}";']
    assert OLD_COPY in plain.postgres.databases


def test_an_interrupted_client_is_terminated_before_anything_is_put_back():
    calls = []
    child = SimpleNamespace(terminate=lambda: calls.append("terminate"), wait=lambda timeout=None: calls.append("wait"))
    with pytest.raises(KeyboardInterrupt):
        with restore.stopped_on_interruption(child):
            raise KeyboardInterrupt
    assert calls == ["terminate", "wait"]


def test_the_alias_prod_keeps_the_previous_database_as_well(plain):
    assert plain.restore(target_env="prod") == 0
    [copy] = plain.postgres.copies()
    assert (plain.postgres.contents[DB], plain.postgres.contents[copy]) == ("new", "old")


def test_without_a_live_database_an_older_copy_is_not_removed_to_make_room(plain):
    plain.postgres = ListingPostgres({"postgres", OLD_COPY}, sizes={OLD_COPY: 2 * GIB})
    plain.free = 0
    with pytest.raises(SystemExit):
        plain.restore()
    assert plain.postgres.databases == {"postgres", OLD_COPY} and plain.postgres.changes() == []


def test_a_failed_restore_without_a_live_database_stays_blocked_and_leaves_no_half_import(plain, capsys):
    plain.postgres = ListingPostgres({"postgres", OLD_COPY})
    plain.fail = "import"
    with pytest.raises(SystemExit):
        plain.restore()
    assert plain.postgres.databases == {"postgres", OLD_COPY}
    assert "Recovery is outstanding" in capsys.readouterr().out


def test_a_replay_of_a_successful_operation_reports_success_on_a_full_disk(plain):
    plain.stored = {"project": PROJECT, "app": "demo", "operation_id": "run-1", "status": "completed",
                    "refresh": "succeeded"}
    plain.free = 0
    assert plain.restore() == 0
    assert plain.events == ["transaction"] and plain.postgres.changes() == []


@pytest.mark.parametrize("operation_id,refresh", [("run-0", "succeeded"), ("run-1", "failed")])
def test_a_full_disk_declines_another_or_a_failed_operation(plain, capsys, operation_id, refresh):
    plain.stored = {"project": PROJECT, "app": "demo", "operation_id": operation_id, "status": "completed",
                    "refresh": refresh}
    plain.free = 0
    with pytest.raises(SystemExit):
        plain.restore()
    assert plain.events == [] and "Restore declined" in capsys.readouterr().out


def test_an_interrupted_restore_is_put_back_before_a_full_disk_declines_the_new_one(plain, capsys):
    plain.postgres.databases.add(OLD_COPY)
    plain.postgres.contents.update({DB: "half", OLD_COPY: "old"})
    plain.stored = {"project": PROJECT, "app": "demo", "operation_id": "killed", "status": "recovery-required",
                    "cutover": {"state": "running", "database_previous": OLD_COPY, "database_had_live": True,
                                "database_swap": "imported"}}
    plain.free = 0
    with pytest.raises(SystemExit):
        plain.restore()
    assert plain.postgres.databases == {DB, "postgres"} and plain.postgres.contents[DB] == "old"
    assert "Restore declined" in capsys.readouterr().out


def test_a_copy_that_cannot_be_removed_is_named_and_does_not_fail_the_restore(plain, monkeypatch, capsys):
    plain.postgres.databases.add(OLD_COPY)
    run = plain.postgres.run

    def refuse_the_drop(args):
        if args[-1].startswith(f'DROP DATABASE IF EXISTS "{OLD_COPY}"'):
            raise RuntimeError("database command failed")
        return run(args)

    monkeypatch.setattr(plain.postgres, "run", refuse_the_drop)
    assert plain.restore() == 0
    out = capsys.readouterr().out
    assert "could not be removed" in out and f"still present: {OLD_COPY}" in out
    assert OLD_COPY in plain.postgres.databases and plain.postgres.contents[DB] == "new"


@pytest.fixture
def interrupting_signals():
    """Every interrupt signal raises, so a signal that is not held cuts the code under test short."""
    def interrupt(signum, frame):
        raise KeyboardInterrupt

    numbers = [getattr(signal, name) for name in ("SIGINT", "SIGHUP", "SIGTERM") if hasattr(signal, name)]
    previous = {number: signal.signal(number, interrupt) for number in numbers}

    def send():
        for number in numbers:
            signal.raise_signal(number)

    yield SimpleNamespace(send=send, assert_restored=lambda: [signal.getsignal(n) for n in numbers] == [interrupt] * len(numbers))
    for number, handler in previous.items():
        signal.signal(number, handler)


def test_a_second_interruption_does_not_keep_a_hanging_client_alive(interrupting_signals):
    calls = []

    def wait(timeout=None):
        calls.append("wait")
        if len(calls) == 2:
            interrupting_signals.send()
            raise subprocess.TimeoutExpired("psql", timeout)

    child = SimpleNamespace(terminate=lambda: calls.append("terminate"), wait=wait, kill=lambda: calls.append("kill"))
    with pytest.raises(KeyboardInterrupt):
        with restore.stopped_on_interruption(child):
            raise KeyboardInterrupt
    assert calls == ["terminate", "wait", "kill", "wait"]
    assert interrupting_signals.assert_restored()


def test_a_second_interruption_does_not_stop_the_rollback_half_way(plain, monkeypatch, interrupting_signals):
    run = plain.postgres.run
    interrupted = []

    def interrupt_the_rename_back(args):
        if args[-1].startswith("ALTER") and args[-1].endswith(f'RENAME TO "{DB}";'):
            interrupted.append(args[-1])
            interrupting_signals.send()
        return run(args)

    monkeypatch.setattr(plain.postgres, "run", interrupt_the_rename_back)
    plain.fail, plain.error = "migrate", KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        plain.restore()
    assert interrupted, "the signals arrived during the rename back"
    assert plain.postgres.databases == {DB, "postgres"} and plain.postgres.contents[DB] == "old"
    assert interrupting_signals.assert_restored()


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="SIGHUP does not exist here")
def test_a_hangup_unwinds_like_ctrl_c_and_the_earlier_handler_comes_back():
    previous = signal.signal(signal.SIGHUP, signal.SIG_DFL)
    try:
        with pytest.raises(KeyboardInterrupt):
            with restore.hangup_as_interrupt():
                signal.raise_signal(signal.SIGHUP)
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_DFL
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        with restore.hangup_as_interrupt():
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
            signal.raise_signal(signal.SIGHUP)
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


@pytest.mark.parametrize("client", ["import", "migration"])
def test_an_interrupted_import_or_migration_client_is_terminated(tmp_path, monkeypatch, client):
    calls = []

    def wait(timeout=None):
        calls.append("wait")
        if timeout is None:
            raise KeyboardInterrupt

    child = SimpleNamespace(wait=wait, terminate=lambda: calls.append("terminate"))
    tx = SimpleNamespace(exec_psql=lambda *a, **k: child, run_migrations=lambda **k: child,
                         update_phase=lambda *a, **k: None)
    monkeypatch.setattr(restore.subprocess, "Popen", lambda *a, **k: SimpleNamespace(stdout=None, stderr=None))
    dump = tmp_path / "dump.sql.gz"
    dump.write_bytes(b"")
    with pytest.raises(KeyboardInterrupt):
        if client == "import":
            restore.stream_restore_from_local_file(dump, CONTAINER, USER, DB, tx=tx)
        else:
            restore.run_migrations(PROJECT, tx=tx)
    assert calls == ["wait", "terminate", "wait"]


# With the real recovery transaction: what happens to the application and its barrier.
needs_flock = pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")


@pytest.fixture
def host(world, tmp_path, monkeypatch):
    root, lock = make_test_state(tmp_path)
    docker = FakeDocker()

    class Transaction(REAL_TRANSACTION):
        def __init__(self, project, app, operation_id, source, **options):
            super().__init__(project, app, operation_id, source, lock_path=lock, state_root=root, runner=docker, **options)

        def exec_psql(self, container_id, *args, **kwargs):
            return FakeChild(world.postgres.run(args))

    real_status, real_repairs = recovery.read_status, recovery.pending_repairs
    monkeypatch.setattr(recovery, "RecoveryTransaction", Transaction)
    monkeypatch.setattr(recovery, "read_status", lambda project, state_root=root: real_status(project, state_root))
    monkeypatch.setattr(recovery, "pending_repairs",
                        lambda project, app, source=None, state_root=root: real_repairs(project, app, source, state_root))
    world.root, world.docker, world.transaction = root, docker, Transaction
    world.running = lambda: docker.items["be1111111111"]["State"]["Running"]
    world.status = lambda: real_status(PROJECT, root)
    world.gate = lambda: recovery.read_startup_gate(PROJECT, root)["gate"]
    world.open_repairs = lambda: real_repairs(PROJECT, "demo", "manual", root)
    return world


@needs_flock
def test_the_application_runs_on_the_old_data_after_a_failed_restore_and_a_later_success_closes_the_repair(host):
    host.fail = "migrate"
    with pytest.raises(SystemExit):
        host.restore(origin_run_id="7", origin_attempt="1")
    assert host.running() and host.gate() == "open" and host.postgres.contents[DB] == "old"
    assert (host.status()["status"], host.status()["refresh"]) == ("completed", "failed")
    assert host.open_repairs()
    host.fail = None
    assert host.restore(operation_id="run-2") == 0
    assert host.running() and host.postgres.contents[DB] == "new" and host.open_repairs() == []


@needs_flock
def test_a_missing_copy_keeps_the_application_blocked_and_says_so(host, monkeypatch, capsys):
    def lose_the_copy(project, tx=None):
        for name in host.postgres.copies():
            host.postgres.databases.remove(name)
        raise RuntimeError("migration")

    monkeypatch.setattr(restore, "run_migrations", lose_the_copy)
    with pytest.raises(SystemExit):
        host.restore()
    assert not host.running() and host.gate() == "blocked"
    assert host.status()["cutover"]["state"] == "rollback_failed"
    assert "Recovery is outstanding" in capsys.readouterr().out


@needs_flock
def test_data_that_was_never_verified_is_put_back_but_the_application_stays_blocked(host):
    host.fail = "import"
    with pytest.raises(SystemExit):
        host.restore(without_kept_copy=True)
    for operation in ("run-2", "run-3"):
        with pytest.raises(SystemExit):
            host.restore(operation_id=operation)
        assert host.postgres.databases == {DB, "postgres"} and host.postgres.contents[DB] == "half"
        assert not host.running() and host.gate() == "blocked"
        assert host.status()["status"] == "recovery-required"


@needs_flock
def test_a_killed_restore_is_put_back_by_the_next_run_before_it_starts_its_own(host):
    with contextlib.suppress(RuntimeError):
        with host.transaction(PROJECT, "demo", "killed-1", "manual", expected_final="preserve") as tx:
            tx.begin_cutover()
            restore.swap_in_database(tx, host.dump, CONTAINER, USER, DB, restore.previous_database_name(DB, "killed-1"))
            raise RuntimeError("the process is gone")
    assert host.status()["cutover"]["state"] == "running" and not host.running()
    host.fail = "import"  # the new run fails as well: what remains must be the data from before the killed one
    with pytest.raises(SystemExit):
        host.restore()
    assert host.postgres.databases == {DB, "postgres"} and host.postgres.contents[DB] == "old"
    assert host.running() and host.gate() == "open"
