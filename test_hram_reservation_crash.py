"""Deadline clearance, removal by readers and crash persistence for hram admission."""
import errno
import json
import multiprocessing
import os
from pathlib import Path
import pytest
import stack_recovery as recovery
if recovery.fcntl is not None:
    from test_hram_admission import _exercise_extra_writer, admission

helper = recovery._hram_admission
CONTAINER = "a" * 64
BOOT = "a" * 36

@pytest.fixture
def record():
    return {"container_id": CONTAINER, "deadline": 2800, "created_wall": 1000,
            "created_monotonic": 10, "boot_id": BOOT, "container_started_at": "start-1"}


def test_deadline_requires_margin_and_monotonic_elapsed(record, monkeypatch):
    monkeypatch.setattr(helper, "_inspect_container", lambda _: {"Id": CONTAINER, "State": {"Running": True, "StartedAt": "start-1"}})
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (2860, 1870, BOOT))
    assert not helper._clearance(recovery, record)
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (2861, 1871, BOOT))
    assert helper._clearance(recovery, record)
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (9000, 11, BOOT))
    assert not helper._clearance(recovery, record)


@pytest.mark.parametrize("inspection", [None, {"Id": CONTAINER, "State": {"Running": True, "StartedAt": "start-2"}},
                                      {"Id": CONTAINER, "State": {"Running": False, "StartedAt": "start-1"}}])
def test_verified_container_change_clears(record, monkeypatch, inspection):
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1001, 11, BOOT))
    monkeypatch.setattr(helper, "_inspect_container", lambda _: inspection)
    assert helper._clearance(recovery, record)


def test_observation_alone_does_not_clear(record, monkeypatch):
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1001, 11, BOOT))
    monkeypatch.setattr(helper, "_inspect_container", lambda _: {"Id": CONTAINER, "State": {"Running": True, "StartedAt": "start-1"}, "ExitCode": 0})
    assert not helper._clearance(recovery, record)


def test_ambiguous_inspect_and_clock_regression_keep_record(record, monkeypatch):
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1001, 11, BOOT))
    def fail(_):
        raise OSError("inspect failed")
    monkeypatch.setattr(helper, "_inspect_container", fail)
    assert not helper._clearance(recovery, record)
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (971, 11, BOOT))
    monkeypatch.setattr(helper, "_inspect_container", lambda _: None)
    assert not helper._clearance(recovery, record)


@pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")
def test_crashed_owner_blocks_writer_and_release_rechecks(admission, monkeypatch):
    directory, root, lock = admission
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1000, 10, BOOT))
    ctx = multiprocessing.get_context("fork")
    def owner():
        recovery.reserve_hram_admission("hram_staging", "sandbox_list", "run-1", CONTAINER, "start-1", 2800,
                                        lock_path=lock, state_root=root)
        os._exit(0)
    process = ctx.Process(target=owner)
    process.start()
    process.join(5)
    assert process.exitcode == 0
    with pytest.raises(recovery.RecoveryError, match="reservation"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1001, 11, BOOT))
    monkeypatch.setattr(helper, "_inspect_container", lambda _: {"Id": CONTAINER, "State": {"Running": True, "StartedAt": "start-1"}})
    assert not recovery.release_hram_admission(lock_path=lock)
    assert (directory / "active.json").exists()
    monkeypatch.setattr(helper, "_inspect_container", lambda _: None)
    assert recovery.check_hram_clearance(lock_path=lock)
    assert (directory / "active.json").exists()
    assert recovery.release_hram_admission(lock_path=lock)
    assert not (directory / "active.json").exists()


def test_small_clock_skew_reaches_container_inspection(record, monkeypatch):
    inspected = []
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1000, 11, BOOT))
    monkeypatch.setattr(helper, "_inspect_container", lambda container_id: inspected.append(container_id))
    assert helper._clearance(recovery, record)
    assert inspected == [CONTAINER]


def test_boot_change_and_same_boot_regression(record, monkeypatch):
    monkeypatch.setattr(helper, "_inspect_container", lambda _: pytest.fail("inspection must not run"))
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (5, 1, "b" * 36))
    assert helper._clearance(recovery, record)
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (971, 11, BOOT))
    assert not helper._clearance(recovery, record)
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1001, 9, BOOT))
    assert not helper._clearance(recovery, record)


