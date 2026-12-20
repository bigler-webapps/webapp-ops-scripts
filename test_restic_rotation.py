"""restic_rotation: period arithmetic, repository names, URL derivation, probe classification and the
cross-repository retention. Pure logic and a fake restic; no restic, no B2."""

import datetime
import random
import subprocess

import pytest

import restic_rotation as rot
from restic_fake import DENIED_STDERR, MISSING_STDERR, FakeRestic, snap

UTC = datetime.timezone.utc
DELIVERED = "s3:https://s3.eu-central-003.backblazeb2.com/bigler-bkp-main-prod-202612/restic"


def at(year, month, day, hour=0, minute=0, second=0):
    return datetime.datetime(year, month, day, hour, minute, second, tzinfo=UTC)


# --- Active repository ------------------------------------------------------------------

@pytest.mark.parametrize("now,expected", [
    (at(2026, 12, 1), "restic"),                    # before the anchor: the existing path
    (at(2026, 12, 20, 23, 59, 59), "restic"),       # the landing day itself
    (at(2026, 12, 21), "restic-20261221"),          # anchor day, 00:00 UTC
    (at(2027, 1, 3, 23, 59, 59), "restic-20261221"),  # last day of the first period
    (at(2027, 1, 4), "restic-20270104"),            # first day of the next period
    (at(2027, 1, 17, 12), "restic-20270104"),
    (at(2027, 1, 18), "restic-20270118"),
])
def test_active_repository_name_by_date(now, expected):
    assert rot.active_name(now) == expected
    assert rot.active_repository_url(DELIVERED, now) == DELIVERED[:-len("restic")] + expected


def test_the_utc_date_decides_not_the_local_one():
    just_before = datetime.datetime(2027, 1, 3, 23, 59, 59, tzinfo=UTC)
    assert rot.active_name(just_before) == "restic-20261221"
    assert rot.active_name(just_before + datetime.timedelta(seconds=1)) == "restic-20270104"
    plus_two = datetime.timezone(datetime.timedelta(hours=2))  # 01:30 local on Jan 4 is 23:30 UTC on Jan 3
    assert rot.active_name(datetime.datetime(2027, 1, 4, 1, 30, tzinfo=plus_two)) == "restic-20261221"
    minus_two = datetime.timezone(datetime.timedelta(hours=-2))  # 23:30 local on Jan 3 is 01:30 UTC on Jan 4
    assert rot.active_name(datetime.datetime(2027, 1, 3, 23, 30, tzinfo=minus_two)) == "restic-20270104"
    with pytest.raises(rot.RotationError):
        rot.active_name(datetime.datetime(2027, 1, 4))


def test_a_skipped_night_never_shifts_a_boundary():
    # A backup history with skipped nights, including the nights on both sides of two boundaries. The repository
    # of a night depends on the date alone: it is read from a fixed table of calendar boundaries.
    boundaries = [(datetime.date(2026, 12, 21), "restic-20261221"), (datetime.date(2027, 1, 4), "restic-20270104"),
                  (datetime.date(2027, 1, 18), "restic-20270118"), (datetime.date(2027, 2, 1), "restic-20270201")]
    skipped = {datetime.date(2027, 1, 3), datetime.date(2027, 1, 4), datetime.date(2027, 1, 5), datetime.date(2027, 1, 17),
               datetime.date(2026, 12, 21), datetime.date(2026, 12, 22)}
    chosen = {}
    day = datetime.date(2026, 12, 19)
    while day <= datetime.date(2027, 2, 3):
        if day not in skipped:
            chosen[day] = rot.active_name(at(day.year, day.month, day.day, 3))
        day += datetime.timedelta(days=1)
    for night, name in chosen.items():
        earlier = [boundary_name for start, boundary_name in boundaries if start <= night]
        assert name == (earlier[-1] if earlier else "restic"), night
    assert chosen[datetime.date(2026, 12, 20)] == "restic" and chosen[datetime.date(2026, 12, 23)] == "restic-20261221"
    assert chosen[datetime.date(2027, 1, 6)] == "restic-20270104" and chosen[datetime.date(2027, 1, 18)] == "restic-20270118"


