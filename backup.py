#!/usr/bin/env python3
"""
backup.py

- Generates the include list (paths.txt) via generate_paths.py
- Creates gzip-compressed Postgres dumps from containers labelled backup.enable=true
- Runs restic backup to local repo and B2 repo
- Keeps logs short: summary on success, full output only on errors (or DEBUG=1)
"""

import os
import sys
import re
import json
import shutil
import datetime
import tempfile
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import restic_rotation as rotation  # noqa: E402
import volume_selection as vs  # noqa: E402
from restic_version import ResticTooOld, require_b2_version  # noqa: E402

# --- Environment / Config ---
RESTIC_REPO_LOCAL = os.environ.get("RESTIC_REPO_LOCAL")
RESTIC_REPO_B2 = os.environ.get("RESTIC_REPO_B2")
RESTIC_PASSWORD = os.environ.get("RESTIC_PASSWORD")

# Scripts live in the same directory as this file (webapp-ops-scripts/)
SCRIPTS_DIR = Path(__file__).parent

# infra_paths.txt is bundled alongside the scripts by the backup workflow
INFRA_PATHS_FILE = Path(os.environ.get("INFRA_PATHS_FILE", str(SCRIPTS_DIR / "infra_paths.txt")))

DUMP_DIR = Path("/srv/backups/db-dumps")
PATHS_FILE = Path("/tmp/restic_backup_paths.txt")
GENERATE_PATHS_SCRIPT = SCRIPTS_DIR / "generate_paths.py"
DB_DUMP_POLICY_FILE = SCRIPTS_DIR / "backup_db_policy.json"
VOLUMES_REPORT_FILE = Path("/srv/backups/.volumes_report.json")  # deploy-owned dir, not /tmp
VOLUME_REPORT: Optional[List[dict]] = None

# Hand-off for verify_backup.py (runs as a separate SSH session right after this
# script): the B2 snapshot this run just created, so verification checks THIS
# snapshot instead of re-discovering "newest in the repo" (INF-17).
LAST_B2_SNAPSHOT_ID_FILE = Path("/srv/backups/.last_b2_snapshot_id")
LAST_RUN_DUMPS_FILE = Path("/srv/backups/.last_run_dumps")

RESTIC_BIN = os.environ.get("RESTIC_BIN_OVERRIDE") or shutil.which("restic") or "/usr/bin/restic"
# Enabled as the last landed change of WM-INF-147: every B2 client enforces the
# 0.16 floor on its trunk and the receivers run the floor build.
B2_STALE_UNLOCK_ENABLED = True
DEBUG = os.environ.get("DEBUG") == "1"

# Retention policy (the local repository; B2 applies the same values across its repositories)
KEEP_DAILY = str(rotation.KEEP_DAILY)
KEEP_WEEKLY = str(rotation.KEEP_WEEKLY)
KEEP_MONTHLY = str(rotation.KEEP_MONTHLY)

_SNAP_RE = re.compile(r"snapshot\s+([0-9a-f]{8,})\s+saved", re.IGNORECASE)

DOCKER_CMD: List[str] = []


def log(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}")


def fail(msg: str) -> None:
    log(f"CRITICAL ERROR: {msg}")
    sys.exit(1)


def run_cmd(
    cmd: List[str],
    env: Optional[Dict[str, str]] = None,
    cwd: Optional[str] = None,
    show_on_success: bool = False,
) -> Tuple[bool, str, str]:
    proc_env = os.environ.copy()
    if env:
        proc_env.update(env)

    if DEBUG:
        log(f"DEBUG CMD: {' '.join(cmd)}")

    res = subprocess.run(cmd, capture_output=True, text=True, env=proc_env, cwd=cwd)

    if res.returncode != 0:
        log(f"ERROR executing: {' '.join(cmd)} (exit={res.returncode})")
        if res.stderr.strip():
            print("--- STDERR ---")
            print(res.stderr)
        if res.stdout.strip():
            print("--- STDOUT ---")
            print(res.stdout)
        return False, res.stdout, res.stderr

    if DEBUG or show_on_success:
        if res.stdout.strip():
            print(res.stdout)
        if res.stderr.strip():
            print(res.stderr)

    return True, res.stdout, res.stderr


