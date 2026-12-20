"""The consumers of the rotated B2 repositories over a fake restic: backup (initialisation and retention),
restore and verification (snapshot selection across repositories)."""

import datetime
import subprocess
import types
from pathlib import PurePosixPath

import pytest

import backup
import restic_rotation as rot
import restore
import staging_set_snapshot as staging
import verify_backup as vb
from restic_fake import FakeRestic, snap

UTC = datetime.timezone.utc
DELIVERED = "s3:https://s3.example.test/bucket-202612/restic"
PASSWORD = "pw-that-must-not-be-printed"


def at(year, month, day, hour=0):
    return datetime.datetime(year, month, day, hour, tzinfo=UTC)


NOW = at(2027, 1, 5, 12)  # active repository restic-20270104


class Frozen(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def sid(prefix):
    return prefix.ljust(64, "0")


# --- backup: initialisation -------------------------------------------------------------

def run_b2(monkeypatch, fake, now):
    floor = []  # repository commands that had run when the version floor ran
    monkeypatch.setattr(subprocess, "run", fake.subprocess_run)
    monkeypatch.setattr(backup, "run_cmd", fake.run_cmd)
    monkeypatch.setattr(backup, "require_b2_version", lambda binary: floor.append(len(fake.calls)))
    monkeypatch.setattr(backup, "RESTIC_PASSWORD", PASSWORD)
    monkeypatch.setattr(backup, "DUMP_DIR", PurePosixPath("/srv/backups"))  # the path the fake snapshots default to
    monkeypatch.setattr(backup.os, "uname", lambda: types.SimpleNamespace(nodename="h1"), raising=False)
    return backup.run_restic(DELIVERED, "B2", now=now), floor


def test_the_first_backup_of_a_period_initialises_that_repository_once(monkeypatch, capsys):
    fake = FakeRestic({"restic": [snap(sid("a"), "2026-12-19T03:00:00Z")], "restic-20261221": [snap(sid("b"), "2026-12-30T03:00:00Z")]},
                      now_iso="2027-01-04T03:00:00.000000000+00:00")

    (ok, snapshot_id), floor = run_b2(monkeypatch, fake, at(2027, 1, 4, 3))

    assert (ok, snapshot_id, floor) == (True, "00000001", [0])  # the version floor came before any repository command
    assert [name for name, args in fake.calls if args == ["init"]] == ["restic-20270104"]
    verbs = [args[0] for name, args in fake.calls if name == "restic-20270104"]
    assert verbs.index("init") < verbs.index("backup")
    assert [name for name, args in fake.calls if args[0] == "backup"] == ["restic-20270104"]
    out = capsys.readouterr().out
    assert "B2: repository restic-20270104" in out and PASSWORD not in out

    fake.now_iso = "2027-01-05T03:00:00.000000000+00:00"  # the next night: the repository exists now
    (ok, snapshot_id), _ = run_b2(monkeypatch, fake, at(2027, 1, 5, 3))
    assert (ok, snapshot_id) == (True, "00000002")
    assert len(fake.commands("init")) == 1


def test_an_existing_period_repository_is_never_initialised(monkeypatch):
    fake = FakeRestic({"restic-20270104": []})  # existing but empty is not missing
    (ok, _), _ = run_b2(monkeypatch, fake, at(2027, 1, 5, 3))
    assert ok and fake.commands("init") == [] and len(fake.commands("backup")) == 1


def test_an_unreadable_active_repository_is_never_initialised(monkeypatch, capsys):
    fake = FakeRestic({"restic-20270104": [snap(sid("a"), "2027-01-04T03:00:00Z")]}, unreadable={"restic-20270104"})
    with pytest.raises(SystemExit):
        run_b2(monkeypatch, fake, at(2027, 1, 5, 3))
    assert fake.commands("init") == [] and fake.commands("backup") == []
    assert "cannot be read" in capsys.readouterr().out


def test_before_the_anchor_the_backup_stays_in_the_legacy_repository(monkeypatch, capsys):
    fake = FakeRestic({"restic": [snap(sid("a"), "2026-12-19T03:00:00Z")]}, now_iso="2026-12-20T03:00:00.000000000+00:00")
    (ok, _), _ = run_b2(monkeypatch, fake, at(2026, 12, 20, 3))
    assert ok and [name for name, args in fake.calls if args[0] == "backup"] == ["restic"]
    assert fake.commands("init") == [] and "B2: repository restic\n" in capsys.readouterr().out


def test_a_failing_init_fails_the_backup_before_any_snapshot(monkeypatch, capsys):
    fake = FakeRestic({})  # the active repository is definitely missing
    monkeypatch.setattr(subprocess, "run", fake.subprocess_run)
    monkeypatch.setattr(backup, "run_cmd", lambda cmd, env=None, **kw: (False, "", "boom") if cmd[1:] == ["init"]
                        else fake.run_cmd(cmd, env=env))
    with pytest.raises(SystemExit):
        backup.b2_repo_ready({"RESTIC_REPOSITORY": DELIVERED + "-20270104"})
    assert "restic init failed for restic-20270104" in capsys.readouterr().out
    assert fake.commands("backup") == []


def test_the_b2_backup_sends_the_host_tag_paths_file_and_dump_directory_to_restic(monkeypatch):
    fake = FakeRestic({"restic-20270104": []}, now_iso="2027-01-05T03:00:00.000000000+00:00")
    run_b2(monkeypatch, fake, at(2027, 1, 5, 3))
    assert fake.commands("backup") == [["backup", "--host", "h1", "--tag", "daily", "--files-from", str(backup.PATHS_FILE), "/srv/backups"]]
    assert [(s["hostname"], s["paths"], s["tags"]) for s in fake.repos["restic-20270104"]] == [("h1", ["/srv/backups"], ["daily"])]


# --- backup: retention across repositories ----------------------------------------------

def night(month, day):
    return snap(sid(f"{month:02d}{day:02d}"), f"2027-{month:02d}-{day:02d}T03:00:00Z")


def ids(month, days):
    return [sid(f"{month:02d}{d:02d}") for d in days]


def month_of_nights():
    """30 nights Feb 1 to Mar 2 over three repositories (the 30th is the backup the test runs), plus a staging-set snapshot."""
    return {"restic-20270201": [night(2, d) for d in range(1, 15)] + [snap(sid("c"), "2027-01-20T03:00:00Z", tags=("hram-staging-set",))],
            "restic-20270215": [night(2, d) for d in range(15, 29)],
            "restic-20270301": [night(3, 1)]}


def test_retention_forgets_each_snapshot_only_in_the_repository_that_holds_it(monkeypatch):
    fake = FakeRestic(month_of_nights(), now_iso="2027-03-02T03:00:00.000000000+00:00")

    (ok, _), _ = run_b2(monkeypatch, fake, at(2027, 3, 2, 3))

    assert ok
    forgets = [(name, args) for name, args in fake.calls if "forget" in args[:2]]
    # Kept: Feb 17 to Mar 2, the newest of each ISO week (Feb 7, 14, 21, 28) and of each month; nothing in the newest repository goes.
    assert forgets == [("restic-20270201", ["--quiet", "forget", "--prune", "--"] + ids(2, [1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13])),
                       ("restic-20270215", ["--quiet", "forget", "--prune", "--"] + ids(2, [15, 16]))]
    assert any(s["tags"] == ["hram-staging-set"] for s in fake.repos["restic-20270201"])  # never touched
    assert fake.commands("init") == []  # the absent candidates were skipped, not initialised


def test_an_unreadable_candidate_repository_means_nothing_is_forgotten(monkeypatch, capsys):
    fake = FakeRestic(month_of_nights(), unreadable={"restic-20270215"}, now_iso="2027-03-02T03:00:00.000000000+00:00")

    (ok, snapshot_id), _ = run_b2(monkeypatch, fake, at(2027, 3, 2, 3))

    assert ok is False and snapshot_id == "00000001"  # the backup succeeded; the retention step reports its own failure
    assert fake.commands("forget") == []
    assert "nothing forgotten" in capsys.readouterr().out


def test_main_gives_the_b2_backup_and_the_staging_set_one_instant(monkeypatch):
    seen = {}

    def fake_run_restic(url, name, **kwargs):
        seen[name] = kwargs.get("now")
        return True, "snapshot"

    monkeypatch.setattr(backup.os, "uname", lambda: types.SimpleNamespace(nodename="research-prod"), raising=False)
    monkeypatch.setattr(backup, "RESTIC_REPO_LOCAL", "local")
    monkeypatch.setattr(backup, "RESTIC_REPO_B2", DELIVERED)
    monkeypatch.setattr(backup, "determine_docker_command", lambda: ["docker"])
    monkeypatch.setattr(backup, "ensure_restic_available", lambda: None)
    monkeypatch.setattr(backup, "generate_paths_file", lambda: None)
    monkeypatch.setattr(backup, "perform_db_dumps", lambda: [])
    monkeypatch.setattr(backup, "record_b2_snapshot", lambda *_: None)
    monkeypatch.setattr(backup, "record_run_dumps", lambda *_: None)
    monkeypatch.setattr(backup, "run_restic", fake_run_restic)
    monkeypatch.setattr(staging, "backup", lambda docker, restic, repository, host, now=None: seen.update(staging=now) or "ok")
    backup.main()
    assert seen["B2"] is not None and seen["B2"].tzinfo is not None and seen["B2"] == seen["staging"]


# --- restore and verification: snapshot selection ---------------------------------------

LEGACY, OLD, NEWEST, STAGING = sid("1e9a"), sid("aa11"), sid("bb22"), sid("55ee")


def family():
    return FakeRestic({
        "restic": [snap(LEGACY, "2026-12-10T03:00:00Z")],
        "restic-20261221": [snap(OLD, "2026-12-30T03:00:00Z")],
        "restic-20270104": [snap(NEWEST, "2027-01-04T03:00:00Z"), snap(STAGING, "2027-01-05T03:00:00Z", tags=("hram-staging-set",))],
    })


@pytest.fixture
def restic(monkeypatch):
    fake = family()
    monkeypatch.setattr(subprocess, "run", fake.subprocess_run)
    monkeypatch.setattr(restore, "datetime", Frozen)
    monkeypatch.setattr(vb, "datetime", Frozen)
    return fake


def env():
    return {"RESTIC_REPOSITORY": DELIVERED, "RESTIC_PASSWORD": "x"}


def test_restore_picks_the_newest_daily_snapshot_across_repositories(restic):
    e = env()
    assert restore.resolve_snapshot(e, "latest")[0] == NEWEST  # not the newer staging-set snapshot, not an older repository's
    assert e["RESTIC_REPOSITORY"] == DELIVERED + "-20270104"   # later ls and dump read that repository


def test_restore_accepts_an_older_snapshot_with_its_repository_only_reading_that_repository(restic):
    e = env()
    assert restore.resolve_snapshot(e, OLD[:8], "restic-20261221")[0] == OLD
    assert e["RESTIC_REPOSITORY"] == DELIVERED + "-20261221"
    assert [name for name, _ in restic.calls] == ["restic-20261221"]


def test_restore_finds_an_id_without_a_repository_and_refuses_none_or_several(restic, capsys):
    e = env()
    assert restore.resolve_snapshot(e, OLD)[0] == OLD and e["RESTIC_REPOSITORY"] == DELIVERED + "-20261221"
    with pytest.raises(SystemExit) as exc:
        restore.resolve_snapshot(env(), sid("dead"))
    assert exc.value.code == 1 and "not found in any repository" in capsys.readouterr().out
    restic.repos["restic"].append(snap(OLD, "2026-12-01T03:00:00Z"))  # the same id in a second repository
    with pytest.raises(SystemExit):
        restore.resolve_snapshot(env(), OLD)
    assert "matches 2 snapshots" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        restore.resolve_snapshot(env(), STAGING)
    assert "staging-set" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["other", "restic-20270118", "restic-20261222", "../restic", "restic-20270104/../restic",
                                  "s3:https://evil.example/b/restic"])