def test_candidates_are_legacy_plus_period_starts_up_to_the_active_one():
    assert rot.candidate_names(at(2026, 12, 20)) == ["restic"]
    assert rot.candidate_names(at(2026, 12, 21)) == ["restic", "restic-20261221"]
    assert rot.candidate_names(at(2027, 1, 20)) == ["restic", "restic-20261221", "restic-20270104", "restic-20270118"]


def test_the_probed_repositories_on_a_fixed_late_date_are_the_newest_forty_and_the_legacy_one():
    dates = ["20270301", "20270315", "20270329", "20270412", "20270426", "20270510", "20270524", "20270607", "20270621",
             "20270705", "20270719", "20270802", "20270816", "20270830", "20270913", "20270927", "20271011", "20271025",
             "20271108", "20271122", "20271206", "20271220", "20280103", "20280117", "20280131", "20280214", "20280228",
             "20280313", "20280327", "20280410", "20280424", "20280508", "20280522", "20280605", "20280619", "20280703",
             "20280717", "20280731", "20280814", "20280828"]
    assert rot.candidate_names(at(2028, 8, 31, 12)) == ["restic"] + [f"restic-{d}" for d in dates]


# --- Names and URLs ---------------------------------------------------------------------

@pytest.mark.parametrize("name", ["restic", "restic-20261221", "restic-20270104"])
def test_repository_names_the_module_can_derive_are_accepted(name):
    assert rot.validate_repository_name(name, at(2027, 1, 5)) == name


@pytest.mark.parametrize("name", [
    "", "other", "restic-", "restic-2026122", "restic-202612211", "restic-20261221\n", "restic-20261221/", "../restic",
    "restic/../restic", "s3:https://evil.example/bucket/restic", "restic-20270118",  # a future period
    "restic-20261222", "restic-20261207", "restic-99999999", "restic-20261232",      # not a period start
    "RESTIC", "restic-\u0662\u0660\u0662\u0666\u0661\u0662\u0662\u0661", None,
])
def test_repository_names_outside_the_pattern_or_family_are_refused(name):
    with pytest.raises(rot.RotationError):
        rot.validate_repository_name(name, at(2027, 1, 5))


def test_a_period_name_is_refused_before_the_anchor():
    with pytest.raises(rot.RotationError):
        rot.validate_repository_name("restic-20261221", at(2026, 12, 20))


def test_url_derivation_replaces_only_the_last_segment():
    assert rot.repository_url(DELIVERED, "restic-20270104") == DELIVERED + "-20270104"
    for bad in ("s3:https://h/b/restic-20261221", "s3:https://h/b/restic/", "s3:https://h/b/other", "restic", "/restic", ""):
        with pytest.raises(rot.RotationError):
            rot.repository_url(bad, "restic-20270104")


def test_only_a_remote_url_ending_in_restic_is_a_family():
    assert rot.in_family(DELIVERED) and rot.in_family("S3:https://h/b/restic") and rot.in_family("b2:bucket/restic")
    for other in ("/srv/restic", "/srv/restic/repo", "rest:http://h/restic", "sftp:h:/restic", "b2:example:repo",
                  "s3:example/repo", "s3:https://h/b/restic-20261221", ""):
        assert not rot.in_family(other)


# --- Reading a repository ---------------------------------------------------------------

