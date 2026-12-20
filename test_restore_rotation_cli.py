"""restore.main(): the --snapshot-repository option reaches the snapshot resolution, and `latest` over an empty
family or an empty named repository is refused with exit code 1 and a message. A fake restic; no restic, no B2."""

import datetime
import subprocess
import sys

import pytest

import restic_rotation as rot
import restore
from restic_fake import FakeRestic

UTC = datetime.timezone.utc
DELIVERED = "s3:https://s3.example.test/bucket-202612/restic"
NOW = datetime.datetime(2027, 1, 5, 12, tzinfo=UTC)  # active repository restic-20270104


class Frozen(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


@pytest.fixture
def cli(monkeypatch):
    """restore.main() in-place mode up to the snapshot resolution; the Docker lookups are answered."""
    monkeypatch.setenv("RESTIC_REPOSITORY", DELIVERED)
    monkeypatch.setenv("RESTIC_PASSWORD", "x")
    monkeypatch.setattr(restore, "check_remote_version", lambda repository: True)
    monkeypatch.setattr(restore, "find_db_container_id", lambda projects: ("db-id", projects[0]))
    monkeypatch.setattr(restore, "get_db_credentials", lambda container: ("user", "db"))
    monkeypatch.setattr(restore, "datetime", Frozen)

    def run(*arguments):
        monkeypatch.setattr(sys, "argv", ["restore.py", "--app", "app", "--target-env", "staging", *arguments])
        with pytest.raises(SystemExit) as exc:
            restore.main()
        return exc.value.code
    return run


def test_the_snapshot_repository_option_reaches_the_resolution_as_repository_name(cli, monkeypatch):
    seen = {}

    def record(restic, delivered, env, now, snapshot="latest", repository_name=None, *, host=None):
        seen.update(delivered=delivered, snapshot=snapshot, repository_name=repository_name)
        raise rot.RotationError("stop here")

    monkeypatch.setattr(rot, "resolve_selection", record)
    assert cli("--snapshot", "ab12cd34", "--snapshot-repository", "restic-20261221") == 1
    assert seen == {"delivered": DELIVERED, "snapshot": "ab12cd34", "repository_name": "restic-20261221"}
    seen.clear()
    assert cli() == 1
    assert seen["repository_name"] is None and seen["snapshot"] == "latest"


@pytest.mark.parametrize("repos,arguments", [
    ({}, []),                                                          # no repository of the family exists
    ({"restic": [], "restic-20261221": [], "restic-20270104": []}, []),  # all exist and are empty
    ({"restic-20270104": []}, ["--snapshot-repository", "restic-20270104"]),  # the named repository is empty
])
def test_latest_over_an_empty_family_or_an_empty_named_repository_exits_one_with_the_message(cli, monkeypatch, capsys, repos, arguments):
    monkeypatch.setattr(subprocess, "run", FakeRestic(repos).subprocess_run)
    assert cli(*arguments) == 1
    out = capsys.readouterr().out
    assert "ERROR: no daily snapshot found in any repository" in out and "Traceback" not in out
