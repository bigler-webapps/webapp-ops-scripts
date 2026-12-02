"""Deadline clearance and crash persistence for hram admission."""
import multiprocessing
import os
from pathlib import Path
import pytest
import stack_recovery as recovery
if recovery.fcntl is not None:
    from test_hram_admission import admission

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