def test_restore_refuses_a_repository_name_outside_the_pattern(restic, name):
    with pytest.raises(SystemExit):
        restore.resolve_snapshot(env(), "latest", name)
    assert restic.calls == []  # nothing was read


def test_restore_never_silently_falls_back_to_an_older_repository(restic, capsys):
    restic.unreadable = {"restic-20270104"}  # newer than the best readable snapshot: it may hold a newer one
    with pytest.raises(SystemExit):
        restore.resolve_snapshot(env(), "latest")
    restic.unreadable = {"restic"}  # older: it cannot hold a newer snapshot
    assert restore.resolve_snapshot(env(), "latest")[0] == NEWEST
    assert "restic could not be read" in capsys.readouterr().out


def test_restore_does_not_rotate_a_local_repository(restic):
    with pytest.raises(SystemExit):
        restore.resolve_snapshot({"RESTIC_REPOSITORY": "/srv/restic"}, "latest", "restic")
    assert restic.calls == []


def test_verification_picks_the_newest_daily_snapshot_of_the_host_across_repositories(restic):
    restic.repos["restic-20270104"].append(snap(sid("ee99"), "2027-01-04T20:00:00Z", host="other-host"))
    e = env()
    assert vb.get_target_snapshot(e, "h1", None)[0] == NEWEST
    assert e["RESTIC_REPOSITORY"] == DELIVERED + "-20270104"
    assert all(args[-2:] == ["--host", "h1"] for _, args in restic.calls)


