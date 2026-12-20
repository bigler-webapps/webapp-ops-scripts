"""Rotation of the B2 restic repository family and retention across it (OPS-BAK-7).

The B2 bucket locks every uploaded object for 56 days, and restic deduplicates, so the
backup writes into a fresh repository every 14 days. The delivered repository URL ends in
`/restic`; the repositories of one host are that legacy path plus `restic-<yyyymmdd>` for
every 14-day period since ANCHOR. Everything here is pure logic plus read-only restic
calls; no other repository module is imported, so webapp-management can copy this file.
"""

import datetime
import json
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

# Configuration: Monday 2026-12-21 00:00 UTC, the first Monday on or after the landing day
# 2026-12-20. Periods are counted from this date, never from the date of a backup.
ANCHOR = datetime.date(2026, 12, 21)

PERIOD_DAYS = 14
# Probe bound: the newest 40 period repositories (560 days, about 18.4 months) plus the legacy
# one. 12 monthly snapshots reach back about 13 months, a repository starts up to 14 days
# before its oldest snapshot, and months without snapshots stretch keep-monthly further back;
# the margin covers those. Older repositories are never probed, so their snapshots are
# neither kept nor forgotten here.
MAX_PERIODS = 40
READ_TIMEOUT_SECONDS = 120
TOTAL_READ_BUDGET_SECONDS = 15 * 60

KEEP_DAILY = 14
KEEP_WEEKLY = 8
KEEP_MONTHLY = 12

LEGACY_NAME = "restic"
DAILY_TAG = "daily"
STAGING_TAG = "hram-staging-set"
STAGING_KEEP_LAST = 3
FULL_ID_LENGTH = 64

OK = "ok"
MISSING = "missing"
UNREADABLE = "unreadable"

