#!/usr/bin/env python3
import os
import sys
import json
import hashlib
import argparse
import gzip
import re
import subprocess
import shutil
import signal
import tempfile
import time
import uuid
import contextlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import restic_rotation as rotation
import stack_recovery

RESTIC_BIN = os.environ.get("RESTIC_BIN_OVERRIDE") or shutil.which("restic") or "/usr/bin/restic"
DEBUG = os.environ.get("DEBUG") == "1"

MAX_SNAPSHOT_WINDOW_MINUTES = int(os.environ.get("MAX_SNAPSHOT_WINDOW_MINUTES", "30"))
MAX_SNAPSHOT_WINDOW_HOURS = int(os.environ.get("MAX_SNAPSHOT_WINDOW_HOURS", "0"))

ENV_ALIASES = {
    "staging": ["staging", "stage"],
    "stage": ["stage", "staging"],
    "production": ["production", "prod"],
    "prod": ["prod", "production"],
}


def log(msg: str) -> None:
    print(f"[RESTORE] {msg}")


# The drill imports into staging in parallel and every import queues on the host-wide
# recovery lock for about half a minute each, so the later ones wait for minutes.
# stack_recovery's own 300 s default stays for every other caller and target.
STAGING_LOCK_TIMEOUT_SECONDS = 45 * 60.0
# Must equal the text stack_recovery raises when its lock wait runs out.
LOCK_TIMEOUT_MESSAGE = "timed out waiting for destination recovery lock"
STAGING_ENV_NAMES = ("staging", "stage")
# Only these targets keep the live database while the new one is imported; staging data is a nightly copy.
PRODUCTION_ENV_NAMES = ("production", "prod")
CAPACITY_DECLINE_REASON = "insufficient_capacity"
WITHOUT_KEPT_COPY_FLAG = "--without-kept-copy"


def import_lock_options(target_env) -> dict:
    """Extra RecoveryTransaction options for an import into target_env (empty keeps the default wait)."""
    if target_env in STAGING_ENV_NAMES:
        return {"lock_timeout": STAGING_LOCK_TIMEOUT_SECONDS}
    return {}


def failure_label(exc: BaseException) -> str:
    """What the import failure log line names: the class, plus the fixed recovery message for RecoveryError."""
    name = type(exc).__name__
    if not isinstance(exc, stack_recovery.RecoveryError):
        return name
    if str(exc) == LOCK_TIMEOUT_MESSAGE:
        return f"{name}: recovery_lock_timeout"
    # Printable ASCII only: a few messages carry a name (file, project) and must not smuggle control sequences.
    message = re.sub(r"[^\x20-\x7e]", "?", " ".join(str(exc).split()))[:200]
    return f"{name}: {message}" if message else name


def run_cmd(cmd, env=None, check=True):
    if DEBUG:
        log(f"DEBUG CMD: {' '.join(cmd)}")
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if check and res.returncode != 0:
        print(f"ERROR executing {' '.join(cmd)}")
        if res.stderr.strip():
            print(res.stderr)
        if res.stdout.strip():
            print(res.stdout)
        sys.exit(1)
    return res


def require_known_env(env_name: str, flag: str) -> None:
    """Reject an environment name that is not one of the known ones (INF-33 S1).

    The compose project is built as `f"{app}_{env}"`, and the separator is an
    ordinary underscore, so the boundary is ambiguous while `env` is free text:
    `--app foo --target-env bar_staging` and `--app foo_bar --target-env staging`
    resolve to the same project. Constraining the env side removes the second
    spelling.

    This closes the AMBIGUITY, not the whole finding. A caller can still name a
    different application directly (`--app other_app --target-env staging`).
    Preventing that needs an allowlist of valid app names, which this script has
    no source for -- it belongs at the boundary that already knows the registry.
    """
    if env_name not in ENV_ALIASES:
        known = ", ".join(sorted(ENV_ALIASES))
        log(f"ERROR: {flag} must be one of: {known} (got '{env_name}').")
        sys.exit(1)


def candidate_projects(app: str, env_name: str):
    envs = ENV_ALIASES.get(env_name, [env_name])
    seen = set()
    out = []
    for e in envs:
        p = f"{app}_{e}"
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def find_compose_container(project: str, service: str) -> str:
    res = subprocess.run(
        ["docker", "ps", "-q",
         "-f", f"label=com.docker.compose.project={project}",
         "-f", f"label=com.docker.compose.service={service}"],
        capture_output=True,
        text=True,
    )
    ids = [x for x in res.stdout.splitlines() if x.strip()]
    if ids:
        return ids[0].strip()

    res = subprocess.run(["docker", "ps", "-q", "-f", f"name={project}_{service}"], capture_output=True, text=True)
    return res.stdout.strip()


def find_db_container_id(project_candidates):
    for project in project_candidates:
        cid = find_compose_container(project, "db")
        if cid:
            return cid, project
    return "", ""


def resolve_target_database(app: str, target_env: str):
    """Resolve the local, labelled destination DB after receiver authorization."""
    require_known_env(target_env, "--target-env")
    projects = candidate_projects(app, target_env)
    container_id, project = find_db_container_id(projects)
    if not container_id:
        raise RuntimeError("authorized destination database was not found")
    db_user, db_name = get_db_credentials(container_id)
    if not db_user or not db_name:
        raise RuntimeError("destination database labels are incomplete")
    return project, container_id, db_user, db_name


