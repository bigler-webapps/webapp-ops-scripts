"""Synthetic admission contract; no installed host paths are touched."""
import json
import multiprocessing
import os
import stat
import threading
import time
from pathlib import Path

import pytest

import stack_recovery as recovery
from test_stack_recovery import make_test_state

pytestmark = pytest.mark.skipif(recovery.fcntl is None, reason="Linux flock is required")


@pytest.fixture
def admission(tmp_path, monkeypatch):
    directory = tmp_path / "admission"
    directory.mkdir(mode=0o700)
    (tmp_path / recovery.HRAM_ENABLEMENT_NAME).write_bytes(recovery.HRAM_ENABLEMENT_CONTENT)
    directory_inode = directory.stat().st_ino
    monkeypatch.setattr(recovery, "HRAM_ADMISSION_ROOT", directory)
    original = os.fstat
    # Model root-owned ancestors in a synthetic temporary tree. Individual
    # safety tests override this model to exercise rejected metadata.
    def trusted(fd):
        info = original(fd)
        values = list(info)
        values[4] = 0
        if stat.S_ISDIR(info.st_mode) and info.st_ino != directory_inode:
            values[0] &= ~0o022
        return os.stat_result(values)
    monkeypatch.setattr(os, "fstat", trusted)
    root, lock = make_test_state(tmp_path)
    original_lstat = os.lstat
    def trusted_lstat(path, *args, **kwargs):
        info = original_lstat(path, *args, **kwargs)
        values = list(info)
        values[4] = 0
        return os.stat_result(values)
    monkeypatch.setattr(os, "lstat", trusted_lstat)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    # Reserved containers count as still running; a missing one would clear the record.
    monkeypatch.setattr(recovery._hram_admission, "_inspect_container",
                        lambda container_id: {"Id": container_id, "State": {"Running": True, "StartedAt": "start-1"}})
    return directory, root, lock


def test_unenrolled_host_preserves_writer_behavior(admission):
    directory, root, lock = admission
    (directory.parent / recovery.HRAM_ENABLEMENT_NAME).unlink()
    directory.rmdir()
    with recovery.writer_guard("other_project", lock_path=lock, state_root=root):
        pass
    with pytest.raises(recovery.RecoveryError, match="not enabled"):
        recovery.reserve_hram_admission("hram_staging", "sandbox_list", "run-1", "a" * 64, "start-1", time.time() + 1700, lock_path=lock, state_root=root)


