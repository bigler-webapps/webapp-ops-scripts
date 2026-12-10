"""Tests for rsyncable database dump compression."""

import gzip
import io
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import backup


SQL = b"CREATE TABLE example (id integer);\nINSERT INTO example VALUES (1);\n"
TARGET = {"id": "db1", "name": "app", "user": "postgres", "db": "app"}


def setup_dumps(monkeypatch, tmp_path):
    monkeypatch.setattr(backup, "DUMP_DIR", tmp_path)
    monkeypatch.setattr(backup, "load_db_dump_policy", lambda: {})
    monkeypatch.setattr(backup, "discover_docker_targets", lambda: [TARGET])
    monkeypatch.setattr(backup.os, "chmod", lambda *args: None)


def test_rsyncable_dump_is_valid_gzip(monkeypatch, tmp_path):
    setup_dumps(monkeypatch, tmp_path)
    calls = []

    class Dump:
        stdout = io.BytesIO(SQL)

        def wait(self):
            return 0

    monkeypatch.setattr(backup.subprocess, "Popen", lambda *args, **kwargs: Dump())

    def run(cmd, **kwargs):
        calls.append(cmd)
        if "stdin" in kwargs:
            kwargs["stdout"].write(gzip.compress(kwargs["stdin"].read()))
        return SimpleNamespace(returncode=0)

    def check(cmd, **kwargs):
        assert cmd[:2] == ["gzip", "-t"]
        assert gzip.decompress(Path(cmd[2]).read_bytes()) == SQL
        return True, "", ""

    monkeypatch.setattr(backup.subprocess, "run", run)
    monkeypatch.setattr(backup, "run_cmd", check)
    names = backup.perform_db_dumps()
    assert calls == [["gzip", "--rsyncable", "-c"]] * 2
    assert gzip.decompress((tmp_path / names[0]).read_bytes()) == SQL


def test_missing_rsyncable_support_fails_without_dump(monkeypatch, tmp_path, capsys):
    setup_dumps(monkeypatch, tmp_path)
    monkeypatch.setattr(backup.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1))
    started = []
    monkeypatch.setattr(backup.subprocess, "Popen", lambda *a, **kw: started.append(a))
    with pytest.raises(SystemExit):
        backup.perform_db_dumps()
    assert "--rsyncable" in capsys.readouterr().out
    assert not started
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("dump_rc,gzip_rc", [(1, 0), (0, 1)])
def test_dump_or_gzip_failure_removes_temporary_file(monkeypatch, tmp_path, dump_rc, gzip_rc):
    setup_dumps(monkeypatch, tmp_path)

    class Dump:
        stdout = io.BytesIO(SQL)

        def wait(self):
            return dump_rc

    monkeypatch.setattr(backup.subprocess, "Popen", lambda *a, **kw: Dump())
    def run(cmd, **kw):
        if "stdin" in kw:
            kw["stdout"].write(gzip.compress(SQL))
        return SimpleNamespace(returncode=gzip_rc if "stdin" in kw else 0)

    monkeypatch.setattr(backup.subprocess, "run", run)
    with pytest.raises(SystemExit):
        backup.perform_db_dumps()
    assert not list(tmp_path.iterdir())


def test_no_targets_does_not_probe_gzip(monkeypatch, tmp_path):
    setup_dumps(monkeypatch, tmp_path)
    monkeypatch.setattr(backup, "discover_docker_targets", lambda: [])
    def unsupported(*args, **kwargs):
        raise AssertionError("gzip must not be probed without targets")
    monkeypatch.setattr(backup.subprocess, "run", unsupported)
    assert backup.perform_db_dumps() == []


def test_real_rsyncable_gzip_round_trip(monkeypatch, tmp_path):
    try:
        probe = subprocess.run(["gzip", "--rsyncable", "-c"], input=b"",
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
    except OSError:
        pytest.skip("gzip --rsyncable unavailable")
    if probe.returncode:
        pytest.skip("gzip --rsyncable unavailable")

    setup_dumps(monkeypatch, tmp_path)
    real_popen = subprocess.Popen

    class Dump:
        def __init__(self):
            self.stdout = tempfile.TemporaryFile()
            self.stdout.write(SQL)
            self.stdout.seek(0)

        def wait(self):
            return 0

    def popen(cmd, *args, **kwargs):
        if "pg_dump" in cmd:
            return Dump()
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(backup.subprocess, "Popen", popen)
    names = backup.perform_db_dumps()
    output = tmp_path / names[0]
    subprocess.run(["gzip", "-t", str(output)], check=True)
    assert gzip.decompress(output.read_bytes()) == SQL