class ContainerStartWatcher:
    """Collects the container create/start events of one compose project while it runs.

    The daemon's own event history is a 256 entry ring buffer, and on a host with
    healthchecks that is a quarter of an hour at best, shorter than an import. A
    listener started before the window covers all of it, and it sees a container
    that was started and removed again (`docker compose run --rm`), which a
    comparison of container states cannot.

    Best effort: if the listener cannot be started or dies, that is reported once
    and the state comparison stands on its own.
    """

    def __init__(self, project: str):
        self._project = project
        self._out = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
        self._proc = None
        self._warned = False
        try:
            self._proc = subprocess.Popen(
                [
                    "docker", "events",
                    "--since", str(int(time.time())),
                    "--filter", f"label=com.docker.compose.project={project}",
                    "--filter", "type=container",
                    "--filter", "event=create", "--filter", "event=start",
                    "--format", "{{.Actor.ID}} {{.Actor.Attributes.name}}",
                ],
                stdout=self._out,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError as exc:
            self._warn(f"could not start the Docker events listener: {exc}")

    def _warn(self, reason: str) -> None:
        if not self._warned:
            self._warned = True
            log(f"WARNING: {reason}; checking container state only for '{self._project}'.")

    def started(self) -> list:
        """(container id, name) for every create/start seen since the watcher began."""
        if self._proc is None:
            return []
        if self._proc.poll() is not None and self._proc.returncode != 0:
            self._warn("the Docker events listener exited early")
            return []
        self._out.flush()
        self._out.seek(0)
        seen = []
        for line in self._out.read().splitlines():
            cid, _, name = line.strip().partition(" ")
            if cid:
                seen.append((cid, name))
        return seen

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._out.close()


def get_db_credentials(container_id: str):
    res = run_cmd(["docker", "inspect", container_id], check=True)
    data = json.loads(res.stdout)[0]
    labels = data.get("Config", {}).get("Labels", {}) or {}
    return labels.get("backup.pg.user"), labels.get("backup.pg.db")


def get_latest_snapshot(env: dict):
    snaps = json.loads(run_cmd([RESTIC_BIN, "snapshots", "--latest", "1", "--tag", "daily", "--json"], env=env).stdout)
    if not snaps:
        log("ERROR: No snapshots found.")
        sys.exit(1)
    snaps.sort(key=lambda s: s["time"], reverse=True)
    return snaps[0]["id"], snaps[0]["time"]


def get_snapshot_by_id(env: dict, snapshot_id: str):
    res = run_cmd([RESTIC_BIN, "snapshots", snapshot_id, "--json"], env=env)
    snaps = json.loads(res.stdout)
    if not snaps:
        log(f"ERROR: Snapshot '{snapshot_id}' not found.")
        sys.exit(1)
    tags = snaps[0].get("tags") or []
    if "hram-staging-set" in tags and "daily" not in tags:
        log(f"ERROR: Snapshot '{snapshot_id}' is a staging-set snapshot, not a daily backup; refusing to restore it.")
        sys.exit(1)
    return snaps[0]["id"], snaps[0]["time"]


def resolve_rotated_snapshot(env: dict, snapshot_arg: str, repository_name=None):
    """Snapshot of a rotated remote repository family: the newest daily one across all repositories, or an
    explicit one. `env` is re-pointed at the repository that holds the chosen snapshot."""
    try:
        selection = rotation.resolve_selection(
            RESTIC_BIN, env["RESTIC_REPOSITORY"], env, datetime.now(timezone.utc), snapshot_arg, repository_name)
    except rotation.RotationError as exc:
        log(f"ERROR: {exc}.")
        sys.exit(1)
    for name in selection.unreadable:
        log(f"WARNING: repository {name} could not be read"
            + ("; it holds nothing newer than the chosen snapshot." if snapshot_arg == "latest" else "."))
    env["RESTIC_REPOSITORY"] = selection.url
    log(f"Snapshot repository: {selection.name}")
    return selection.snapshot["id"], selection.snapshot["time"]


def resolve_snapshot(env: dict, snapshot_arg: str, repository_name=None):
    if rotation.in_family(env.get("RESTIC_REPOSITORY", "")):
        return resolve_rotated_snapshot(env, snapshot_arg, repository_name)
    if repository_name:
        log("ERROR: --snapshot-repository applies only to a rotated repository (a remote URL ending in /restic).")
        sys.exit(1)
    if snapshot_arg == "latest":
        return get_latest_snapshot(env)
    return get_snapshot_by_id(env, snapshot_arg)


def list_sql_gz(env: dict, snapshot_id: str):
    out = run_cmd([RESTIC_BIN, "ls", snapshot_id], env=env).stdout
    return [ln.strip() for ln in out.splitlines() if ln.strip().endswith(".sql.gz")]


def parse_ts_from_path(path: str):
    base = os.path.basename(path)
    if base.endswith(".sql.gz"):
        base = base[:-7]
    parts = base.split("_")
    if not parts:
        return None
    ts = parts[-1]
    for fmt in ("%Y-%m-%dT%H%M%SZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(ts, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def snapshot_window(snap_time: datetime):
    if MAX_SNAPSHOT_WINDOW_MINUTES > 0:
        w = timedelta(minutes=MAX_SNAPSHOT_WINDOW_MINUTES)
    else:
        w = timedelta(hours=max(MAX_SNAPSHOT_WINDOW_HOURS, 1))
    return (snap_time - w, snap_time + timedelta(minutes=5))


def choose_dump_for_db(all_files, db_name: str, snap_time: datetime):
    min_time, max_time = snapshot_window(snap_time)
    suffix = f"_{db_name}_"

    candidates = []
    for f in all_files:
        if suffix not in os.path.basename(f):
            continue
        ts = parse_ts_from_path(f)
        if ts is None or not (min_time <= ts <= max_time):
            continue
        candidates.append((ts, f))

    if not candidates:
        log(f"ERROR: No dump found for db '{db_name}' within snapshot window.")
        log("Hint: increase MAX_SNAPSHOT_WINDOW_MINUTES temporarily.")
        sys.exit(1)

    candidates.sort(key=lambda x: x[0])
    return candidates[-1][1]


def _psql(tx, db_container_id: str, *args):
    if tx is None:
        return run_cmd(["docker", "exec", db_container_id, "psql", *args])
    child = tx.exec_psql(db_container_id, *args, stdout=subprocess.DEVNULL)
    if child.wait() != 0:
        raise RuntimeError("database command failed")


def reset_database(db_container_id: str, db_user: str, db_name: str, tx=None):
    log(f"-> Resetting DB '{db_name}' (drop + create)...")
    drop_sql = f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);'
    create_sql = f'CREATE DATABASE "{db_name}";'
    _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c", drop_sql)
    _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c", create_sql)


def assert_schema_healthy(db_container_id: str, db_user: str, db_name: str, tx=None):
    """Fail when a restored public base table has no primary key."""
    if tx is not None:
        tx.update_phase("checks", "running")
    missing_primary_keys_sql = """
        SELECT format('%I.%I', t.table_schema, t.table_name)
        FROM information_schema.tables AS t
        WHERE t.table_schema = 'public'
          AND t.table_type = 'BASE TABLE'
          AND NOT EXISTS (
              SELECT 1
              FROM information_schema.table_constraints AS tc
              WHERE tc.table_schema = t.table_schema
                AND tc.table_name = t.table_name
                AND tc.constraint_type = 'PRIMARY KEY'
          )
        ORDER BY t.table_schema, t.table_name;
    """
    command = [
        "docker", "exec", db_container_id,
        "psql", "-U", db_user, "-d", db_name,
        "-v", "ON_ERROR_STOP=1", "-Atc", missing_primary_keys_sql,
    ]
    try:
        if tx is None:
            result = run_cmd(command)
        else:
            proc = tx.exec_psql(db_container_id, "-U", db_user, "-d", db_name,
                                "-v", "ON_ERROR_STOP=1", "-Atc", missing_primary_keys_sql,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            stdout, stderr = proc.communicate()
            if proc.returncode:
                raise RuntimeError("schema health check failed")
            result = subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
    except BaseException:
        if tx is not None:
            with contextlib.suppress(Exception):
                tx.update_phase("checks", "failed", error_code="schema-check-failed")
        raise
    missing_tables = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if missing_tables:
        sample = missing_tables[:10]
        suffix = f" (+{len(missing_tables) - len(sample)} more)" if len(missing_tables) > len(sample) else ""
        log(
            "ERROR: Schema assertion failed: "
            f"{len(missing_tables)} public base table(s) have no primary key: "
            + ", ".join(sample) + suffix
        )
        if tx is not None:
            tx.update_phase("checks", "failed", error_code="schema-assertion-failed")
        sys.exit(1)

    if tx is not None:
        tx.update_phase("checks", "completed")
    log("-> Schema assertion passed: every public base table has a primary key.")


def stream_restore_into_psql(env: dict, snapshot_id: str, dump_path: str, db_container_id: str, db_user: str, db_name: str, tx=None):
    log("-> Importing dump (streamed from restic)...")

    p_dump = subprocess.Popen(
        [RESTIC_BIN, "dump", snapshot_id, dump_path],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    p_gunzip = subprocess.Popen(
        ["gzip", "-dc"],
        stdin=p_dump.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        if tx is None:
            subprocess.run(
                ["docker", "exec", "-i", db_container_id, "psql", "-U", db_user, "-d", db_name, "-v", "ON_ERROR_STOP=1"],
                stdin=p_gunzip.stdout, check=True, stdout=subprocess.DEVNULL,
            )
        else:
            child = tx.exec_psql(db_container_id, "-i", "-U", db_user, "-d", db_name,
                                 "-v", "ON_ERROR_STOP=1", stdin=p_gunzip.stdout,
                                 stdout=subprocess.DEVNULL)
            if child.wait() != 0:
                raise RuntimeError("database import command failed")
    finally:
        if p_dump.stdout:
            p_dump.stdout.close()
        if p_gunzip.stdout:
            p_gunzip.stdout.close()

    dump_err = (p_dump.stderr.read() or b"").decode("utf-8", errors="replace").strip()
    gz_err = (p_gunzip.stderr.read() or b"").decode("utf-8", errors="replace").strip()
    dump_rc = p_dump.wait()
    gz_rc = p_gunzip.wait()

    if dump_rc != 0:
        raise RuntimeError(f"restic dump failed: {dump_err}")
    if gz_rc != 0:
        raise RuntimeError(f"gunzip failed: {gz_err}")


def stream_restore_from_local_file(dump_file: Path, db_container_id: str, db_user: str, db_name: str, tx=None):
    log(f"-> Importing dump from local file: {dump_file}")

    with dump_file.open("rb") as src:
        p_gunzip = subprocess.Popen(
            ["gzip", "-dc"],
            stdin=src,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        try:
            command = ["docker", "exec", "-i", db_container_id, "psql", "-U", db_user, "-d", db_name, "-v", "ON_ERROR_STOP=1"]
            if tx is None:
                subprocess.run(command, stdin=p_gunzip.stdout, check=True, stdout=subprocess.DEVNULL)
            else:
                child = tx.exec_psql(db_container_id, "-i", "-U", db_user, "-d", db_name,
                                     "-v", "ON_ERROR_STOP=1", stdin=p_gunzip.stdout,
                                     stdout=subprocess.DEVNULL)
                with stopped_on_interruption(child):
                    if child.wait() != 0:
                        raise RuntimeError("database import command failed")
        finally:
            if p_gunzip.stdout:
                p_gunzip.stdout.close()

        gz_err = (p_gunzip.stderr.read() or b"").decode("utf-8", errors="replace").strip()
        gz_rc = p_gunzip.wait()
        if gz_rc != 0:
            raise RuntimeError(f"gunzip failed: {gz_err}")


@contextlib.contextmanager
def stopped_on_interruption(child):
    """A client left running after an interruption could still write, also into a database that is put back."""
    try:
        yield
    except BaseException:
        with stack_recovery.interrupts_held(), contextlib.suppress(Exception):
            child.terminate()
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        raise


def run_migrations(project: str, tx=None):
    log("-> Running migrations...")
    if tx is None:
        be_id = find_compose_container(project, "backend")
        if not be_id:
            raise RuntimeError("backend container not found; required migrations were not run")
        subprocess.run(["docker", "exec", "-i", be_id, "python", "manage.py", "migrate", "--noinput"],
                       check=True, stdout=subprocess.DEVNULL)
    else:
        tx.update_phase("migration", "running")
        try:
            child = tx.run_migrations(stdout=subprocess.DEVNULL)
            with stopped_on_interruption(child):
                if child.wait() != 0:
                    raise RuntimeError("database migration command failed")
        except BaseException:
            with contextlib.suppress(Exception):
                tx.update_phase("migration", "failed", error_code="migration-failed")
            raise
        tx.update_phase("migration", "completed")
    log("✅ Migration successful.")


def import_database(tx, dump_file: Path, db_container_id: str, db_user: str, db_name: str) -> None:
    """Database-only recovery phase for framed receivers; caller owns later phases."""
    tx.mark_database_started()
    reset_database(db_container_id, db_user, db_name, tx=tx)
    stream_restore_from_local_file(dump_file, db_container_id, db_user, db_name, tx=tx)
    tx.update_phase("database", "completed")


# WM-INF-129: cutover with a recoverable copy. The live database is renamed, not dropped, so the last verified state exists until the
# new one is verified; the state of the swap lives in Postgres and in the recovery record, so it survives an interruption.
SAFE_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,62}$")
# Free space kept beyond the estimated need; the estimate is a hypothesis (see require_capacity), not a measurement.
CAPACITY_RESERVE_BYTES = 1 << 30


class InsufficientCapacity(RuntimeError):
    """The host cannot keep a recoverable copy next to the new state; the refresh is declined before anything changes."""


def previous_database_name(db_name: str, operation_id: str) -> str:
    digest = hashlib.sha256(operation_id.encode("utf-8")).hexdigest()[:12]
    return f"{db_name[:40]}__prev_{digest}"


def _safe_db_name(name: str) -> str:
    if not isinstance(name, str) or not SAFE_DB_NAME_RE.fullmatch(name):
        raise RuntimeError("unsafe database name")
    return name


PREVIOUS_NAME_RE = re.compile(r"^.{1,40}__prev_[0-9a-f]{12}$")


def _previous_name(previous: str, db_name: str | None = None) -> str:
    """The name of the kept copy must be one `previous_database_name` produces; the recovery record is state on disk and is not trusted
    to name an arbitrary database of the instance."""
    _safe_db_name(previous)
    if not PREVIOUS_NAME_RE.fullmatch(previous) or (db_name is not None and not previous.startswith(db_name[:40] + "__prev_")):
        raise RuntimeError("unexpected previous database name")
    return previous


def _psql_output(tx, db_container_id: str, *args) -> str:
    """psql output; with `tx=None` (the prepare phase: no transaction, nothing stopped) a plain read-only `docker exec`."""
    if tx is None:
        result = subprocess.run(["docker", "exec", db_container_id, "psql", *args], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=60)
        if result.returncode:
            raise RuntimeError("database command failed")
        return result.stdout
    proc = tx.exec_psql(db_container_id, *args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    stdout, _ = proc.communicate()
    if proc.returncode:
        raise RuntimeError("database command failed")
    return stdout


def database_exists(tx, db_container_id: str, db_user: str, name: str) -> bool:
    out = _psql_output(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-Atc",
                       f"SELECT 1 FROM pg_database WHERE datname='{_safe_db_name(name)}';")
    return out.strip() == "1"


def database_size_bytes(tx, db_container_id: str, db_user: str, name: str) -> int:
    out = _psql_output(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-Atc",
                       f"SELECT pg_database_size('{_safe_db_name(name)}');")
    return int(out.strip() or 0)


def require_capacity(free_bytes: int, live_db_bytes: int, dump_bytes: int, reserve: int = CAPACITY_RESERVE_BYTES) -> None:
    """Decline when the host cannot hold the live database AND the new one.

    Hypothesis, not a measurement: the new database is not larger than max(live database, 2 x the UNCOMPRESSED dump text); the spooled
    compressed dump is already on disk and is not counted again. A wrong estimate declines too much or too little; the reserve and the
    first real run on the staging host are the check.
    """
    needed = max(live_db_bytes, 2 * dump_bytes) + reserve
    if free_bytes < needed:
        raise InsufficientCapacity("insufficient capacity to keep a recoverable copy")


def _disconnect_database(tx, db_container_id: str, db_user: str, name: str) -> None:
    _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c",
          f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='{_safe_db_name(name)}' AND pid <> pg_backend_pid();")


def swap_in_database(tx, dump_file: Path, db_container_id: str, db_user: str, db_name: str, previous: str) -> None:
    """Keep the live database as `previous` and import the prepared dump into a fresh `db_name`."""
    _safe_db_name(db_name)
    _previous_name(previous, db_name)
    tx.mark_database_started()
    if database_exists(tx, db_container_id, db_user, previous):
        raise RuntimeError("a previous database copy already exists for this operation")
    had_live = database_exists(tx, db_container_id, db_user, db_name)
    tx.update_cutover(database_previous=previous, database_had_live=had_live, database_swap="renaming")
    if had_live:
        _disconnect_database(tx, db_container_id, db_user, db_name)
        _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c",
              f'ALTER DATABASE "{db_name}" RENAME TO "{previous}";')
    tx.update_cutover(database_swap="renamed")
    _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c", f'CREATE DATABASE "{db_name}";')
    tx.update_cutover(database_swap="created")
    stream_restore_from_local_file(dump_file, db_container_id, db_user, db_name, tx=tx)
    tx.update_phase("database", "completed")
    tx.update_cutover(database_swap="imported")


def rollback_database(tx, db_container_id: str, db_user: str, db_name: str) -> None:
    """Idempotent: put the previous database back under its name. Safe to repeat after any interruption.

    Raises when the swap had begun and the previous copy cannot be found: the last verified state cannot be shown, so the caller keeps
    the startup gate blocked and reports the outstanding recovery.
    """
    cutover = tx.record.get("cutover") or {}
    previous = cutover.get("database_previous")
    swap = cutover.get("database_swap")
    if not previous or not swap:
        return
    _safe_db_name(db_name)
    _previous_name(previous, db_name)
    if database_exists(tx, db_container_id, db_user, previous):
        # Recorded BEFORE the first destructive step: if this rollback is interrupted after the rename back, the next one finds no
        # previous copy but a live database and knows the restore was already done.
        tx.update_cutover(database_swap="restoring")
        if database_exists(tx, db_container_id, db_user, db_name):
            _disconnect_database(tx, db_container_id, db_user, db_name)
            _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c",
                  f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);')
        _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c",
              f'ALTER DATABASE "{previous}" RENAME TO "{db_name}";')
    elif cutover.get("database_had_live") and swap == "restoring" and database_exists(tx, db_container_id, db_user, db_name):
        pass  # the rename back completed before the interruption: the verified database is in place under its name
    elif cutover.get("database_had_live") and swap in {"renamed", "created", "imported", "restoring"}:
        raise RuntimeError("the previous database copy is missing; the last verified state cannot be shown")
    elif not cutover.get("database_had_live") and swap in {"renamed", "created", "imported"}:
        # No database existed before the cutover: whatever was created (the journal may lag the CREATE) is removed again.
        if database_exists(tx, db_container_id, db_user, db_name):
            _disconnect_database(tx, db_container_id, db_user, db_name)
            _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c",
                  f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);')
    tx.update_cutover(database_swap="restored")


def discard_previous_database(tx, db_container_id: str, db_user: str, previous: str, db_name: str | None = None) -> None:
    """After a verified cutover: the old state is no longer needed. Bounded retention: nothing keeps it."""
    _previous_name(previous, db_name)
    _psql(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c",
          f'DROP DATABASE IF EXISTS "{previous}" WITH (FORCE);')
    with contextlib.suppress(Exception):
        # The journal speaks about this cutover's own copy, not about an older one removed on the way.
        if tx.record["cutover"].get("database_previous") == previous:
            tx.update_cutover(database_previous_dropped=True)


def uncompressed_dump_bytes(dump_file: Path) -> int:
    """Size of the SQL text in the dump. Counted, because the gzip trailer wraps at 4 GiB."""
    total = 0
    with gzip.open(dump_file, "rb") as stream:
        while chunk := stream.read(1 << 20):
            total += len(chunk)
    return total


def database_free_bytes(db_container_id: str) -> int:
    """Free bytes on the filesystem of the data directory, seen from the db container (the Docker disk of the host)."""
    result = subprocess.run(
        ["docker", "exec", db_container_id, "sh", "-c", 'df -Pk "${PGDATA:-/var/lib/postgresql/data}"'],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    lines = result.stdout.splitlines()
    fields = lines[-1].split() if result.returncode == 0 and lines else []
    if len(fields) < 6 or not fields[3].isdigit():
        raise RuntimeError("free space of the database disk could not be determined")
    return int(fields[3]) * 1024


def kept_copy_names(tx, db_container_id: str, db_user: str, db_name: str) -> list:
    """The kept copies of this database, read from Postgres: the recovery record forgets them after a later operation."""
    out = _psql_output(tx, db_container_id, "-U", db_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-Atc",
                       "SELECT datname FROM pg_database ORDER BY datname;")
    pattern = re.escape(db_name[:40]) + r"__prev_[0-9a-f]{12}"
    return [name.strip() for name in out.splitlines() if re.fullmatch(pattern, name.strip())]


def plan_kept_copy_space(tx, db_container_id: str, db_user: str, db_name: str, dump_bytes: int,
                         reclaim: bool = True) -> list:
    """Older kept copies that must be removed to make room for this restore's own copy (usually none).

    Raises InsufficientCapacity when the new database does not fit next to the live one. Changes nothing; with `tx=None` nothing
    needs to be stopped either.
    """
    live = database_exists(tx, db_container_id, db_user, db_name)
    live_bytes = database_size_bytes(tx, db_container_id, db_user, db_name) if live else 0
    free = database_free_bytes(db_container_id)
    try:
        require_capacity(free, live_bytes, dump_bytes)
        return []
    except InsufficientCapacity:
        # Without a live database there is no own copy to make room for, and an older copy may be all that is left.
        older = kept_copy_names(tx, db_container_id, db_user, db_name) if live and reclaim else []
        if not older:
            raise
        reclaimable = sum(database_size_bytes(tx, db_container_id, db_user, name) for name in older)
        require_capacity(free + reclaimable, live_bytes, dump_bytes)
        return older


def discard_older_copies(tx, db_container_id: str, db_user: str, db_name: str, keep: str | None) -> None:
    """After a successful restore only `keep` remains. A failure here does not fail the restore; the next one tries again."""
    remaining = []
    try:
        remaining = [name for name in kept_copy_names(tx, db_container_id, db_user, db_name) if name != keep]
        while remaining:
            discard_previous_database(tx, db_container_id, db_user, remaining[0], db_name)
            log(f"Removed the older kept copy: {remaining.pop(0)}")
    except Exception as exc:
        names = f"; still present: {', '.join(remaining)}" if remaining else ""
        log(f"WARNING: an older kept copy could not be removed ({failure_label(exc)}){names}.")


def abort_restore(tx, db_container_id: str, db_user: str, db_name: str, failed_phase: str) -> bool:
    """Put the previous database back; True when the application was released to run on it again.

    It stays blocked when what is put back cannot be shown to be verified data: an earlier recovery never finished, or there was
    no database at all.
    """
    def undo():
        tx.stop_recovery_containers()
        rollback_database(tx, db_container_id, db_user, db_name)

    # A second interruption must not stop the rollback or the verification half way.
    with stack_recovery.interrupts_held():
        keep_blocked = tx.unverified_data or (tx.record.get("cutover") or {}).get("database_had_live") is False
        # A `complete` that failed after marking the record must not leave a success behind.
        tx.record["status"] = "recovery-required"
        tx.rollback_cutover(undo, failed_phase=failed_phase, check_backend_http=False, keep_blocked=keep_blocked)
    return not keep_blocked


def pending_repair_ids(project: str, app: str, source: str) -> list:
    """Repairs that earlier, rolled-back restores left open; a successful production restore closes them."""
    try:
        items = stack_recovery.pending_repairs(project, app, source)
    except (OSError, stack_recovery.RecoveryError) as exc:
        log(f"WARNING: open repairs could not be read ({failure_label(exc)}); this restore closes none of them.")
        return []
    return [item["repair_id"] for item in items if item.get("status") == "pending"]


def restore_keeping_previous_database(tx, dump_file: Path, project: str, db_container_id: str, db_user: str, db_name: str,
                                      operation_id: str, dump_bytes: int, repair_ids=()) -> str | None:
    """Rename, import, migrate, check. Any failure or interruption puts the previous database back.

    Returns the name of the kept copy, or None when the application had no database.
    """
    # Unique per attempt: a retried operation id must not collide with the copy its earlier success left.
    previous = previous_database_name(db_name, f"{operation_id}:{uuid.uuid4().hex}")
    phase = "capacity"
    try:
        # From here a killed process is visible to the next run, which restores before it does anything else.
        tx.begin_cutover()
        tx.mark_database_started()
        for name in plan_kept_copy_space(tx, db_container_id, db_user, db_name, dump_bytes,
                                         reclaim=not tx.unverified_data):
            log(f"Removing the older kept copy {name}: its space is needed for the copy of this restore.")
            discard_previous_database(tx, db_container_id, db_user, name, db_name)
        phase = "import"
        swap_in_database(tx, dump_file, db_container_id, db_user, db_name, previous)
        phase = "migration"
        run_migrations(project, tx=tx)
        phase = "checks"
        assert_schema_healthy(db_container_id, db_user, db_name, tx=tx)
        phase = "health"
        tx.complete(artifacts="not_applicable", migration="completed", checks="completed", satisfy_repair_ids=repair_ids)
    except BaseException:
        try:
            abort_restore(tx, db_container_id, db_user, db_name, phase)
        except BaseException as exc:
            with contextlib.suppress(OSError):
                log(f"ERROR: The previous database could not be put back ({failure_label(exc)}).")
        raise
    return previous if tx.record["cutover"].get("database_had_live") else None


def restore_is_interrupted(project: str) -> bool:
    """True when an earlier restore of this project still has to put its previous database back."""
    record = stack_recovery.read_status(project) or {}
    return (record.get("status") != "completed"
            and (record.get("cutover") or {}).get("state") in stack_recovery.CUTOVER_UNRESOLVED)


def operation_already_restored(project: str, operation_id: str) -> bool:
    """A replay of a successful operation must report it, however full the disk is by now."""
    try:
        record = stack_recovery.read_status(project) or {}
    except (OSError, stack_recovery.RecoveryError):
        return False
    return (record.get("operation_id") == operation_id and record.get("status") == "completed"
            and record.get("refresh") != "failed")


@contextlib.contextmanager
def hangup_as_interrupt():
    """A dropped SSH session must unwind like Ctrl-C so the previous database is put back; SIGHUP would just kill."""
    hangup = getattr(signal, "SIGHUP", None)
    if hangup is None or signal.getsignal(hangup) == signal.SIG_IGN:
        yield
        return

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous_handler = signal.signal(hangup, interrupt)
    try:
        yield
    finally:
        signal.signal(hangup, previous_handler or signal.SIG_DFL)


def log_restore_outcome(tx_context, production: bool) -> None:
    record = getattr(tx_context, "record", None)
    if record is None:
        return
    log(stack_recovery.recovery_result(record))
    if not production:
        return
    if record.get("status") != "completed":
        log("Recovery is outstanding: the application stays blocked.")
    elif record.get("rollback") == "completed":
        log(f"The previous database is in place; observed application state: {record.get('application', 'unknown')}.")


def check_remote_version(repository):
    if not repository.lower().startswith(("b2:", "s3:")):
        return True
    try:
        from restic_version import ResticTooOld, require_b2_version
    except ImportError:
        log("restic_version_floor: version check unavailable, refusing to open a B2 repository")
        return False
    try:
        require_b2_version(RESTIC_BIN)
    except ResticTooOld as exc:
        log(str(exc))
        return False
    return True


def mode_in_place(args):
    """Original same-server flow: restic snapshot -> staging DB on same host."""
    env = os.environ.copy()
    if not check_remote_version(env.get("RESTIC_REPOSITORY", "")):
        return 1
    if not env.get("RESTIC_REPOSITORY") or not env.get("RESTIC_PASSWORD"):
        log("ERROR: RESTIC_REPOSITORY / RESTIC_PASSWORD not set.")
        sys.exit(1)

    if args.target_env != "staging":
        log("ERROR: --mode in-place currently only supports --target-env staging.")
        sys.exit(1)

    projects = candidate_projects(args.app, args.target_env)
    log(f"Looking for Docker services in projects: {projects} ...")

    db_container_id, matched_project = find_db_container_id(projects)
    if not db_container_id:
        log(f"ERROR: DB container not found for any of: {projects}. Is staging running?")
        sys.exit(1)

    log(f"Using compose project: {matched_project}")

    db_user, db_name = get_db_credentials(db_container_id)
    if not db_user or not db_name:
        log("ERROR: DB container is missing backup.pg.user / backup.pg.db labels.")
        sys.exit(1)

    log(f"Resolving snapshot '{args.snapshot}'...")
    snapshot_id, snap_time_str = resolve_snapshot(env, args.snapshot, getattr(args, "snapshot_repository", None))
    log(f"Using Snapshot ID: {snapshot_id}")
    log(f"Snapshot Date: {snap_time_str}")

    snap_time = datetime.fromisoformat(snap_time_str.replace("Z", "+00:00"))

    all_files = list_sql_gz(env, snapshot_id)
    dump_path = choose_dump_for_db(all_files, db_name, snap_time)
    log(f"Selected dump for db '{db_name}': {dump_path}")

    operation_id = getattr(args, "operation_id", None) or uuid.uuid4().hex
    tx_context = stack_recovery.RecoveryTransaction(
        matched_project, args.app, operation_id, getattr(args, "recovery_source", None) or "restic",
        expected_final="preserve", auto_restart=True,
        origin_run_id=getattr(args, "origin_run_id", None),
        origin_attempt=getattr(args, "origin_attempt", None),
    )
    try:
        with tx_context as tx:
            if tx.already_completed:
                log(stack_recovery.recovery_result(tx.record))
                return 0
            tx.mark_database_started()
            reset_database(db_container_id, db_user, db_name, tx=tx)
            stream_restore_into_psql(env, snapshot_id, dump_path, db_container_id, db_user, db_name, tx=tx)
            tx.update_phase("database", "completed")
            run_migrations(matched_project, tx=tx)
            assert_schema_healthy(db_container_id, db_user, db_name, tx=tx)
            tx.complete(artifacts="not_applicable", migration="completed", checks="completed")
            log(stack_recovery.recovery_result(tx.record))
    except Exception as e:
        log(f"ERROR: Import failed ({failure_label(e)}).")
        if getattr(tx_context, "record", None) is not None:
            log(stack_recovery.recovery_result(tx_context.record))
        sys.exit(1)

    log(f"✅ App {args.app} successfully restored to staging.")
    return 0


def mode_dump_only(args):
    """Cross-server source side: dump a snapshot's .sql.gz to a local file + manifest, no DB ops."""
    env = os.environ.copy()
    if not check_remote_version(env.get("RESTIC_REPOSITORY", "")):
        return 1
    if not env.get("RESTIC_REPOSITORY") or not env.get("RESTIC_PASSWORD"):
        log("ERROR: RESTIC_REPOSITORY / RESTIC_PASSWORD not set.")
        sys.exit(1)

    if not args.source_env:
        log("ERROR: --mode dump-only requires --source-env.")
        sys.exit(1)
    require_known_env(args.source_env, "--source-env")
    if not args.output_dir:
        log("ERROR: --mode dump-only requires --output-dir.")
        sys.exit(1)

    projects = candidate_projects(args.app, args.source_env)
    log(f"Looking for source-env Docker services in projects: {projects} ...")

    db_container_id, matched_project = find_db_container_id(projects)
    if not db_container_id:
        log(f"ERROR: Source-env DB container not found for any of: {projects}. Is the source stack running?")
        sys.exit(1)

    log(f"Using compose project: {matched_project}")

    db_user, db_name = get_db_credentials(db_container_id)
    if not db_user or not db_name:
        log("ERROR: Source DB container is missing backup.pg.user / backup.pg.db labels.")
        sys.exit(1)

    log(f"Resolving snapshot '{args.snapshot}'...")
    snapshot_id, snap_time_str = resolve_snapshot(env, args.snapshot, getattr(args, "snapshot_repository", None))
    log(f"Using Snapshot ID: {snapshot_id}")
    log(f"Snapshot Date: {snap_time_str}")

    snap_time = datetime.fromisoformat(snap_time_str.replace("Z", "+00:00"))

    all_files = list_sql_gz(env, snapshot_id)
    dump_path = choose_dump_for_db(all_files, db_name, snap_time)
    log(f"Selected dump for db '{db_name}': {dump_path}")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    out_file = output_dir / "dump.sql.gz"

    log(f"-> Dumping snapshot file -> {out_file}")
    with out_file.open("wb") as fh:
        proc = subprocess.run(
            [RESTIC_BIN, "dump", snapshot_id, dump_path],
            env=env,
            stdout=fh,
            stderr=subprocess.PIPE,
            check=False,
        )
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        log(f"ERROR: restic dump failed: {err}")
        sys.exit(1)

    try:
        os.chmod(out_file, 0o600)
    except OSError:
        pass

    manifest = {
        "app": args.app,
        "source_env": args.source_env,
        "source_project": matched_project,
        "source_db_name": db_name,
        "source_db_user": db_user,
        "snapshot_id": snapshot_id,
        "snapshot_time": snap_time_str,
        "dump_path_in_snapshot": dump_path,
        "dump_file": out_file.name,
    }
    manifest_file = output_dir / "manifest.json"
    manifest_file.write_text(json.dumps(manifest, indent=2))
    try:
        os.chmod(manifest_file, 0o600)
    except OSError:
        pass

    log(f"✅ dump-only complete: {out_file} (manifest: {manifest_file})")
    return 0


def mode_import_only(args):
    """Cross-server dest side: import a local .sql.gz into the dest app's DB. No restic ops."""
    if not args.target_env:
        log("ERROR: --mode import-only requires --target-env.")
        sys.exit(1)
    require_known_env(args.target_env, "--target-env")
    if not args.dump_file:
        log("ERROR: --mode import-only requires --dump-file.")
        sys.exit(1)

    dump_file = Path(args.dump_file)
    if not dump_file.is_file():
        log(f"ERROR: Dump file not found: {dump_file}")
        sys.exit(1)

    projects = candidate_projects(args.app, args.target_env)
    log(f"Looking for target-env Docker services in projects: {projects} ...")

    db_container_id, matched_project = find_db_container_id(projects)
    if not db_container_id:
        log(f"ERROR: Target-env DB container not found for any of: {projects}. Is the dest stack running?")
        sys.exit(1)

    log(f"Using compose project: {matched_project}")

    db_user, db_name = get_db_credentials(db_container_id)
    if not db_user or not db_name:
        log("ERROR: Target DB container is missing backup.pg.user / backup.pg.db labels.")
        sys.exit(1)

    operation_id = getattr(args, "operation_id", None) or uuid.uuid4().hex
    recovery_source = getattr(args, "recovery_source", None) or "manual"
    auto_restart = bool(getattr(args, "auto_restart", False))
    production = args.target_env in PRODUCTION_ENV_NAMES
    keep_copy = production and not getattr(args, "without_kept_copy", False)
    if production and not keep_copy:
        log(f"Override {WITHOUT_KEPT_COPY_FLAG}: the current database is dropped before the import; no copy of it is kept. "
            "A successful restore also removes any kept copy of an earlier restore.")

    tx_context = None
    try:
        dump_bytes = uncompressed_dump_bytes(dump_file) if keep_copy else 0
        while True:
            if keep_copy:
                # Before the transaction: a declined restore leaves the running application untouched.
                try:
                    plan_kept_copy_space(None, db_container_id, db_user, db_name, dump_bytes)
                except InsufficientCapacity:
                    if not (restore_is_interrupted(matched_project)
                            or operation_already_restored(matched_project, operation_id)):
                        raise
            tx_context = stack_recovery.RecoveryTransaction(
                matched_project, args.app, operation_id, recovery_source,
                expected_final="preserve" if auto_restart else "stopped",
                auto_restart=auto_restart,
                restart_left_stopped=bool(getattr(args, "restart_left_stopped", False)),
                origin_run_id=getattr(args, "origin_run_id", None),
                origin_attempt=getattr(args, "origin_attempt", None),
                **import_lock_options(args.target_env),
            )
            with tx_context as tx, hangup_as_interrupt() if production else contextlib.nullcontext():
                if tx.already_completed:
                    log(stack_recovery.recovery_result(tx.record))
                    return 0
                if production and tx.pending_rollback:
                    log("An earlier restore was interrupted; putting its previous database back first.")
                    if abort_restore(tx, db_container_id, db_user, db_name, "interrupted"):
                        continue  # the old state is complete again; this restore gets its own transaction
                previous = None
                repairs = pending_repair_ids(matched_project, args.app, recovery_source) if production else []
                if keep_copy:
                    previous = restore_keeping_previous_database(
                        tx, dump_file, matched_project, db_container_id, db_user, db_name, operation_id, dump_bytes, repairs)
                else:
                    import_database(tx, dump_file, db_container_id, db_user, db_name)
                    run_migrations(matched_project, tx=tx)
                    assert_schema_healthy(db_container_id, db_user, db_name, tx=tx)
                    tx.complete(artifacts="not_applicable", migration="completed", checks="completed",
                                satisfy_repair_ids=repairs)
                log(stack_recovery.recovery_result(tx.record))
                if production:
                    if previous:
                        log(f"Kept copy of the previous database: {previous} (removed by the next successful restore).")
                    discard_older_copies(tx, db_container_id, db_user, db_name, keep=previous)
            break
    except InsufficientCapacity:
        log(f"ERROR: Restore declined ({CAPACITY_DECLINE_REASON}): the database disk cannot hold the new database next to the "
            f"current one; the current database was not changed. To restore without a kept copy pass {WITHOUT_KEPT_COPY_FLAG}.")
        log_restore_outcome(tx_context, production)
        sys.exit(1)
    except Exception as e:
        log(f"ERROR: Import failed ({failure_label(e)}).")
        log_restore_outcome(tx_context, production)
        sys.exit(1)
    except BaseException:
        # Interruption or a failed schema check: production still says whether recovery is outstanding.
        if production:
            with contextlib.suppress(OSError):
                log_restore_outcome(tx_context, production)
        raise

    log(f"App {args.app} database restore completed for {args.target_env}; observed application state: {tx_context.record.get('application', 'unknown')}.")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Restore an app DB from a Restic snapshot. Supports same-host (in-place) and cross-host (dump-only / import-only) flows.",
    )
    parser.add_argument("--app", required=True)
    parser.add_argument(
        "--mode",
        default="in-place",
        choices=["in-place", "dump-only", "import-only"],
        help="in-place: original same-host flow (default). dump-only: extract snapshot to local file (source side of cross-server). import-only: import a local dump (dest side of cross-server).",
    )
    parser.add_argument("--target-env", help="Required for in-place and import-only.")
    parser.add_argument("--source-env", help="Required for dump-only (e.g. production).")
    parser.add_argument("--snapshot", default="latest", help="Used in in-place and dump-only modes.")
    parser.add_argument(
        "--snapshot-repository",
        help="Remote (rotated) repository holding the snapshot: 'restic' or 'restic-<yyyymmdd>'. "
             "Without it 'latest' is the newest daily snapshot across all repositories and an id is searched in all of them.",
    )
    parser.add_argument("--output-dir", help="Required for dump-only — where to write dump.sql.gz + manifest.json.")
    parser.add_argument("--dump-file", help="Required for import-only — path to a local .sql.gz produced by dump-only.")
    parser.add_argument("--operation-id", help="Stable recovery correlation ID supplied by an authorized retry.")
    parser.add_argument("--recovery-source", help="Bound source identity supplied by an authorized receiver.")
    parser.add_argument("--origin-run-id", help="Stable originating workflow run ID for repair evidence.")
    parser.add_argument("--origin-attempt", help="Originating workflow attempt number for repair evidence.")
    parser.add_argument("--auto-restart", action="store_true", help="Explicitly restore eligible application services after all checks pass.")
    parser.add_argument("--restart-left-stopped", action="store_true", help="Also restart previously stopped non-one-shot services after successful recovery.")
    parser.add_argument(
        WITHOUT_KEPT_COPY_FLAG, action="store_true",
        help="Production import-only: drop the current database before the import instead of keeping it until the new one "
             "is proven. For a disk that cannot hold both. A successful restore also removes any kept copy of an "
             "earlier restore.",
    )
    args = parser.parse_args()

    if args.mode == "in-place":
        if not args.target_env:
            log("ERROR: --mode in-place requires --target-env.")
            sys.exit(1)
        return mode_in_place(args)
    if args.mode == "dump-only":
        return mode_dump_only(args)
    if args.mode == "import-only":
        return mode_import_only(args)

    log(f"ERROR: Unknown mode '{args.mode}'.")
    sys.exit(1)


if __name__ == "__main__":
    raise SystemExit(main())