@pytest.mark.parametrize("code,stderr,expected", [
    (10, "", rot.MISSING),                                 # restic 0.17 exit code: repository does not exist
    (1, MISSING_STDERR, rot.MISSING),                      # restic 0.16: the config object is absent
    (1, "Fatal: unable to open config file: Stat: NoSuchKey: no such key", rot.MISSING),  # the S3 error code marker
    (1, "NoSuchKey: no such key", rot.UNREADABLE),         # the marker alone, without the config file, is not enough
    (1, DENIED_STDERR, rot.UNREADABLE),                    # credentials
    (12, "", rot.UNREADABLE),
    (1, "Fatal: wrong password or no key found", rot.UNREADABLE),
    (1, "unable to create lock in backend: repository is already locked by PID 1", rot.UNREADABLE),
    (1, "unable to open config file: Stat: The specified bucket does not exist.", rot.UNREADABLE),
    (1, "unable to open config file: dial tcp: i/o timeout", rot.UNREADABLE),
    (1, "", rot.UNREADABLE),
])
def test_only_an_absent_repository_is_missing(code, stderr, expected):
    assert rot.classify_failure(code, stderr) == expected


def test_read_repository_statuses_and_command(monkeypatch):
    fake = FakeRestic({"restic": [snap("a" * 64, "2026-12-01T03:00:00Z")], "restic-20261221": []},
                      unreadable={"restic-20270104"})
    monkeypatch.setattr(subprocess, "run", fake.subprocess_run)
    base = DELIVERED[:-len("restic")]
    reads = {n: rot.read_repository("restic", base + n, {"RESTIC_PASSWORD": "x"}, host="h1")
             for n in ("restic", "restic-20261221", "restic-20270104", "restic-20270118")}
    assert [reads[n].status for n in reads] == [rot.OK, rot.OK, rot.UNREADABLE, rot.MISSING]
    assert len(reads["restic"].snapshots) == 1 and reads["restic-20261221"].snapshots == ()  # empty is not missing
    assert fake.calls[0] == ("restic", ["snapshots", "--json", "--no-lock", "--host", "h1"])


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("restic", 1), OSError("no restic")])
def test_a_timeout_or_a_missing_binary_is_unreadable_not_empty(monkeypatch, failure):
    def run(*args, **kwargs):
        raise failure
    monkeypatch.setattr(subprocess, "run", run)
    assert rot.read_repository("restic", DELIVERED, {}).status == rot.UNREADABLE


@pytest.mark.parametrize("stdout,status", [("not json", rot.UNREADABLE), ('{"a": 1}', rot.UNREADABLE),
                                           ('[{"id": "x"}]', rot.UNREADABLE), ('[{"id": "x", "time": "yesterday"}]', rot.UNREADABLE),
                                           ("null", rot.OK), ("[]", rot.OK)])
def test_an_unparseable_listing_is_unreadable(monkeypatch, stdout, status):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout, ""))
    assert rot.read_repository("restic", DELIVERED, {}).status == status


def test_snapshot_times_keep_their_offset_and_truncate_nanoseconds():
    parsed = rot.parse_time("2027-01-04T01:30:15.123456789+02:00")
    assert parsed.utcoffset() == datetime.timedelta(hours=2) and parsed.microsecond == 123456
    assert rot.parse_time("2027-01-04T01:30:15Z") == at(2027, 1, 4, 1, 30, 15)


# --- Retention across repositories ------------------------------------------------------

def stamp(moment):
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{moment.microsecond:06d}000+00:00"


def when(s):
    """The instant of a snapshot made by `stamp` (nanosecond digits dropped)."""
    return datetime.datetime.fromisoformat(s["time"][:26] + s["time"][29:])


def reference_keep(snapshots):
    """restic's 14/8/12 policy on one merged list, written as plainly as possible: per group, the newest snapshot
    of each bucket, for the N most recent buckets that have snapshots."""
    keep = set()
    groups = {}
    for s in snapshots:
        if "daily" in s["tags"]:
            groups.setdefault((s["hostname"], tuple(s["paths"])), []).append(s)
    for members in groups.values():
        members.sort(key=when, reverse=True)
        for count, bucket in ((14, lambda t: t.date()), (8, lambda t: t.isocalendar()[:2]), (12, lambda t: (t.year, t.month))):
            newest_per_bucket = {}  # bucket -> id of its newest snapshot; dicts keep the newest-first bucket order
            for s in members:
                newest_per_bucket.setdefault(bucket(when(s)), s["id"])
            keep.update(list(newest_per_bucket.values())[:count])
    return keep


