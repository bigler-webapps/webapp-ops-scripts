"""Hardening of the rotation reads: the active repository first for a short id, the total read budget,
snapshot ids as data, and no repository URL in logs. A fake restic; no restic, no B2."""

import datetime
import subprocess
import types

import pytest

import backup
import restic_rotation as rot
import verify_backup as vb
from restic_fake import FakeRestic, snap

UTC = datetime.timezone.utc
DELIVERED = "s3:https://s3.example.test/bucket-202612/restic"
NOW = datetime.datetime(2027, 1, 5, 12, tzinfo=UTC)  # active repository restic-20270104


class Frozen(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def sid(prefix):
    return prefix.ljust(64, "0")


OLD, NEWEST = sid("aa11"), sid("bb22")


def env():
    return {"RESTIC_REPOSITORY": DELIVERED, "RESTIC_PASSWORD": "x"}


@pytest.fixture
def restic(monkeypatch):
    fake = FakeRestic({
        "restic": [snap(sid("1e9a"), "2026-12-10T03:00:00Z")],
        "restic-20261221": [snap(OLD, "2026-12-30T03:00:00Z")],
        "restic-20270104": [snap(NEWEST, "2027-01-04T03:00:00Z")],
    })
    monkeypatch.setattr(subprocess, "run", fake.subprocess_run)
    monkeypatch.setattr(vb, "datetime", Frozen)
    return fake


# --- A short id is looked up in the active repository first -----------------------------

def test_a_short_id_found_in_the_active_repository_is_accepted_while_an_older_one_is_unreadable(restic):
    restic.unreadable = {"restic"}
    e = env()
    assert vb.get_target_snapshot(e, "h1", NEWEST[:8])[0] == NEWEST
    assert e["RESTIC_REPOSITORY"] == DELIVERED + "-20270104"
    assert [name for name, _ in restic.calls] == ["restic-20270104"]  # no other repository was read


def test_a_short_id_not_in_the_active_repository_is_refused_while_an_older_one_is_unreadable(restic):
    restic.unreadable = {"restic"}
    with pytest.raises(rot.RotationError, match="--snapshot-repository"):
        vb.get_target_snapshot(env(), "h1", OLD[:8])


def test_an_id_held_by_the_active_and_another_repository_uses_the_active_one(restic):
    restic.repos["restic"].append(snap(NEWEST, "2026-12-01T03:00:00Z"))
    restic.unreadable = {"restic-20261221"}
    e = env()
    assert vb.get_target_snapshot(e, "h1", NEWEST[:8])[0] == NEWEST
    assert e["RESTIC_REPOSITORY"] == DELIVERED + "-20270104"
    assert [name for name, _ in restic.calls] == ["restic-20270104"]


def test_an_unreadable_active_repository_is_never_skipped_for_an_id(restic):
    restic.unreadable = {"restic-20270104"}
    with pytest.raises(rot.RotationError, match="active repository 'restic-20270104' cannot be read"):
        vb.get_target_snapshot(env(), "h1", OLD)
    assert [name for name, _ in restic.calls] == ["restic-20270104"]


def test_an_id_not_in_the_readable_active_repository_is_searched_in_all_candidates(restic):
    e = env()
    assert vb.get_target_snapshot(e, "h1", OLD[:8])[0] == OLD and e["RESTIC_REPOSITORY"] == DELIVERED + "-20261221"
    assert [name for name, _ in restic.calls] == ["restic-20270104", "restic", "restic-20261221", "restic-20270104"]


# --- Total budget for the candidate reads -----------------------------------------------

def test_candidates_not_read_before_the_total_budget_ran_out_are_unreadable_never_missing(monkeypatch):
    fake = FakeRestic({"restic": [], "restic-20261221": []})  # the two newer candidates would answer "missing"
    monkeypatch.setattr(subprocess, "run", fake.subprocess_run)
    ticks = iter(range(0, 10_000, 400))  # every clock reading is 400 s later: 0 (start), 400, 800, then 1200 > 900
    reads = rot.read_candidates("restic", DELIVERED, {}, datetime.datetime(2027, 1, 20, tzinfo=UTC), clock=lambda: next(ticks))
    assert rot.TOTAL_READ_BUDGET_SECONDS == 15 * 60
    assert [(r.name, r.status) for r in reads] == [("restic", rot.OK), ("restic-20261221", rot.OK),
                                                   ("restic-20270104", rot.UNREADABLE), ("restic-20270118", rot.UNREADABLE)]
    assert reads[2].detail == reads[3].detail == "time budget exhausted"
    assert [name for name, _ in fake.calls] == ["restic", "restic-20261221"]  # nothing read after the budget
    with pytest.raises(rot.RotationError):
        rot.forget_plan(reads)


# --- Snapshot ids are data --------------------------------------------------------------

@pytest.mark.parametrize("bad", ["--keep-last", "-f", "a b", "abc\n", "a;b", "", "ab/cd", "١٢"])
def test_a_snapshot_id_that_is_not_alphanumeric_makes_the_repository_unreadable(monkeypatch, bad):
    listing = '[{"id": %s, "time": "2027-01-01T03:00:00Z", "tags": ["daily"]}]' % __import__("json").dumps(bad)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, listing, ""))
    assert rot.read_repository("restic", DELIVERED, {}).status == rot.UNREADABLE