_NAME_RE = re.compile(r"restic(?:-([0-9]{8}))?", re.ASCII)
_TIME_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2}:[0-9]{2})(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})", re.ASCII)
# Missing for certain: restic 0.17 exit code 10, or the object store's answer for the absent
# config object (restic 0.16 has no exit code for it). Anything else is not "missing".
# Snapshot ids go into the argv of `forget --prune`; restic ids are lowercase hex.
_ID_RE = re.compile(r"[0-9A-Za-z]+", re.ASCII)
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:(?://)?[^\s'\"]+", re.ASCII)
_MISSING_MARKERS =("specified key does not exist", "nosuchkey")


class RotationError(ValueError):
    """The repository family, a repository name or a snapshot selection is not usable."""


@dataclass(frozen=True)
class RepoRead:
    name: str
    url: str
    status: str
    snapshots: Tuple[dict, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class Selection:
    name: str
    url: str
    snapshot: dict
    unreadable: Tuple[str, ...] = ()


# --- Period arithmetic and names -------------------------------------------------------

def _utc_date(now: datetime.datetime) -> datetime.date:
    if now.tzinfo is None:
        raise RotationError("the current time must be timezone-aware")
    return now.astimezone(datetime.timezone.utc).date()


def period_start(now: datetime.datetime) -> Optional[datetime.date]:
    """First day of the 14-day period containing the UTC date of `now`; None before ANCHOR."""
    today = _utc_date(now)
    if today < ANCHOR:
        return None
    return ANCHOR + datetime.timedelta(days=(today - ANCHOR).days // PERIOD_DAYS * PERIOD_DAYS)


def repository_name_for(start: Optional[datetime.date]) -> str:
    return LEGACY_NAME if start is None else f"{LEGACY_NAME}-{start:%Y%m%d}"


def active_name(now: datetime.datetime) -> str:
    return repository_name_for(period_start(now))


def candidate_names(now: datetime.datetime) -> List[str]:
    """Legacy first, then the period repositories oldest to newest, the active one last."""
    start = period_start(now)
    names = [LEGACY_NAME]
    if start is not None:
        newest = (start - ANCHOR).days // PERIOD_DAYS
        for index in range(max(0, newest - MAX_PERIODS + 1), newest + 1):
            names.append(repository_name_for(ANCHOR + datetime.timedelta(days=index * PERIOD_DAYS)))
    return names


def validate_repository_name(name: str, now: datetime.datetime) -> str:
    """Accept `restic` or the name of a period repository this module can derive up to today."""
    match = _NAME_RE.fullmatch(name) if isinstance(name, str) else None
    if not match:
        raise RotationError("repository name must be 'restic' or 'restic-<yyyymmdd>'")
    if match.group(1) is None:
        return name
    try:
        start = datetime.datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError as exc:
        raise RotationError(f"repository name '{name}' has no valid date") from exc
    newest = period_start(now)
    if newest is None or start < ANCHOR or start > newest or (start - ANCHOR).days % PERIOD_DAYS:
        raise RotationError(f"repository '{name}' is not a period repository of this host")
    return name


# --- Repository URLs -------------------------------------------------------------------

def in_family(url: str) -> bool:
    """True for a remote URL that ends in the path segment `restic`: the delivered URL of a rotated family.

    Any other repository (local, or a remote URL that already names one specific repository) is not rotated.
    """
    prefix, separator, last = url.rpartition("/")
    return url.lower().startswith(("b2:", "s3:")) and bool(separator and prefix) and last == LEGACY_NAME


def name_of(url: str) -> str:
    return url.rpartition("/")[2]


def repository_url(delivered: str, name: str) -> str:
    """The delivered URL with its last path segment (`restic`) replaced by `name`."""
    prefix, separator, last = delivered.rpartition("/")
    if not separator or not prefix or last != LEGACY_NAME:
        raise RotationError("the repository URL must end with the path segment 'restic'")
    return f"{prefix}/{name}"


def active_repository_url(delivered: str, now: datetime.datetime) -> str:
    return repository_url(delivered, active_name(now))


# --- Reading repositories --------------------------------------------------------------

def parse_time(value) -> datetime.datetime:
    """A restic snapshot time as an aware datetime that keeps the snapshot's own offset."""
    match = _TIME_RE.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise RotationError("snapshot time is not an RFC 3339 timestamp")
    day, clock, fraction, zone = match.groups()
    micro = (fraction or ".")[1:7].ljust(6, "0")
    try:
        return datetime.datetime.fromisoformat(f"{day}T{clock}.{micro}{'+00:00' if zone == 'Z' else zone}")
    except ValueError as exc:
        raise RotationError("snapshot time is not a valid timestamp") from exc


def parse_snapshots(text: str) -> List[dict]:
    """The flat list `restic snapshots --json` prints; anything unexpected is an error."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RotationError("snapshot list is not valid JSON") from exc
    if data is None:
        return []
    if not isinstance(data, list):
        raise RotationError("snapshot list is not a JSON array")
    for snap in data:
        if not isinstance(snap, dict) or not isinstance(snap.get("id"), str) or not snap["id"]:
            raise RotationError("snapshot entry has no id")
        if not _ID_RE.fullmatch(snap["id"]):
            raise RotationError("snapshot entry has an id that is not alphanumeric")
        parse_time(snap.get("time"))
        for field in ("tags", "paths"):
            value = snap.get(field)
            if value is not None and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
                raise RotationError(f"snapshot entry has an invalid {field} list")
    return data


def classify_failure(returncode: int, stderr: str) -> str:
    """MISSING only when restic says the repository is absent; every other failure is UNREADABLE."""
    text = (stderr or "").lower()
    if returncode == 10:
        return MISSING
    if "unable to open config file" in text and any(marker in text for marker in _MISSING_MARKERS):
        return MISSING
    return UNREADABLE


def _scrub_urls(text: str) -> str:
    """Replace repository URLs (`scheme:...`, `scheme://...`) with a placeholder: restic echoes them with credentials."""
    return _URL_RE.sub("<repository>", text)


def read_repository(restic: str, url: str, env: Mapping[str, str], *, host: Optional[str] = None,
                    timeout: int = READ_TIMEOUT_SECONDS) -> RepoRead:
    """List one repository without taking a lock. Never raises: a failure is a status."""
    name = name_of(url)
    command = [restic, "snapshots", "--json", "--no-lock"] + (["--host", host] if host else [])
    run_env = dict(env)
    run_env["RESTIC_REPOSITORY"] = url
    try:
        result = subprocess.run(command, env=run_env, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return RepoRead(name, url, UNREADABLE, detail=type(exc).__name__)
    if result.returncode != 0:
        status = classify_failure(result.returncode, result.stderr)
        detail = "" if status == MISSING else _scrub_urls(" ".join((result.stderr or "").split()))[:200]
        return RepoRead(name, url, status, detail=detail)
    try:
        snapshots = parse_snapshots(result.stdout)
    except RotationError as exc:
        return RepoRead(name, url, UNREADABLE, detail=str(exc))
    return RepoRead(name, url, OK, tuple(snapshots))


def read_candidates(restic: str, delivered: str, env: Mapping[str, str], now: datetime.datetime,
                    *, host: Optional[str] = None, clock=time.monotonic) -> List[RepoRead]:
    """Read every candidate; once the total budget is spent the rest is UNREADABLE (never missing or empty)."""
    started = clock()
    reads = []
    for name in candidate_names(now):
        url = repository_url(delivered, name)
        if clock() - started >= TOTAL_READ_BUDGET_SECONDS:
            reads.append(RepoRead(name, url, UNREADABLE, detail="time budget exhausted"))
        else:
            reads.append(read_repository(restic, url, env, host=host))
    return reads


# --- Snapshot selection ----------------------------------------------------------------

def _tags(snap: dict) -> Sequence[str]:
    return snap.get("tags") or ()


def _names(reads: Sequence[RepoRead]) -> str:
    return ", ".join(read.name for read in reads)


def newest_daily(reads: Sequence[RepoRead]) -> Selection:
    """Newest `daily` snapshot by time over the readable repositories (reads oldest to newest).

    An unreadable repository is never treated as empty: when one that is newer than the
    repository of the best snapshot cannot be read, it may hold a newer snapshot, so refuse.
    """
    best = None
    for index, read in enumerate(reads):
        if read.status != OK:
            continue
        for snap in read.snapshots:
            if DAILY_TAG in _tags(snap):
                when = parse_time(snap["time"])
                if best is None or when > best[0]:
                    best = (when, index, read, snap)
    unreadable = [(index, read) for index, read in enumerate(reads) if read.status == UNREADABLE]
    if best is None:
        if unreadable:
            raise RotationError(f"no daily snapshot in the readable repositories; not readable: {_names([r for _, r in unreadable])}")
        raise RotationError("no daily snapshot found in any repository")
    newer = [read for index, read in unreadable if index > best[1]]
    if newer:
        raise RotationError(f"a newer repository cannot be read ({_names(newer)}); refusing to pick an older snapshot")
    return Selection(best[2].name, best[2].url, best[3], tuple(read.name for _, read in unreadable))


def _id_matches(snap: dict, snapshot_id: str) -> bool:
    return snap["id"] == snapshot_id or snap["id"].startswith(snapshot_id)


def find_snapshot(reads: Sequence[RepoRead], snapshot_id: str) -> Selection:
    """The snapshot with this id (or id prefix) in exactly one repository; refuse none or several."""
    if not snapshot_id:
        raise RotationError("snapshot id is empty")
    matches = [(read, snap) for read in reads if read.status == OK for snap in read.snapshots
               if _id_matches(snap, snapshot_id)]
    unreadable = tuple(read.name for read in reads if read.status == UNREADABLE)
    if unreadable and len(snapshot_id) < FULL_ID_LENGTH:
        raise RotationError(f"snapshot id '{snapshot_id}' is shorter than {FULL_ID_LENGTH} characters and "
                            f"{', '.join(unreadable)} cannot be read, so it may be ambiguous; "
                            "name the repository with --snapshot-repository")
    if not matches:
        suffix = f"; not readable: {', '.join(unreadable)}" if unreadable else ""
        raise RotationError(f"snapshot '{snapshot_id}' not found in any repository{suffix}")
    if len(matches) > 1:
        raise RotationError(f"snapshot '{snapshot_id}' matches {len(matches)} snapshots (in {_names([r for r, _ in matches])}); "
                            "name the repository with the snapshot")
    read, snap = matches[0]
    if STAGING_TAG in _tags(snap) and DAILY_TAG not in _tags(snap):
        raise RotationError(f"snapshot '{snapshot_id}' is a staging-set snapshot, not a daily backup; refusing to use it")
    return Selection(read.name, read.url, snap, unreadable)


def resolve_selection(restic: str, delivered: str, env: Mapping[str, str], now: datetime.datetime, snapshot: str = "latest",
                      repository_name: Optional[str] = None, *, host: Optional[str] = None,
                      active_first: bool = False) -> Selection:
    """Pick the snapshot a consumer uses: `latest` is the newest daily one over the whole family.

    An explicit repository name restricts the search to that one repository; without it a snapshot
    id is searched in every candidate repository. With `active_first` an id is looked up in the
    ACTIVE repository first and a match there is used without reading any other repository (the
    snapshot of the run that just wrote it); an unreadable active repository is refused, and only
    a readable one without a match continues over all candidates.
    """
    if active_first and repository_name is None and snapshot != "latest" and snapshot:
        active = read_repository(restic, active_repository_url(delivered, now), env, host=host)
        if active.status == UNREADABLE:
            raise RotationError(f"active repository '{active.name}' cannot be read"
                                + (f" ({active.detail})" if active.detail else ""))
        if active.status == OK and any(_id_matches(snap, snapshot) for snap in active.snapshots):
            return find_snapshot([active], snapshot)
    if repository_name is not None:
        validate_repository_name(repository_name, now)
        reads = [read_repository(restic, repository_url(delivered, repository_name), env, host=host)]
        if reads[0].status != OK:
            raise RotationError(f"repository '{repository_name}' is {reads[0].status}"
                                + (f" ({reads[0].detail})" if reads[0].detail else ""))
    else:
        reads = read_candidates(restic, delivered, env, now, host=host)
    return newest_daily(reads) if snapshot == "latest" else find_snapshot(reads, snapshot)


# --- Retention across repositories -----------------------------------------------------

def _keep_group(entries: List[Tuple[datetime.datetime, Tuple[str, str]]]) -> set:
    """restic's `forget` rules for one group: the first snapshot (newest first) of each bucket, for the N newest buckets."""
    rules = [[KEEP_DAILY, lambda t: (t.year, t.month, t.day), None],
             [KEEP_WEEKLY, lambda t: tuple(t.isocalendar())[:2], None],
             [KEEP_MONTHLY, lambda t: (t.year, t.month), None]]
    kept = set()
    for when, key in sorted(entries, key=lambda entry: entry[0], reverse=True):
        for rule in rules:
            if rule[0] > 0 and rule[1](when) != rule[2]:
                kept.add(key)
                rule[2] = rule[1](when)
                rule[0] -= 1
    return kept


def forget_plan(reads: Sequence[RepoRead]) -> Dict[str, List[str]]:
    """Snapshot ids to forget per repository, as if all repositories were one.

    Fails closed: when any repository could not be read, nothing may be forgotten. Only snapshots
    tagged `daily` are considered; groups are `host,paths` like restic's default.
    """
    unreadable = [read for read in reads if read.status == UNREADABLE]
    if unreadable:
        raise RotationError(f"not readable: {_names(unreadable)}")
    groups: Dict[tuple, list] = {}
    for read in reads:
        for snap in read.snapshots:
            if DAILY_TAG in _tags(snap):
                group = (snap.get("hostname") or "", tuple(snap.get("paths") or ()))
                groups.setdefault(group, []).append((parse_time(snap["time"]), (read.name, snap["id"])))
    kept = set().union(*(_keep_group(entries) for entries in groups.values()))
    plan = {}
    for read in reads:
        ids = [snap["id"] for snap in read.snapshots
               if DAILY_TAG in _tags(snap) and (read.name, snap["id"]) not in kept]
        if ids:
            plan[read.name] = ids
    return plan


def staging_forget_plan(reads: Sequence[RepoRead], host: str) -> Dict[str, List[str]]:
    """Staging-set snapshot ids to forget per repository: keep the newest STAGING_KEEP_LAST of `host` over all.

    The group is the host (the tag is the filter), as with `--group-by host,tag`: the paths of a staging
    set change with every selected build, so restic's default `host,paths` groups would never thin
    them. Fails closed like `forget_plan`: when any repository could not be read, nothing is forgotten.
    """
    unreadable = [read for read in reads if read.status == UNREADABLE]
    if unreadable:
        raise RotationError(f"not readable: {_names(unreadable)}")
    entries = sorted(((parse_time(snap["time"]), read.name, snap["id"])
                      for read in reads for snap in read.snapshots
                      if STAGING_TAG in _tags(snap) and snap.get("hostname") == host),
                     key=lambda entry: entry[0], reverse=True)
    plan: Dict[str, List[str]] = {}
    for _, name, snapshot_id in entries[STAGING_KEEP_LAST:]:
        plan.setdefault(name, []).append(snapshot_id)
    return plan