def determine_docker_command() -> List[str]:
    ok, _, _ = run_cmd(["docker", "info"])
    if ok:
        return ["docker"]

    ok, _, _ = run_cmd(["sudo", "-n", "docker", "info"])
    if ok:
        return ["sudo", "-n", "docker"]

    fail("Docker not accessible via 'docker' or 'sudo -n docker'. Check permissions.")
    return []


def ensure_restic_available() -> None:
    if shutil.which("restic"):
        return
    if Path(RESTIC_BIN).exists():
        return

    fail(
        "Restic is not installed or not available in PATH. "
        "Install 'restic' on the server or set RESTIC_BIN_OVERRIDE to a valid binary."
    )


def check_volume_size_gate(report: List[dict]) -> None:
    """Stop before any dump or upload when the selected volumes exceed the host's size limit."""
    limit = vs.load_config()["max_total_bytes_per_host"]
    total = vs.total_bytes(report)
    if total > limit:
        fail(
            f"Selected volume data {vs.format_bytes(total)} exceeds the size gate "
            f"{vs.format_bytes(limit)} for this host; stop and report before backing up. "
            f"Volumes: {', '.join(v['name'] for v in report)}"
        )


def report_volume_gaps(stderr: str) -> None:
    """Name the selected volumes restic could not read or find (capability lost, volume removed)."""
    named = vs.volumes_named_in(stderr, VOLUME_REPORT)
    for name in named:
        log(f"VOLUME GAP: {name} could not be backed up (unreadable or missing)")
    if VOLUME_REPORT and not named:
        log("WARN: restic failed; no selected volume path is named in its error output")


def generate_paths_file() -> None:
    if not GENERATE_PATHS_SCRIPT.exists():
        fail(f"Missing paths generator: {GENERATE_PATHS_SCRIPT}")

    VOLUMES_REPORT_FILE.unlink(missing_ok=True)
    ok, out, err = run_cmd(
        [
            "python3", str(GENERATE_PATHS_SCRIPT),
            "--infra-paths-file", str(INFRA_PATHS_FILE),
            "--volumes-report", str(VOLUMES_REPORT_FILE),
        ]
    )
    if not ok:
        fail("generate_paths.py failed")

    global VOLUME_REPORT
    VOLUME_REPORT = vs.load_report(VOLUMES_REPORT_FILE)
    if VOLUME_REPORT is None:
        fail("generate_paths.py wrote no volume report")
    check_volume_size_gate(VOLUME_REPORT)
    log(f"Volumes selected: {len(VOLUME_REPORT)} paths, {vs.format_bytes(vs.total_bytes(VOLUME_REPORT))}")

    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    with open(PATHS_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))

    log(f"Paths file generated: {len(lines)} entries -> {PATHS_FILE}")

    if err.strip():
        if DEBUG:
            log("DEBUG: generate_paths.py stderr:")
            print(err)
        else:
            warn_lines = [ln for ln in err.splitlines() if ln.strip()]
            log(f"WARN: generate_paths.py reported {len(warn_lines)} warnings (set DEBUG=1 to see all).")


def discover_docker_targets() -> List[Dict[str, str]]:
    log("Scanning Docker for dump targets...")

    cmd = DOCKER_CMD + ["ps", "-q", "-f", "label=backup.enable=true"]
    res = subprocess.run(cmd, capture_output=True, text=True)

    if res.returncode != 0:
        fail(f"Docker scan failed: {res.stderr.strip()}")

    container_ids = res.stdout.strip().split()
    if not container_ids:
        fail("No containers found with label 'backup.enable=true'. Check deployments and labels.")

    cmd_inspect = DOCKER_CMD + ["inspect"] + container_ids
    res_inspect = subprocess.run(cmd_inspect, capture_output=True, text=True)
    if res_inspect.returncode != 0:
        fail(f"Docker inspect failed: {res_inspect.stderr.strip()}")

    data = json.loads(res_inspect.stdout)
    targets: List[Dict[str, str]] = []

    for container in data:
        labels = container.get("Config", {}).get("Labels", {}) or {}
        c_name = (container.get("Name") or "").strip("/")
        db_user = labels.get("backup.pg.user")
        db_name = labels.get("backup.pg.db")

        if DEBUG:
            log(f"DEBUG labels {c_name}: backup.pg.user={db_user!r}, backup.pg.db={db_name!r}")

        if db_user and db_name:
            targets.append({"id": container["Id"][:12], "name": c_name, "user": db_user, "db": db_name})
        else:
            log(f"WARN: {c_name} missing DB labels (backup.pg.user/backup.pg.db) or empty.")

    if not targets:
        fail("Found backup.enable=true containers, but none had valid DB labels.")

    return targets


