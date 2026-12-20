"""Independent oracle: the snapshots `forget_plan` removes across repositories equal what the real
`restic forget --dry-run` removes over the same snapshots. Skipped without a restic binary; the repository is
local and the test never touches the network."""

import datetime
import json
import os
import shutil
import subprocess

import pytest

import restic_rotation as rot

RESTIC = shutil.which("restic")
pytestmark = pytest.mark.skipif(RESTIC is None, reason="no restic binary on the PATH")


def restic_env(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RESTIC_", "AWS_", "B2_"))}
    env.update(RESTIC_PASSWORD="oracle-password", RESTIC_REPOSITORY=str(tmp_path / "repo"),
               RESTIC_CACHE_DIR=str(tmp_path / "cache"))
    return env


def run_restic(env, *args):
    return subprocess.run([RESTIC, *args], env=env, capture_output=True, text=True, check=True, timeout=300).stdout


def timestamps():
    """(group, "YYYY-MM-DD HH:MM:SS"): 25 snapshots 17 days apart from 2025-07-01, then 16 daily ones with two
    on the last day (path group a, 14.5 months in all), and 8 of a second path group every 20 days."""
    stamps = []
    first = datetime.datetime(2025, 7, 1, 12)
    stamps += [("a", first + datetime.timedelta(days=17 * i)) for i in range(25)]
    last = datetime.datetime(2026, 9, 1, 12)
    stamps += [("a", last + datetime.timedelta(days=i)) for i in range(16)]
    stamps.append(("a", datetime.datetime(2026, 9, 16, 15)))  # a second snapshot on one day
    stamps += [("b", datetime.datetime(2026, 3, 1, 15) + datetime.timedelta(days=20 * i)) for i in range(8)]
    return [(group, moment.strftime("%Y-%m-%d %H:%M:%S")) for group, moment in stamps]


def test_the_cross_repository_plan_removes_what_restic_forget_removes(tmp_path):
    env = restic_env(tmp_path)
    for group in ("a", "b"):
        (tmp_path / group).mkdir()
        (tmp_path / group / "file.txt").write_text(group)
    run_restic(env, "init", "--quiet")
    stamps = timestamps()
    assert len(stamps) >= 40
    for group, stamp in stamps:
        run_restic(env, "backup", "--quiet", "--time", stamp, "--host", "h", "--tag", "daily", str(tmp_path / group))

    listing = json.loads(run_restic(env, "snapshots", "--json"))
    assert len(listing) == len(stamps) and len({tuple(s["paths"]) for s in listing}) == 2
    dry_run = json.loads(run_restic(env, "forget", "--dry-run", "--json", "--tag", "daily",
                                    "--keep-daily", "14", "--keep-weekly", "8", "--keep-monthly", "12"))
    expected = {s["id"] for group in dry_run for s in (group.get("remove") or [])}
    assert expected and len(expected) < len(listing)

    listing.sort(key=lambda s: s["time"])
    half = len(listing) // 2
    reads = [rot.RepoRead(name, "local/" + name, rot.OK, tuple(part))
             for name, part in (("restic-20260101", listing[:half]), ("restic-20260115", listing[half:]))]
    plan = rot.forget_plan(reads)
    assert {i for ids in plan.values() for i in ids} == expected
    assert all(plan.get(read.name, []) == [i for i in plan.get(read.name, []) if i in {s["id"] for s in read.snapshots}]
               for read in reads)  # each id is forgotten in the repository that holds it