def test_verification_accepts_an_older_snapshot_only_with_its_repository(restic):
    e = env()
    assert vb.get_target_snapshot(e, "h1", OLD)[0] == OLD and e["RESTIC_REPOSITORY"] == DELIVERED + "-20261221"
    e = env()
    assert vb.get_target_snapshot(e, "h1", OLD[:8], "restic-20261221")[0] == OLD
    with pytest.raises(rot.RotationError, match="not found"):
        vb.get_target_snapshot(env(), "h1", NEWEST, "restic-20261221")
    with pytest.raises(rot.RotationError):
        vb.get_target_snapshot(env(), "h1", None, "restic-20270118")


@pytest.fixture
def verification(monkeypatch, restic):
    """vb.main over the fake family with the snapshot id file naming OLD; listing the dumps records the repository
    it is pointed at and stops the run."""
    state = types.SimpleNamespace(floor=[], listed=[])
    monkeypatch.setattr(vb, "REPO_URL", DELIVERED)
    monkeypatch.setattr(vb, "REPO_PWD", "x")
    monkeypatch.setattr(vb.os, "uname", lambda: types.SimpleNamespace(nodename="h1"), raising=False)
    monkeypatch.setattr(vb, "read_snapshot_id_file", lambda path: OLD)
    monkeypatch.setattr("restic_version.require_b2_version", lambda binary: state.floor.append(binary))

    def stop(e, snapshot_id):
        state.listed.append((snapshot_id, e["RESTIC_REPOSITORY"]))
        raise RuntimeError("stop here")

    monkeypatch.setattr(vb, "list_sql_gz_files", stop)
    return state