def synthetic_family(now):
    """Snapshots over 15 months in the repository each day belongs to, with gaps, double days, a second path
    group, a second host, tagged extras and staging-set snapshots."""
    rng = random.Random(20261221)
    repos = {name: [] for name in rot.candidate_names(now)}
    counter = 0

    def add(moment, tags=("daily",), host="main-prod", paths=("/srv/backups",)):
        nonlocal counter
        counter += 1
        repos[rot.active_name(moment)].append(snap(f"{counter:064x}", stamp(moment), tags, host, paths))

    day = at(2026, 3, 1, 3)
    while day <= now:
        if rng.random() > 0.15:                                  # skipped nights
            add(day)
        if rng.random() < 0.1:
            add(day + datetime.timedelta(hours=5))               # two snapshots on one day
        if day.day % 3 == 0:
            add(day + datetime.timedelta(hours=1), paths=("/srv/other",))   # a different paths group
        if day.day == 15:
            add(day + datetime.timedelta(hours=2), host="other-host")
            add(day + datetime.timedelta(hours=3), tags=("hram-staging-set",))
            add(day + datetime.timedelta(hours=4), tags=("daily", "manual"))
        day += datetime.timedelta(days=1)
    return repos


def reads_of(repos, **status):
    return [rot.RepoRead(name, DELIVERED[:-len("restic")] + name, status.get(name, rot.OK), tuple(snaps))
            for name, snaps in repos.items()]


def test_retention_over_many_periods_equals_the_single_repository_policy():
    now = at(2027, 6, 15, 3)
    repos = synthetic_family(now)
    merged = [s for snaps in repos.values() for s in snaps]
    assert sum(1 for snaps in repos.values() if snaps) >= 4 and len(rot.candidate_names(now)) > 4
    assert min(s["time"] for s in merged) < "2026-06-01" and max(s["time"] for s in merged) > "2027-06-01"  # > 12 months

    plan = rot.forget_plan(reads_of(repos))

    daily_ids = {s["id"] for s in merged if "daily" in s["tags"]}
    forgotten = {i for ids in plan.values() for i in ids}
    assert forgotten == daily_ids - reference_keep(merged)
    assert forgotten and len(forgotten) < len(daily_ids)
    assert not forgotten & {s["id"] for s in merged if "daily" not in s["tags"]}        # staging-set snapshots are never touched
    for name, ids in plan.items():
        assert set(ids) <= {s["id"] for s in repos[name]}                                # each id only in the repository holding it
    per_repository = sum(len(ids) for name, held in repos.items() for ids in rot.forget_plan(reads_of({name: held})).values())
    assert per_repository < len(forgotten)                                               # per-repository retention would keep too much


def test_retention_by_hand_a_month_of_nights_split_over_two_repositories():
    def night(month, day):
        return snap(f"{month:02d}{day:02d}".ljust(64, "0"), f"2027-{month:02d}-{day:02d}T03:00:00Z")

    first = [night(2, d) for d in range(1, 15)]
    older_on_the_same_day = snap("0302b".ljust(64, "0"), "2027-03-02T01:00:00Z")
    second = [night(2, d) for d in range(15, 29)] + [night(3, 1), night(3, 2), older_on_the_same_day]
    plan = rot.forget_plan(reads_of({"restic-20270201": first, "restic-20270215": second}))
    # Kept: the 14 newest days (Feb 17 to Mar 2), the newest of each ISO week (Feb 7, 14, 21, 28, Mar 2) and of
    # Feb and Mar. Of two snapshots on Mar 2 the older goes.
    assert sorted(i[:4] for i in plan["restic-20270201"]) == [f"02{d:02d}" for d in (1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13)]
    assert sorted(i[:5] for i in plan["restic-20270215"]) == ["02150", "02160", "0302b"]