@pytest.mark.parametrize("good", ["s1", "a" * 64, "0123456789abcdefABCDEF"])
def test_restic_style_and_test_ids_stay_valid(good):
    assert rot.parse_snapshots('[{"id": "%s", "time": "2027-01-01T03:00:00Z"}]' % good)[0]["id"] == good


def test_a_hostile_id_never_reaches_a_forget(monkeypatch, capsys):
    fake = FakeRestic({"restic-20270104": [snap("--keep-last", "2027-01-01T03:00:00Z"), snap(sid("a"), "2027-01-02T03:00:00Z")]})
    monkeypatch.setattr(subprocess, "run", fake.subprocess_run)
    monkeypatch.setattr(backup, "run_cmd", fake.run_cmd)
    assert backup.b2_retention(DELIVERED, NOW) is False
    assert fake.commands("forget") == []
    assert "nothing forgotten" in capsys.readouterr().out


# --- No repository URL in logs ----------------------------------------------------------

LEAKY_STDERR = ("Fatal: unable to open config file: Stat: Access Denied.\nIs there a repository at the following location?\n"
                "s3:https://KEYID123:SECRET456@private-host.example/bucket/restic")


def test_the_failure_detail_replaces_a_repository_url_with_a_placeholder(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", LEAKY_STDERR))
    read = rot.read_repository("restic", DELIVERED, {})
    assert read.status == rot.UNREADABLE and "<repository>" in read.detail
    for secret in ("KEYID123", "SECRET456", "private-host", "bucket/restic"):
        assert secret not in read.detail


def test_a_url_is_replaced_before_the_detail_is_truncated(monkeypatch):
    stderr = "x" * 190 + " s3:https://KEYID123:SECRET456@private-host.example/bucket/restic"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", stderr))
    detail = rot.read_repository("restic", DELIVERED, {}).detail
    assert len(detail) <= 200 and "KEYID123" not in detail and "SECRET456" not in detail and "s3:https" not in detail


def test_b2_repo_ready_fails_without_the_url_or_credentials(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", LEAKY_STDERR))
    monkeypatch.setattr(backup, "run_cmd", lambda *a, **k: pytest.fail("restic init must not run"))
    with pytest.raises(SystemExit):
        backup.b2_repo_ready({"RESTIC_REPOSITORY": "s3:https://KEYID123:SECRET456@private-host.example/bucket/restic-20270104"})
    out = capsys.readouterr().out
    assert "cannot be read" in out and "not initialising" in out
    for secret in ("KEYID123", "SECRET456", "private-host"):
        assert secret not in out