def test_missing_binding_cannot_hide_active_reservation(admission):
    directory, root, lock = admission
    recovery.reserve_hram_admission("hram_staging", "sandbox_list", "run-1", "a" * 64, "start-1", time.time() + 1700, lock_path=lock, state_root=root)
    (directory.parent / recovery.HRAM_ENABLEMENT_NAME).unlink()
    with pytest.raises(recovery.RecoveryError, match="without enablement"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass
    assert (directory / "active.json").exists()


@pytest.mark.parametrize("damage", ["content", "writable", "symlink", "owner", "hardlink"])
def test_unsafe_enablement_denies_writer(admission, monkeypatch, damage):
    directory, root, lock = admission
    binding = directory.parent / recovery.HRAM_ENABLEMENT_NAME
    if damage == "content":
        binding.write_text("invalid")
    elif damage == "writable":
        binding.chmod(0o622)
    elif damage == "symlink":
        binding.unlink()
        binding.symlink_to(directory / "missing")
    elif damage == "hardlink":
        os.link(binding, directory.parent / "other-link")
    else:
        inode = binding.stat().st_ino
        trusted = os.fstat
        def untrusted(fd):
            info = trusted(fd)
            values = list(info)
            if info.st_ino == inode:
                values[4] = 1234
            return os.stat_result(values)
        monkeypatch.setattr(os, "fstat", untrusted)
    with pytest.raises(recovery.RecoveryError, match="enablement"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass


def test_enabled_host_missing_directory_denies_writer(admission):
    directory, root, lock = admission
    directory.rmdir()
    with pytest.raises(recovery.RecoveryError, match="directory unavailable"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass


def test_absent_marker_preserves_writer_and_recovery_barrier(admission):
    _, root, lock = admission
    with recovery.writer_guard("hram_staging", lock_path=lock, state_root=root):
        pass
    recovery._write_json(root / "apps" / "hram_staging.json", {"schema": 1, "status": "failed"})
    with pytest.raises(recovery.RecoveryError, match="recovery is required"):
        with recovery.writer_guard("hram_staging", lock_path=lock, state_root=root):
            pass


def test_active_marker_persists_and_blocks_every_writer(admission):
    directory, root, lock = admission
    deadline = time.time() + 1700
    record = recovery.reserve_hram_admission("hram_staging", "sandbox_build", "run-42", "a" * 64, "start-1", deadline, lock_path=lock, state_root=root)
    persisted = json.loads((directory / "active.json").read_text())
    assert persisted == record
    assert {key: persisted[key] for key in ("project", "operation", "operation_id", "container_id", "container_started_at", "deadline")} == {"project": "hram_staging", "operation": "sandbox_build", "operation_id": "run-42", "container_id": "a" * 64, "container_started_at": "start-1", "deadline": deadline}
    for project in ("hram_staging", "other_project", None):
        with pytest.raises(recovery.RecoveryError, match="hram operation reservation"):
            with recovery.writer_guard(project, lock_path=lock, state_root=root):
                pass
    with pytest.raises(recovery.RecoveryError):
        recovery.reserve_hram_admission("hram_production", "sandbox_list", "run-43", "a" * 64, "start-1", time.time() + 1700, lock_path=lock, state_root=root)


@pytest.mark.parametrize("project,operation,identity", [
    ("demo_staging", "sandbox_list", "run-1"),
    ("hram_staging", "shell", "run-1"),
    ("hram_staging", "sandbox_list", "../run-1"),
])
def test_invalid_reservation_identity_never_creates_marker(admission, project, operation, identity):
    directory, root, lock = admission
    with pytest.raises(recovery.RecoveryError):
        recovery.reserve_hram_admission(project, operation, identity, "a" * 64, "start-1", time.time() + 1700, lock_path=lock, state_root=root)
    assert not (directory / "active.json").exists()


@pytest.mark.parametrize("content", [b"", b"{}", b"[]",
    b'{"schema":1,"project":[],"operation":"sandbox_list","operation_id":"x"}', b"x" * 1025])
def test_corrupt_marker_denies_writers(admission, content):
    directory, root, lock = admission
    (directory / "active.json").write_bytes(content)
    with pytest.raises(recovery.RecoveryError):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass


def test_duplicate_field_in_valid_marker_denies_writer(admission):
    directory, root, lock = admission
    marker = directory / "active.json"
    record = {"schema": 3, "project": "hram_staging", "operation": "sandbox_list",
              "operation_id": "run-1", "container_id": "a" * 64,
              "container_started_at": "start-1", "deadline": 2800, "created_wall": 1000,
              "created_monotonic": 10, "boot_id": "a" * 36}
    marker.write_text(json.dumps(record))
    dir_fd = recovery._open_hram_admission_dir()
    try:
        assert recovery._read_hram_admission(dir_fd) == record
    finally:
        os.close(dir_fd)
    marker.write_text(json.dumps(record)[:-1] + ', "schema": 3}')
    with pytest.raises(recovery.RecoveryError, match="invalid hram admission marker"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass


@pytest.mark.parametrize("mode", [0o720, 0o702])
def test_writable_marker_directory_denies_writers(admission, mode):
    directory, root, lock = admission
    directory.chmod(mode)
    with pytest.raises(recovery.RecoveryError, match="unsafe hram admission directory"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass


def test_untrusted_marker_owner_and_writable_marker_are_denied(admission, monkeypatch):
    directory, root, lock = admission
    marker = directory / "active.json"
    marker.write_text('{"schema":1,"project":"hram_staging","operation":"sandbox_list","operation_id":"x"}')
    marker.chmod(0o620)
    with pytest.raises(recovery.RecoveryError, match="unsafe hram admission marker"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass
    marker.chmod(0o600)
    trusted = os.fstat
    def untrusted(fd):
        info = trusted(fd)
        values = list(info)
        if info.st_ino == marker.stat().st_ino:
            values[4] = 1234
        return os.stat_result(values)
    monkeypatch.setattr(os, "fstat", untrusted)
    with pytest.raises(recovery.RecoveryError, match="unsafe hram admission marker"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass


def test_untrusted_directory_owner_denies_writers(admission, monkeypatch):
    directory, root, lock = admission
    inode = directory.stat().st_ino
    trusted = os.fstat
    def untrusted(fd):
        info = trusted(fd)
        values = list(info)
        if info.st_ino == inode:
            values[4] = 1234
        return os.stat_result(values)
    monkeypatch.setattr(os, "fstat", untrusted)
    with pytest.raises(recovery.RecoveryError, match="unsafe hram admission directory"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass


def test_missing_directory_and_symlink_marker_deny_writers(admission):
    directory, root, lock = admission
    (directory / "active.json").symlink_to(root / "absent")
    with pytest.raises(recovery.RecoveryError, match="unsafe hram admission marker"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass
    (directory / "active.json").unlink()
    directory.rmdir()
    with pytest.raises(recovery.RecoveryError, match="directory unavailable"):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass


def test_concurrent_writers_cannot_enter_after_reservation(admission):
    _, root, lock = admission
    recovery.reserve_hram_admission("hram_staging", "launch_campaign", "run-1", "a" * 64, "start-1", time.time() + 1700, lock_path=lock, state_root=root)
    def attempt(queue):
        try:
            with recovery.writer_guard("hram_staging", lock_path=lock, state_root=root, lock_timeout=3):
                queue.put("entered")
        except recovery.RecoveryError:
            queue.put("denied")
    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    workers = [ctx.Process(target=attempt, args=(queue,)) for _ in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(5)
        assert worker.exitcode == 0
    assert [queue.get(timeout=1) for _ in workers] == ["denied"] * 3


def test_forked_writer_guard_must_acquire_kernel_lock(admission):
    _, root, lock = admission
    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    with recovery.writer_guard("demo_staging", lock_path=lock, state_root=root) as guard:
        def attempt():
            os.close(guard.fd)
            try:
                with recovery.writer_guard("demo_staging", lock_path=lock, state_root=root, lock_timeout=0):
                    queue.put("entered")
            except recovery.RecoveryError as exc:
                queue.put(str(exc))
        worker = ctx.Process(target=attempt)
        worker.start()
        worker.join(5)
        assert worker.exitcode == 0
        assert "timed out" in queue.get(timeout=1)


def test_raw_host_lock_reentry_and_other_thread_wait(admission):
    _, _, lock = admission
    results = []
    with recovery._raw_host_lock(lock):
        with pytest.raises(recovery.RecoveryError, match="cannot be reentered"):
            with recovery._raw_host_lock(lock, lock_timeout=0):
                pass
        def attempt():
            try:
                with recovery._raw_host_lock(lock, lock_timeout=0):
                    results.append("entered")
            except recovery.RecoveryError as exc:
                results.append(str(exc))
        worker = threading.Thread(target=attempt)
        worker.start()
        worker.join(5)
        assert not worker.is_alive()
        assert len(results) == 1 and "timed out" in results[0]


def _exercise_extra_writer(kind, root, lock):
    if kind == "begin":
        return recovery.begin_provisioning_reservation("run-1", lock_path=lock, state_root=root)
    if kind == "finish":
        return recovery.finish_provisioning_reservation("run-1", success=True, lock_path=lock, state_root=root)
    if kind == "reconcile":
        return recovery.reconcile_completed_maintenance_reboot(lock_path=lock, state_root=root)
    if kind == "deploy":
        tx = recovery.StagingDeployAdmission("demo_staging", "demo", "source", lock_path=lock, state_root=root)
        tx.admit()
        tx._finish()
        return
    with recovery.RecoveryTransaction("demo_staging", "demo", "op-1", "source",
                                      lock_path=lock, state_root=root,
                                      runner=lambda *args, **kwargs: pytest.fail("unexpected Docker call")):
        pass


@pytest.mark.parametrize("kind", ["begin", "finish", "reconcile", "deploy", "recovery"])
def test_waiting_extra_writer_checks_marker_under_lock(admission, monkeypatch, kind):
    directory, root, lock = admission
    # Same boot and before the deadline of the marker written below.
    monkeypatch.setattr(recovery._hram_admission, "_clock_snapshot", lambda: (1001, 2, "a" * 36))
    if kind in {"finish", "reconcile"}:
        recovery._write_json(recovery._host_reservation_path(root),
                             {"schema": 1, "run_id": "run-1", "status": "running"})
    before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    queue = ctx.Queue()
    with recovery._raw_host_lock(lock) as fd:
        def attempt():
            os.close(fd)  # Do not retain the parent's inherited lock description.
            ready.set()
            try:
                _exercise_extra_writer(kind, root, lock)
                queue.put("entered")
            except recovery.RecoveryError as exc:
                queue.put(str(exc))
        worker = ctx.Process(target=attempt)
        worker.start()
        assert ready.wait(5)
        (directory / "active.json").write_text(json.dumps({"schema": 3, "project": "hram_staging", "operation": "sandbox_list", "operation_id": "run-2",
            "container_id": "a" * 64, "container_started_at": "start-1", "deadline": 2000, "created_wall": 1000, "created_monotonic": 1, "boot_id": "a" * 36}))
    worker.join(5)
    assert worker.exitcode == 0
    assert "hram operation reservation" in queue.get(timeout=1)
    assert {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("kind", ["begin", "finish", "reconcile", "deploy", "recovery"])
@pytest.mark.parametrize("feature", ["absent_marker", "disabled"])
def test_extra_writer_without_marker_preserves_existing_admission(admission, monkeypatch, kind, feature):
    directory, root, lock = admission
    if feature == "disabled":
        (directory.parent / recovery.HRAM_ENABLEMENT_NAME).unlink()
        directory.rmdir()
    if kind == "finish":
        recovery.begin_provisioning_reservation("run-1", lock_path=lock, state_root=root)
    if kind == "recovery":
        def reached_docker(self):
            raise RuntimeError("reached existing recovery path")
        monkeypatch.setattr(recovery.RecoveryTransaction, "_load_services", reached_docker)
        with pytest.raises(RuntimeError, match="reached existing recovery path"):
            _exercise_extra_writer(kind, root, lock)
    else:
        _exercise_extra_writer(kind, root, lock)


@pytest.mark.parametrize("field,value", [
    ("deadline", "bad"), ("container_id", "bad"), ("boot_id", "bad"),
    ("operation", "bad"), ("container_started_at", ""), ("schema", 2),
])
def test_valid_schema_with_invalid_field_is_refused(admission, field, value):
    directory, root, lock = admission
    record = recovery.reserve_hram_admission("hram_staging", "sandbox_list", "run-1", "a" * 64, "start-1", time.time() + 1700, lock_path=lock, state_root=root)
    record[field] = value
    (directory / "active.json").write_text(json.dumps(record))
    with pytest.raises(recovery.RecoveryError):
        with recovery.writer_guard(None, lock_path=lock, state_root=root):
            pass