def test_verification_takes_the_repository_name_from_the_command_line(verification, restic):
    assert vb.main(["--snapshot-repository", "restic-20261221"]) == 1
    assert verification.floor == [vb.RESTIC_BIN]  # the version-floor patch took effect
    assert verification.listed == [(OLD, DELIVERED + "-20261221")]
    assert restic.calls == [("restic-20261221", ["snapshots", "--json", "--no-lock", "--host", "h1"])]  # only the named one
    restic.calls.clear()
    assert vb.main([]) == 1
    assert verification.listed[1] == (OLD, DELIVERED + "-20261221")
    # the id is not in the active repository (read first), so the search continues over all candidates
    assert [name for name, _ in restic.calls] == ["restic-20270104", "restic", "restic-20261221", "restic-20270104"]


@pytest.mark.parametrize("arguments,message", [
    (["--snapshot-repository", "restic-20270118"], "not a period repository"),
    (["--snapshot-repository", "restic-20270104"], "not found"),  # the id is in another repository
])
def test_verification_reports_a_rotation_error_and_exits_one(verification, capsys, arguments, message):
    assert vb.main(arguments) == 1
    out = capsys.readouterr().out
    assert message in out and "Traceback" not in out and verification.listed == []


def test_verification_refuses_an_unreadable_newer_repository_with_a_message(verification, restic, capsys, monkeypatch):
    monkeypatch.setattr(vb, "read_snapshot_id_file", lambda path: None)
    restic.unreadable = {"restic-20270104"}
    assert vb.main([]) == 1
    assert "a newer repository cannot be read" in capsys.readouterr().out and verification.listed == []


def test_verification_refuses_a_repository_name_for_a_repository_outside_the_family():
    with pytest.raises(RuntimeError, match="applies only to a rotated repository"):
        vb.get_target_snapshot({"RESTIC_REPOSITORY": "/srv/restic"}, "h1", None, "restic")


def test_restore_refuses_a_named_repository_that_does_not_exist(restic, capsys):
    del restic.repos["restic-20270104"]
    e = env()
    with pytest.raises(SystemExit) as exc:
        restore.resolve_snapshot(e, "latest", "restic-20270104")
    assert exc.value.code == 1 and "restic-20270104' is missing" in capsys.readouterr().out
    assert e["RESTIC_REPOSITORY"] == DELIVERED  # not re-pointed


def test_a_short_snapshot_id_is_refused_while_a_repository_is_unreadable(restic, capsys):
    restic.unreadable = {"restic"}  # could hold a second snapshot with this prefix
    with pytest.raises(SystemExit):
        restore.resolve_snapshot(env(), OLD[:8])
    assert "--snapshot-repository" in capsys.readouterr().out
    with pytest.raises(rot.RotationError, match="--snapshot-repository"):
        vb.get_target_snapshot(env(), "h1", OLD[:8])


def test_a_full_snapshot_id_still_works_while_a_repository_is_unreadable_and_only_latest_claims_nothing_newer(restic, capsys):
    restic.unreadable = {"restic"}
    e = env()
    assert restore.resolve_snapshot(e, OLD)[0] == OLD and e["RESTIC_REPOSITORY"] == DELIVERED + "-20261221"
    assert vb.get_target_snapshot(env(), "h1", OLD)[0] == OLD
    out = capsys.readouterr().out
    assert "restic could not be read" in out and "nothing newer" not in out
    restore.resolve_snapshot(env(), "latest")
    assert "nothing newer" in capsys.readouterr().out