@pytest.mark.parametrize("status,body,expected", [
    (500, b"error", False), (200, b"not json", False),
    (200, b'{"Id":"' + b"b" * 64 + b'","State":{"Running":true,"StartedAt":"start-2"}}', False),
    (404, b"not found", True),
    (200, b'{"Id":"' + b"a" * 64 + b'","State":{"Running":true,"StartedAt":"start-1"}}', False),
    (200, b'{"Id":"' + b"a" * 64 + b'","State":{"Running":true,"StartedAt":"start-2"}}', True),
    (200, b'{"Id":"' + b"a" * 64 + b'","State":{"Running":false,"StartedAt":"start-1"}}', True),
    (200, b'{"Id":"' + b"a" * 64 + b'","State":{"Running":false}}', False),
])
def test_inspect_http_transport_validation(record, monkeypatch, status, body, expected):
    import io
    requests = []
    class FakeSocket:
        def settimeout(self, timeout):
            pass
        def connect(self, address):
            assert address == "/var/run/docker.sock"
        def sendall(self, data):
            requests.append(data)
        def makefile(self, mode):
            return io.BytesIO(b"HTTP/1.1 " + str(status).encode() + b" response\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        def close(self):
            pass
    monkeypatch.setattr(helper.socket, "socket", lambda *args: FakeSocket())
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1001, 11, BOOT))
    assert helper._clearance(recovery, record) is expected
    assert requests and requests[0].startswith(("GET /v1.41/containers/" + CONTAINER + "/json HTTP/1.1\r\n").encode())


PAST_DEADLINE = (2861, 1871, BOOT)
BEFORE_DEADLINE = (1001, 11, BOOT)


def _reserve(root, lock, operation_id="run-1", deadline=2800):
    return recovery.reserve_hram_admission("hram_staging", "sandbox_list", operation_id, CONTAINER, "start-1", deadline,
                                           lock_path=lock, state_root=root)


@pytest.fixture
def reserved(admission, monkeypatch):
    directory, root, lock = admission
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: (1000, 10, BOOT))
    _reserve(root, lock)
    return directory / "active.json", root, lock


@pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")
@pytest.mark.parametrize("kind", ["writer", "restart", "begin", "finish", "reconcile", "deploy", "recovery"])
def test_locked_reader_removes_cleared_record_without_relocking(reserved, monkeypatch, kind):
    marker, root, lock = reserved
    if kind == "finish":
        recovery._write_json(recovery._host_reservation_path(root),
                             {"schema": 1, "run_id": "run-1", "status": "running"})
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: PAST_DEADLINE)
    acquired = []
    flock = recovery.fcntl.flock
    def flock_once(fd, operation):
        if acquired:
            pytest.fail("host lock acquired twice")
        acquired.append(fd)
        flock(fd, operation)
    monkeypatch.setattr(recovery.fcntl, "flock", flock_once)
    if kind == "writer":
        with recovery.writer_guard("demo_staging", lock_path=lock, state_root=root):
            assert not marker.exists()
    elif kind == "restart":
        with recovery.automatic_restart_guard("demo_staging", lock_path=lock, state_root=root):
            assert not marker.exists()
    elif kind == "recovery":
        def reached_docker(self):
            raise RuntimeError("reached existing recovery path")
        monkeypatch.setattr(recovery.RecoveryTransaction, "_load_services", reached_docker)
        with pytest.raises(RuntimeError, match="reached existing recovery path"):
            _exercise_extra_writer(kind, root, lock)
    else:
        _exercise_extra_writer(kind, root, lock)
    assert not marker.exists()
    assert len(acquired) == 1


@pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")
@pytest.mark.parametrize("clock,container_gone", [
    (BEFORE_DEADLINE, False),
    ((2861, 11, BOOT), False),  # wall clock jumped past the deadline, monotonic did not
    ((971, 11, BOOT), True),    # wall clock behind monotonic: no evidence counts
])
def test_uncleared_record_refuses_writers_and_new_reservations(reserved, monkeypatch, clock, container_gone):
    marker, root, lock = reserved
    before = marker.read_bytes()
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: clock)
    if container_gone:
        monkeypatch.setattr(helper, "_inspect_container", lambda _: None)
    with pytest.raises(recovery.RecoveryError, match="reservation is active"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass
    with pytest.raises(recovery.RecoveryError, match="reservation is active"):
        _reserve(root, lock, "run-2", deadline=clock[0] + 1700)
    assert marker.read_bytes() == before


@pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")
def test_new_reservation_replaces_cleared_record(reserved, monkeypatch):
    marker, root, lock = reserved
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: PAST_DEADLINE)
    record = _reserve(root, lock, "run-2", deadline=PAST_DEADLINE[0] + 1700)
    assert record["operation_id"] == "run-2"
    assert json.loads(marker.read_text()) == record


@pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")
@pytest.mark.parametrize("clock,inspection", [
    ((1001, 11, "b" * 36), {"Id": CONTAINER, "State": {"Running": True, "StartedAt": "start-1"}}),
    (BEFORE_DEADLINE, None),
    (BEFORE_DEADLINE, {"Id": CONTAINER, "State": {"Running": True, "StartedAt": "start-2"}}),
], ids=["boot-changed", "container-gone", "container-restarted"])
def test_locked_reader_removes_record_cleared_before_deadline(reserved, monkeypatch, clock, inspection):
    marker, root, lock = reserved
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: clock)
    monkeypatch.setattr(helper, "_inspect_container", lambda _: inspection)
    with recovery.writer_guard("demo_staging", lock_path=lock, state_root=root):
        assert not marker.exists()


@pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")
def test_cleared_record_stays_without_lock_statement_or_root(reserved, monkeypatch):
    marker, root, _ = reserved
    before = marker.read_bytes()
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: PAST_DEADLINE)
    with pytest.raises(recovery.RecoveryError, match="reservation is active"):
        recovery.admit_writer("demo_staging", root)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(recovery.RecoveryError, match="reservation is active"):
        recovery.admit_writer("demo_staging", root, _host_lock_held=True)
    assert marker.read_bytes() == before


@pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")
@pytest.mark.parametrize("failing_call", ["unlink", "fsync"])
def test_failed_removal_keeps_writer_refused(reserved, monkeypatch, failing_call):
    marker, root, lock = reserved
    before = marker.read_bytes()
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: PAST_DEADLINE)
    real_unlink, real_fsync = os.unlink, os.fsync
    admission_dirs, injected = [], []
    def fail():
        injected.append(failing_call)
        raise OSError(errno.EROFS, "read-only file system")
    def unlink(path, *, dir_fd=None):
        if path == "active.json" and dir_fd is not None:
            admission_dirs.append(dir_fd)
            if failing_call == "unlink":
                fail()
        real_unlink(path, dir_fd=dir_fd)
    def fsync(fd):
        if failing_call == "fsync" and fd in admission_dirs:
            fail()
        real_fsync(fd)
    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(recovery.RecoveryError, match="could not be removed"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pytest.fail("writer continued")
    assert injected == [failing_call]
    if failing_call == "unlink":
        assert marker.read_bytes() == before


@pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")
@pytest.mark.parametrize("failing_call,expected", [("open", recovery.RecoveryError), ("read", OSError)])
def test_unreadable_record_keeps_writer_refused(reserved, monkeypatch, failing_call, expected):
    marker, root, lock = reserved
    before = marker.read_bytes()
    monkeypatch.setattr(helper, "_clock_snapshot", lambda: PAST_DEADLINE)
    real_open, real_read = os.open, os.read
    marker_fds, injected = [], []
    def fail():
        injected.append(failing_call)
        raise OSError(errno.EIO, "input/output error")
    def open_(path, flags, mode=0o777, *, dir_fd=None):
        is_marker = path == "active.json" and dir_fd is not None
        if is_marker and failing_call == "open":
            fail()
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if is_marker:
            marker_fds.append(fd)
        return fd
    def read(fd, size):
        if failing_call == "read" and fd in marker_fds:
            fail()
        return real_read(fd, size)
    monkeypatch.setattr(os, "open", open_)
    monkeypatch.setattr(os, "read", read)
    with pytest.raises(expected):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pytest.fail("writer continued")
    assert injected == [failing_call]
    assert marker.read_bytes() == before


@pytest.mark.parametrize("damage", ["missing", "mismatch"])
def test_helper_import_failure_in_temporary_copy(tmp_path, damage):
    import shutil
    import subprocess
    import sys
    source = Path(recovery.__file__).parent
    shutil.copyfile(source / "stack_recovery.py", tmp_path / "stack_recovery.py")
    if damage == "mismatch":
        (tmp_path / "hram_admission_v1.py").write_text("# incorrect helper\n")
    command = [sys.executable, "-I", "-B", "-c",
               "import importlib.util,sys; p=sys.argv[1]; spec=importlib.util.spec_from_file_location('stack_recovery',p); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)",
               str(tmp_path / "stack_recovery.py")]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0
    assert "ImportError: required hram admission helper " + ("unavailable" if damage == "missing" else "hash mismatch") in result.stderr