def test_an_unreadable_repository_forgets_nothing_but_a_missing_one_is_skipped():
    repos = synthetic_family(at(2027, 2, 1, 3))
    assert rot.forget_plan(reads_of(repos))
    with pytest.raises(rot.RotationError):
        rot.forget_plan(reads_of(repos, **{"restic-20261221": rot.UNREADABLE}))
    repos["restic-20261221"] = []  # a repository that does not exist lists nothing and is skipped
    assert rot.forget_plan(reads_of(repos, **{"restic-20261221": rot.MISSING}))


def test_nothing_to_forget_gives_an_empty_plan():
    assert rot.forget_plan(reads_of({"restic": [snap("a" * 64, "2027-01-01T03:00:00Z")], "restic-20261221": []})) == {}


def test_nightly_runs_over_twenty_months_leave_nothing_older_than_the_policy_in_any_repository():
    repos = {}
    day, last, counter = at(2026, 12, 21, 3), at(2028, 8, 31, 3), 0
    while day <= last:
        counter += 1
        repos.setdefault(rot.active_name(day), []).append(snap(f"{counter:064x}", stamp(day)))
        reads = [rot.RepoRead(name, DELIVERED[:-len("restic")] + name, rot.OK if name in repos else rot.MISSING,
                              tuple(repos.get(name, ()))) for name in rot.candidate_names(day)]
        plan = rot.forget_plan(reads)
        merged = [s for snaps in repos.values() for s in snaps]
        # The planned result of every night is the single-repository policy over everything that exists.
        assert {i for ids in plan.values() for i in ids} == {s["id"] for s in merged} - reference_keep(merged)
        for name, ids in plan.items():
            repos[name] = [s for s in repos[name] if s["id"] not in set(ids)]
        day += datetime.timedelta(days=1)

    survivors = sorted(when(s) for snaps in repos.values() for s in snaps)
    # On 2028-08-31 the 12th monthly bucket is September 2027, represented by its newest night.
    assert survivors[0] == at(2027, 9, 30, 3) and survivors[-1] == at(2028, 8, 31, 3)
    for name in ("restic-20261221", "restic-20270104", "restic-20270118", "restic-20270201", "restic-20270215"):
        assert repos[name] == []  # left the probe window (the oldest probed one is restic-20270301) with nothing in it


def test_the_keep_set_of_the_policy_by_hand():
    """Hand-computed on 2027-01-25 (a Monday). Daily: the 14 newest days (Jan 12 to 25). Weekly: the newest of the 8
    newest ISO weeks that hold snapshots (2027-W04 down to 2026-W50). Monthly: the newest of each month that holds one
    (Jan, Dec, Nov, Oct 2026, Aug 2026, Feb 2026; the gap months do not count)."""
    def one(snapshot_id, time, host="h", paths=("/p",)):
        return snap(snapshot_id, time, host=host, paths=paths)

    group = [one(f"d{d}", f"2027-01-{d:02d}T03:00:00Z") for d in range(12, 26)]
    group += [one("d25late", "2027-01-25T09:00:00Z"),
              one("j4", "2027-01-04T12:00:00Z"), one("j4early", "2027-01-04T08:00:00Z"),  # Monday: week 2027-W01
              one("j3", "2027-01-03T12:00:00Z"),                                          # Sunday: week 2026-W53
              one("j1", "2027-01-01T12:00:00Z"), one("dec31", "2026-12-31T12:00:00Z"),    # same week 2026-W53 as Jan 3
              one("x27", "2026-12-27T12:00:00Z"), one("w20", "2026-12-20T12:00:00Z"), one("w10", "2026-12-10T12:00:00Z"),
              one("w01", "2026-12-01T12:00:00Z"), one("n30", "2026-11-30T12:00:00Z"), one("n15", "2026-11-15T12:00:00Z"),
              one("o31", "2026-10-31T12:00:00Z"), one("a15", "2026-08-15T12:00:00Z"),
              one("f01", "2026-02-01T12:00:00Z"), one("f01early", "2026-02-01T05:00:00Z")]
    group += [one("q1", "2027-01-25T08:00:00Z", paths=("/q",)), one("q2", "2027-01-25T02:00:00Z", paths=("/q",)),  # own path group
              one("c1", "2027-01-25T07:00:00Z", host="other"), one("c2", "2027-01-25T01:00:00Z", host="other"),   # own host group
              # Own offsets: both are 24 January there, although z1 is 25 January in UTC; the older one goes.
              one("z1", "2027-01-24T23:30:00-05:00", paths=("/z",)), one("z2", "2027-01-24T20:00:00Z", paths=("/z",))]
    plan = rot.forget_plan(reads_of({"restic": group}))

    kept = ["d12", "d13", "d14", "d15", "d16", "d17", "d18", "d19", "d20", "d21", "d22", "d23", "d24", "d25late",
            "j4", "j3", "x27", "w20", "w10", "dec31", "n30", "o31", "a15", "f01", "q1", "c1", "z1"]
    forgotten = ["d25", "j4early", "j1", "w01", "n15", "f01early", "q2", "c2", "z2"]
    assert sorted(plan["restic"]) == sorted(forgotten)
    assert sorted(s["id"] for s in group if s["id"] not in plan["restic"]) == sorted(kept)