def utc_timestamp_str(now: Optional[datetime.datetime] = None) -> str:
    """
    Real UTC instant for the dump filename's `...Z` suffix (INF-17 defect 1: the
    old code used naive local `datetime.now()` and appended a literal `Z`, so on
    any non-UTC host the name lied about its own timezone).
    """
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


_TABLE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*", re.ASCII)


def load_db_dump_policy() -> dict:
    """Read and validate the complete dump policy before starting any dumps."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key: {key!r}")
            result[key] = value
        return result

    try:
        with DB_DUMP_POLICY_FILE.open(encoding="utf-8") as policy_file:
            policy = json.load(policy_file, object_pairs_hook=unique_object)
        if not isinstance(policy, dict) or set(policy) != {"exclude_table_data"}:
            raise ValueError("expected only an exclude_table_data object")
        exclusions = policy["exclude_table_data"]
        if not isinstance(exclusions, dict):
            raise ValueError("exclude_table_data must be an object")
        for container, databases in exclusions.items():
            if not container or not isinstance(databases, dict) or not databases:
                raise ValueError("each container must have a non-empty database object")
            for database, tables in databases.items():
                if not database or not isinstance(tables, list) or not tables:
                    raise ValueError("each database must have a non-empty table list")
                if any(not isinstance(table, str) or not _TABLE_NAME_RE.fullmatch(table) for table in tables):
                    raise ValueError("table names must be exact schema-qualified identifiers")
                if len(set(tables)) != len(tables):
                    raise ValueError("duplicate table name")
        return exclusions
    except (OSError, UnicodeError, ValueError) as exc:
        fail(f"Cannot load database dump policy '{DB_DUMP_POLICY_FILE}': {exc}")


def perform_db_dumps() -> List[str]:
    exclusions = load_db_dump_policy()
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=2)).timestamp()
    for f in DUMP_DIR.glob("*.sql.gz"):
        if f.stat().st_mtime < cutoff:
            f.unlink()

    try:
        DUMP_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(DUMP_DIR, 0o700)
    except PermissionError as exc:
        fail(f"Cannot prepare dump directory '{DUMP_DIR}'. ({exc})")
    except FileNotFoundError as exc:
        fail(f"Cannot prepare dump directory '{DUMP_DIR}'. Ensure /srv/backups exists. ({exc})")

    targets = discover_docker_targets()

    if targets:
        try:
            probe = subprocess.run(
                ["gzip", "--rsyncable", "-c"], input=b"", stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, check=False,
            )
            if probe.returncode != 0:
                fail("gzip --rsyncable support is required for database dumps.")
        except OSError as exc:
            fail(f"Cannot probe gzip --rsyncable support: {exc}")

    log(f"Dump targets: {len(targets)}")
    success_count = 0
    dump_filenames: List[str] = []

    for t in targets:
        safe_name = t["name"].replace("@", "_").replace("/", "_")
        tmpfile = DUMP_DIR / f"{safe_name}_{t['db']}_{t['id']}.sql.gz.tmp"
        outfile: Optional[Path] = None

        tables = exclusions.get(t["name"], {}).get(t["db"], [])
        log(f"Dump exclusions: {t['name']} / {t['db']}: {', '.join(tables) if tables else 'none'}")
        docker_dump_cmd = (
            DOCKER_CMD + ["exec", "-i", t["id"], "pg_dump", "-U", t["user"]]
            + [f"--exclude-table-data={table}" for table in tables] + [t["db"]]
        )

        try:
            with tempfile.TemporaryFile() as errf:
                p = subprocess.Popen(docker_dump_cmd, stdout=subprocess.PIPE, stderr=errf)

                try:
                    if p.stdout is None:
                        raise RuntimeError("pg_dump stdout pipe not available")

                    with open(tmpfile, "wb") as output, tempfile.TemporaryFile() as gzip_err:
                        gzip_cmd = ["gzip", "--rsyncable", "-c"]
                        compressed = subprocess.run(
                            gzip_cmd, stdin=p.stdout, stdout=output, stderr=gzip_err, check=False,
                        )
                        if compressed.returncode != 0:
                            gzip_err.seek(0)
                            err = gzip_err.read().decode("utf-8", errors="replace")
                            raise subprocess.CalledProcessError(compressed.returncode, gzip_cmd, stderr=err)
                finally:
                    if p.stdout:
                        p.stdout.close()
                    rc = p.wait()

                if rc != 0:
                    errf.seek(0)
                    err = errf.read().decode("utf-8", errors="replace")
                    raise subprocess.CalledProcessError(rc, docker_dump_cmd, stderr=err)

            ok, _, stderr = run_cmd(["gzip", "-t", str(tmpfile)])
            if not ok:
                raise RuntimeError(f"gzip integrity check failed: {stderr.strip()}")

            completion_timestamp = utc_timestamp_str()
            outfile = DUMP_DIR / f"{safe_name}_{t['db']}_{completion_timestamp}.sql.gz"
            os.replace(tmpfile, outfile)
            os.chmod(outfile, 0o600)

            size_kib = outfile.stat().st_size // 1024
            log(f"Dump OK: {t['name']} / {t['db']} ({size_kib} KiB)")
            success_count += 1
            dump_filenames.append(outfile.name)

        except Exception as e:
            log(f"Dump FAILED: {t['name']} / {t['db']}")
            if isinstance(e, subprocess.CalledProcessError) and getattr(e, "stderr", None):
                print(e.stderr)
            else:
                print(str(e))

            if tmpfile.exists():
                tmpfile.unlink()
            if outfile is not None and outfile.exists():
                outfile.unlink()

            fail("Database dump failed, aborting backup.")

    if success_count != len(targets):
        fail(f"Not all databases dumped successfully ({success_count}/{len(targets)}).")

    log(f"Dumps OK: {success_count}/{len(targets)}")
    return dump_filenames


def restic_repo_ready(env: Dict[str, str], repo_name: str) -> None:
    if not RESTIC_PASSWORD:
        fail("RESTIC_PASSWORD missing")

    ok, _, _ = run_cmd([RESTIC_BIN, "snapshots", "--latest", "1"], env=env)
    if ok:
        return

    log(f"{repo_name}: repo not accessible, trying init...")
    ok_init, _, _ = run_cmd([RESTIC_BIN, "init"], env=env)
    if not ok_init:
        fail(f"{repo_name}: restic init failed")


def b2_repo_ready(env: Dict[str, str]) -> None:
    """Make the active B2 repository ready: `init` only when it definitely does not exist.

    An unreadable repository (credentials, network, lock, timeout) is never initialised, and
    an existing one never is again, so each period repository is initialised exactly once, by
    the first backup of its period.
    """
    read = rotation.read_repository(RESTIC_BIN, env["RESTIC_REPOSITORY"], os.environ)
    if read.status == rotation.UNREADABLE:
        fail(f"B2: repository {read.name} cannot be read ({read.detail or 'no detail'}); not initialising it")
    if read.status == rotation.MISSING:
        log(f"B2: repository {read.name} does not exist, initialising it for this period")
        ok_init, _, _ = run_cmd([RESTIC_BIN, "init"], env=env)
        if not ok_init:
            fail(f"B2: restic init failed for {read.name}")
        return
    if B2_STALE_UNLOCK_ENABLED:
        run_cmd([RESTIC_BIN, "unlock"], env=env)


def b2_retention(delivered_url: str, now: datetime.datetime) -> bool:
    """Forget and prune what 14/8/12 over ALL repositories of this host does not keep.

    Fails closed: when any candidate repository cannot be read nothing is forgotten, and the
    step reports failure like a failed `forget`. Each repository is touched only for the
    snapshot ids it holds that are not kept.
    """
    reads = rotation.read_candidates(RESTIC_BIN, delivered_url, os.environ, now)
    try:
        plan = rotation.forget_plan(reads)
    except rotation.RotationError as exc:
        log(f"B2: retention skipped, nothing forgotten ({exc})")
        return False
    ok_all = True
    for name, snapshot_ids in plan.items():
        env = {"RESTIC_REPOSITORY": rotation.repository_url(delivered_url, name)}
        ok_f, _, _ = run_cmd([RESTIC_BIN, "--quiet", "forget", "--prune", "--"] + snapshot_ids, env=env)
        if ok_f:
            log(f"B2: {name}: forgot {len(snapshot_ids)} snapshot(s)")
        else:
            log(f"B2: {name}: forget failed")
            ok_all = False
    return ok_all


def run_restic(
    repo_url: Optional[str], repo_name: str, *, unlock_stale: bool = False,
    now: Optional[datetime.datetime] = None,
) -> Tuple[bool, Optional[str]]:
    if not repo_url:
        log(f"{repo_name}: SKIP (no repo url)")
        return True, None

    if not RESTIC_PASSWORD:
        fail(f"{repo_name}: RESTIC_PASSWORD missing")

    rotated = repo_name == "B2"
    if rotated:
        try:
            require_b2_version(RESTIC_BIN)
        except ResticTooOld as exc:
            fail(str(exc))
        now = now or datetime.datetime.now(datetime.timezone.utc)
        try:
            active_url = rotation.active_repository_url(repo_url, now)
        except rotation.RotationError as exc:
            fail(f"B2: {exc}")
        env = {"RESTIC_REPOSITORY": active_url}
        log(f"B2: repository {rotation.name_of(active_url)}")
        b2_repo_ready(env)
    else:
        env = {"RESTIC_REPOSITORY": repo_url}
        restic_repo_ready(env, repo_name)

    # Clear stale locks left by an interrupted prior run (the 2026-07-12
    # contact-prod incident: a crashed restic left a lock that blocked
    # `forget --prune` on every subsequent daily run for days — backups kept
    # succeeding but retention was stuck). Since restic 0.16 live locks refresh
    # every five minutes, plain unlock removes only stale locks; the B2 version
    # floor protects that assumption once every client enforces it.
    # Best-effort: a real repo problem surfaces on the backup/forget step below.
    if unlock_stale:
        run_cmd([RESTIC_BIN, "unlock"], env=env)

    backup_cmd = [
        RESTIC_BIN,
        "backup",
        "--host",
        os.uname().nodename,
        "--tag",
        "daily",
        "--files-from",
        str(PATHS_FILE),
        str(DUMP_DIR),
    ]

    ok_b, out_b, err_b = run_cmd(backup_cmd, env=env)
    if not ok_b:
        report_volume_gaps(err_b + (out_b or ""))
        return False, None

    snap_id = None
    m = _SNAP_RE.search(out_b or "")
    if m:
        snap_id = m.group(1)

    log(f"{repo_name}: backup OK (snapshot={snap_id or 'unknown'})")

    if rotated:
        ok_p = b2_retention(repo_url, now)
    else:
        forget_cmd = [
            RESTIC_BIN,
            "--quiet",
            "forget",
            "--prune",
            "--tag",
            "daily",
            "--keep-daily",
            KEEP_DAILY,
            "--keep-weekly",
            KEEP_WEEKLY,
            "--keep-monthly",
            KEEP_MONTHLY,
        ]
        ok_p, _, _ = run_cmd(forget_cmd, env=env)
    if not ok_p:
        return False, snap_id

    log(f"{repo_name}: retention OK")
    return True, snap_id


def record_b2_snapshot(snap_id: Optional[str]) -> None:
    """
    Persists the B2 snapshot id (for verify_backup.py's cross-session hand-off,
    INF-17) and prints an unconditional, greppable marker line -- INF-24: this
    must run and be visible in the Actions log EVEN IF a later step (retention)
    fails the whole run, because `run_restic`'s own backup step already
    succeeded and created a real snapshot by the time this is called. Calling
    this before the ok_local/ok_b2 failure gate (not after) is the actual fix:
    the previous ordering meant a retention failure's fail() -> sys.exit(1)
    skipped this block entirely, so the marker stayed at whatever a PRIOR
    successful run had left -- exactly the stale-marker trap the caller
    (workflow-templates' backup action) must not fall into.
    """
    if snap_id:
        try:
            LAST_B2_SNAPSHOT_ID_FILE.write_text(snap_id + "\n", encoding="utf-8")
        except OSError as exc:
            # Non-fatal for the marker FILE: verify_backup.py falls back to
            # host-constrained discovery if it's missing or stale. The stdout
            # marker line below is the primary signal the calling workflow
            # actually uses (INF-24) and does not depend on this write.
            log(f"WARN: could not write {LAST_B2_SNAPSHOT_ID_FILE} ({exc})")
        log(f"B2_SNAPSHOT_CREATED={snap_id}")
    else:
        log(f"WARN: no B2 snapshot id captured from restic output; "
            f"{LAST_B2_SNAPSHOT_ID_FILE} left unchanged.")


def record_run_dumps(dump_filenames: List[str]) -> None:
    """Persist the dump filenames completed by this run for verify_backup.py."""
    contents = "\n".join(dump_filenames) + ("\n" if dump_filenames else "")
    try:
        LAST_RUN_DUMPS_FILE.write_text(contents, encoding="utf-8")
    except OSError as exc:
        log(f"WARN: could not write {LAST_RUN_DUMPS_FILE} ({exc})")
    else:
        log(f"RUN_DUMPS_RECORDED={len(dump_filenames)}")


def main() -> None:
    global DOCKER_CMD

    log("== Backup Start ==")

    DOCKER_CMD = determine_docker_command()
    ensure_restic_available()

    generate_paths_file()
    dump_filenames = perform_db_dumps()

    # One instant for the whole run: the B2 backup and the staging-set snapshot must agree on the period.
    run_started = datetime.datetime.now(datetime.timezone.utc)
    ok_local, snap_local = run_restic(RESTIC_REPO_LOCAL, "Local", unlock_stale=True)
    ok_b2, snap_b2 = run_restic(RESTIC_REPO_B2, "B2", now=run_started)

    record_b2_snapshot(snap_b2)
    if snap_b2:
        # R1 (review finding, WM-OPS-9): gate the dump manifest on the SAME condition as the
        # snapshot-id marker (a real B2 snapshot was created), not unconditionally at dump time.
        # Without this, a B2 failure could leave LAST_B2_SNAPSHOT_ID_FILE pointing at an OLDER
        # snapshot while LAST_RUN_DUMPS_FILE had already been overwritten with THIS run's
        # filenames -- desynced markers that verify_backup.py has no independent way to detect
        # (this run's snapshot is the one that failed to exist; a coincidental filename collision
        # with a truly stale manifest would be exactly the silent partial-verification failure
        # this WO exists to close). Tying both writes to `snap_b2` keeps them staying stale, or
        # both refreshing, together.
        record_run_dumps(dump_filenames)

    if not ok_local or not ok_b2:
        fail("Restic backup failed for one or more repositories.")

    if os.uname().nodename == "research-prod" and RESTIC_REPO_B2:
        try:
            import staging_set_snapshot as staging_set
        except ImportError:
            code = "snapshot_failure"
        else:
            code = staging_set.backup(DOCKER_CMD, RESTIC_BIN, RESTIC_REPO_B2, os.uname().nodename, run_started)
        log(f"STAGING_SET={code}")

    log(
        f"VOLUMES_BACKED_UP={len(VOLUME_REPORT or [])} "
        f"bytes={vs.total_bytes(VOLUME_REPORT or [])}"
    )
    log(
        f"SUMMARY: dumps ok, volumes={len(VOLUME_REPORT or [])} paths/"
        f"{vs.format_bytes(vs.total_bytes(VOLUME_REPORT or []))}, "
        f"local={snap_local or 'n/a'}, b2={snap_b2 or 'n/a'}"
    )
    log("== Backup Success ==")


if __name__ == "__main__":
    main()