def staging_snapshot(snapshot_id, time, host="main-prod", tags=("hram-staging-set",)):
    return snap(snapshot_id, time, tags, host)


def test_staging_retention_keeps_the_newest_three_over_the_family_and_forgets_the_rest_where_they_live():
    reads = reads_of({
        "restic-20261221": [staging_snapshot("s1", "2026-12-22T03:00:00Z"), staging_snapshot("s2", "2026-12-30T03:00:00Z"),
                            snap("daily1", "2026-12-31T03:00:00Z")],
        "restic-20270104": [staging_snapshot("s3", "2027-01-05T03:00:00Z"), staging_snapshot("s4", "2027-01-12T03:00:00Z"),
                            staging_snapshot("other", "2027-01-13T03:00:00Z", host="other-host")],
        "restic-20270118": [staging_snapshot("s5", "2027-01-19T03:00:00Z")],
    })
    # Newest three of main-prod: s5, s4, s3. s1 and s2 are forgotten in the repository holding them; the other host's
    # snapshot does not count and is never touched; the daily snapshot is ignored.
    assert rot.staging_forget_plan(reads, "main-prod") == {"restic-20261221": ["s2", "s1"]}
    assert rot.staging_forget_plan(reads_of({"restic": [staging_snapshot("t1", "2027-01-01T03:00:00Z")]}), "main-prod") == {}


def test_staging_retention_forgets_nothing_when_one_repository_is_unreadable():
    repos = {"restic-20261221": [staging_snapshot(f"s{i}", f"2026-12-2{i}T03:00:00Z") for i in range(1, 5)],
             "restic-20270104": [staging_snapshot("s5", "2027-01-05T03:00:00Z")]}
    assert rot.staging_forget_plan(reads_of(repos), "main-prod")
    with pytest.raises(rot.RotationError):
        rot.staging_forget_plan(reads_of(repos, **{"restic-20270104": rot.UNREADABLE}), "main-prod")


def test_the_newest_daily_snapshot_is_chosen_by_instant_across_offsets():
    # The string of the second sorts after the first, its instant (23:00 UTC the day before) does not.
    reads = [rot.RepoRead("restic", "u/restic", rot.OK, (snap("a" * 64, "2027-01-05T00:30:00+00:00"),)),
             rot.RepoRead("restic-20261221", "u/restic-20261221", rot.OK, (snap("b" * 64, "2027-01-05T01:00:00+02:00"),))]
    assert rot.newest_daily(reads).name == "restic"
    assert rot.newest_daily(list(reversed(reads))).name == "restic"
