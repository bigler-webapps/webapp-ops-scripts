#!/usr/bin/env python3
"""
verify_backup.py

Verifies that this host's own restic snapshot in the B2 repo contains fresh Postgres
dumps and that every dump can be streamed from the repo and passes a gzip integrity test.

- Verifies the exact snapshot backup.py's own run just created (via
  LAST_B2_SNAPSHOT_ID_FILE); falls back to the newest snapshot tagged with this
  host (--host <nodename>), by parsed instant, for ad-hoc/manual runs.
- Reads the exact dump filenames written by backup.py for this run.
- Verifies every one present in the selected snapshot by piping `restic dump` -> `gzip -t`.

Exit code:
- 0 on success
- 1 on any failure
"""

import argparse
import os
import sys
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

# The receiver runs this script with `python -I`, which leaves the script
# directory off sys.path; the sibling restic_version module must still load.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import restic_rotation as rotation  # noqa: E402

# --- Config ---
REPO_URL = os.environ.get("RESTIC_REPO_B2")
REPO_PWD = os.environ.get("RESTIC_PASSWORD")

AWS_ID = os.environ.get("B2_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID")
AWS_KEY = os.environ.get("B2_APP_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY")

RESTIC_BIN = os.environ.get("RESTIC_BIN_OVERRIDE") or shutil.which("restic") or "/usr/bin/restic"

# Verify dumps within this window around snapshot time
MAX_SNAPSHOT_WINDOW_HOURS = float(os.environ.get("MAX_SNAPSHOT_WINDOW_HOURS", "0.2"))

# If set to 1, do not filter by timestamp and verify all *.sql.gz found in the snapshot
VERIFY_ALL_SQL_GZ = os.environ.get("VERIFY_ALL_SQL_GZ") == "1"

# Written by backup.py right after its own run; names the snapshot THIS host's
# backup step just created, so verification checks that snapshot instead of
# "newest in the shared B2 repo" (which may belong to a different host — INF-17).
LAST_B2_SNAPSHOT_ID_FILE = Path(
    os.environ.get("LAST_B2_SNAPSHOT_ID_FILE", "/srv/backups/.last_b2_snapshot_id")
)
LAST_RUN_DUMPS_FILE = Path(
    os.environ.get("LAST_RUN_DUMPS_FILE", "/srv/backups/.last_run_dumps")
)


def mask_repo(url: str) -> str:
    if not url:
        return "UNKNOWN"
    return (url[:15] + "..." + url[-10:]) if len(url) > 25 else url


def parse_timestamp_from_filename(path: str) -> Optional[datetime]:
    """
    Extracts timestamp from filenames like:
      ..._2026-02-08T103000Z.sql.gz
    or (legacy):
      ..._2025-11-20T22:06:07Z.sql.gz
    """
    try:
        base = os.path.basename(path)
        if base.endswith(".sql.gz"):
            base = base[:-7]

        parts = base.split("_")
        if not parts:
            return None

        timestamp_str = parts[-1]

        try:
            return datetime.strptime(timestamp_str, "%Y-%m-%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            pass

        try:
            return datetime.strptime(timestamp_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    except Exception:
        return None


def build_restic_env() -> dict:
    env = os.environ.copy()
    env["RESTIC_REPOSITORY"] = REPO_URL or ""
    env["RESTIC_PASSWORD"] = REPO_PWD or ""

    # Required for B2 S3-style repos
    if AWS_ID:
        env["AWS_ACCESS_KEY_ID"] = AWS_ID
    if AWS_KEY:
        env["AWS_SECRET_ACCESS_KEY"] = AWS_KEY

    return env


def read_snapshot_id_file(path: Path) -> Optional[str]:
    """Reads the snapshot id backup.py wrote for THIS host's run, if present."""
    try:
        value = path.read_text(encoding="utf-8").strip()
        return value or None
    except (FileNotFoundError, OSError):
        return None


def read_run_dumps_file(path: Path) -> List[str]:
    """Read the completed dump filenames written by backup.py for this run."""
    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RuntimeError(f"Run dump manifest is missing: {path}") from exc
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"Run dump manifest is unreadable: {path} ({exc})") from exc

    filenames = [line.strip() for line in contents.splitlines() if line.strip()]
    if not filenames:
        raise RuntimeError(f"Run dump manifest is empty: {path}")
    if len(filenames) != len(set(filenames)):
        raise RuntimeError(f"Run dump manifest contains duplicate filenames: {path}")
    return filenames


def _parse_snapshot_instant(snap_time_str: str) -> datetime:
    return datetime.fromisoformat(snap_time_str.replace("Z", "+00:00"))


def choose_snapshot(snapshots: List[Dict], explicit_id: Optional[str] = None) -> Dict:
    """
    Pure selection logic (no subprocess): given a list of restic `snapshots --json`
    dicts (each with "id" and "time"), pick the snapshot to verify.

    - explicit_id set: the caller (backup.py, via LAST_B2_SNAPSHOT_ID_FILE) already
      knows which snapshot is "ours" — use it even if a newer one is also present
      (a foreign/newer snapshot must never win over an explicitly named one).
    - explicit_id absent (manual/ad-hoc run): fall back to the newest by PARSED
      INSTANT, never by ISO-string collation — a "+02:00" host's string sorts
      above an earlier "+00:00" instant, which is the INF-17 defect.
    """
    if explicit_id:
        matches = [
            s for s in snapshots
            if s["id"] == explicit_id or s["id"].startswith(explicit_id)
        ]
        if len(matches) > 1:
            raise RuntimeError(
                f"Snapshot id '{explicit_id}' (from {LAST_B2_SNAPSHOT_ID_FILE}) matches "
                f"{len(matches)} snapshots ambiguously — refusing to guess."
            )
        if matches:
            tags = matches[0].get("tags") or []
            if "hram-staging-set" in tags and "daily" not in tags:
                raise RuntimeError(f"Snapshot '{explicit_id}' is a staging-set snapshot, not a daily backup; refusing to use it.")
            return matches[0]
        raise RuntimeError(
            f"Snapshot '{explicit_id}' (from {LAST_B2_SNAPSHOT_ID_FILE}) not found "
            f"among this host's snapshots."
        )

    if not snapshots:
        raise RuntimeError("No snapshots found in repository")

    return max(snapshots, key=lambda s: _parse_snapshot_instant(s["time"]))


def list_host_snapshots(env: dict, host: str, explicit_id: Optional[str] = None) -> List[Dict]:
    """
    Lists snapshots restricted to THIS host (backup.py tags every backup with
    `--host <nodename>`). Constraining discovery to the host is what makes the
    ad-hoc fallback path safe on a shared multi-target B2 repository.
    """
    cmd = [RESTIC_BIN, "snapshots", "--host", host]
    if not explicit_id:
        cmd += ["--tag", "daily"]
    cmd.append("--json")
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)

    if res.returncode != 0:
        raise RuntimeError(f"Failed to list snapshots for host '{host}': {res.stderr.strip()}")

    return json.loads(res.stdout)


def get_target_snapshot(env: dict, host: str, explicit_id: Optional[str],
                        repository_name: Optional[str] = None) -> tuple[str, str]:
    """Pick the snapshot to verify. For a rotated repository family (a remote URL ending in /restic) the
    newest daily snapshot of this host across all repositories (or the explicit id, searched in all of
    them, or in the named repository) wins, and `env` is re-pointed at the repository holding it. Any
    other repository is not rotated and keeps the single-repository selection."""
    if rotation.in_family(env.get("RESTIC_REPOSITORY", "")):
        selection = rotation.resolve_selection(
            RESTIC_BIN, env["RESTIC_REPOSITORY"], env, datetime.now(timezone.utc),
            explicit_id or "latest", repository_name, host=host, active_first=True)
        for name in selection.unreadable:
            print(f"[WARNING] repository {name} could not be read"
                  + ("; it holds nothing newer than the chosen snapshot." if not explicit_id else "."))
        env["RESTIC_REPOSITORY"] = selection.url
        return selection.snapshot["id"], selection.snapshot["time"]
    if repository_name:
        raise RuntimeError("--snapshot-repository applies only to a rotated repository (a remote URL ending in /restic)")
    snapshots = list_host_snapshots(env, host, explicit_id)
    chosen = choose_snapshot(snapshots, explicit_id)
    return chosen["id"], chosen["time"]


def list_sql_gz_files(env: dict, snapshot_id: str) -> List[str]:
    """
    Lists files in snapshot and returns those ending with .sql.gz.
    Assumes `restic ls` output contains lines ending with paths.
    """
    cmd = [RESTIC_BIN, "ls", snapshot_id]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)

    if res.returncode != 0:
        raise RuntimeError(f"Failed to list snapshot files: {res.stderr.strip()}")

    files = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.endswith(".sql.gz"):
            files.append(line)

    return files


def verify_gzip_stream_from_restic(env: dict, snapshot_id: str, path: str) -> None:
    """
    Streams a file from restic and verifies gzip integrity without writing to disk:
      restic dump <snap> <path> | gzip -t
    """
    dump_cmd = [RESTIC_BIN, "dump", snapshot_id, path]
    gzip_cmd = ["gzip", "-t"]

    p_dump = subprocess.Popen(dump_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False)
    try:
        # gzip reads from stdin when no filenames are provided
        p_gz = subprocess.run(gzip_cmd, stdin=p_dump.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=False)
    finally:
        if p_dump.stdout:
            p_dump.stdout.close()

    dump_stderr = p_dump.stderr.read() if p_dump.stderr else b""
    dump_rc = p_dump.wait()

    if dump_rc != 0:
        err = dump_stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"restic dump failed for {path}: {err}")

    if p_gz.returncode != 0:
        gz_err = (p_gz.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"gzip integrity check failed for {path}: {gz_err}")


def main(argv=()) -> int:
    parser = argparse.ArgumentParser(description="Verify this host's newest B2 backup snapshot.")
    parser.add_argument(
        "--snapshot-repository",
        help="Remote repository holding the snapshot: 'restic' or 'restic-<yyyymmdd>'. "
             "Without it the snapshot is searched across all repositories of the host.",
    )
    args = parser.parse_args(list(argv))
    print("=== Starting Strict Backup Verification (Freshness + GZIP) ===")

    if not REPO_URL or not REPO_PWD:
        print("[CRITICAL] RESTIC_REPO_B2 or RESTIC_PASSWORD missing.")
        return 1

    try:
        from restic_version import ResticTooOld, require_b2_version
    except ImportError:
        print("restic_version_floor: version check unavailable, refusing to open a B2 repository")
        return 1
    try:
        require_b2_version(RESTIC_BIN)
    except ResticTooOld as exc:
        print(str(exc))
        return 1

    print(f"-> Target Repository: {mask_repo(REPO_URL)}")

    env = build_restic_env()

    try:
        host = os.uname().nodename
        explicit_id = read_snapshot_id_file(LAST_B2_SNAPSHOT_ID_FILE)
        if explicit_id:
            print(f"-> Verifying THIS host's snapshot (from {LAST_B2_SNAPSHOT_ID_FILE}): {explicit_id}")
        else:
            print(f"-> No {LAST_B2_SNAPSHOT_ID_FILE} found; falling back to newest snapshot for host '{host}'.")

        print("-> Checking snapshots...")
        latest_id, snap_time_str = get_target_snapshot(env, host, explicit_id, args.snapshot_repository)
        print(f"-> Snapshot repository: {rotation.name_of(env['RESTIC_REPOSITORY'])}")
        print(f"-> Latest snapshot ID: {latest_id}")
        print(f"-> Snapshot Date:      {snap_time_str}")

        print("-> Searching for .sql.gz files in snapshot...")
        all_files = list_sql_gz_files(env, latest_id)

        if VERIFY_ALL_SQL_GZ:
            if not all_files:
                print("[ERROR] No .sql.gz files found in snapshot at all!")
                return 1
            candidates = all_files
            print(f"-> VERIFY_ALL_SQL_GZ=1: verifying ALL {len(candidates)} .sql.gz files (no time filter).")
        else:
            try:
                manifest_filenames = read_run_dumps_file(LAST_RUN_DUMPS_FILE)
            except RuntimeError as exc:
                print("----------------------------------------------------------------")
                print(f"[CRITICAL FAILURE] {exc}")
                print("Refusing to fall back to snapshot-time selection.")
                print("----------------------------------------------------------------")
                return 1

            files_by_name = {os.path.basename(path): path for path in all_files}
            missing = [name for name in manifest_filenames if name not in files_by_name]
            if missing:
                print("----------------------------------------------------------------")
                print("[CRITICAL FAILURE] Run dump manifest entries missing from snapshot:")
                for name in missing:
                    print(f"- {name}")
                print("The snapshot is incomplete; refusing to verify a partial run.")
                print("----------------------------------------------------------------")
                return 1

            candidates = [files_by_name[name] for name in manifest_filenames]
            print(f"-> Found {len(candidates)} matching dumps out of {len(all_files)} .sql.gz files.")

        if not candidates:
            print("----------------------------------------------------------------")
            print(f"[CRITICAL FAILURE] No matching .sql.gz dumps found for this snapshot window.")
            print(f"Snapshot is from: {snap_time_str}")
            print("The backup job claims success, but dump files for this run are not present or not parseable.")
            print("You can set VERIFY_ALL_SQL_GZ=1 to verify all .sql.gz in the snapshot.")
            print("----------------------------------------------------------------")
            return 1

        print(f"-> Verifying {len(candidates)} dump(s) by streaming from restic and running gzip -t...")
        failures = []
        for idx, path in enumerate(sorted(candidates), start=1):
            print(f"   [{idx}/{len(candidates)}] {path} ...", end="", flush=True)
            try:
                verify_gzip_stream_from_restic(env, latest_id, path)
                print(" OK")
            except Exception as e:
                print(" FAIL")
                failures.append((path, str(e)))

        if failures:
            print("----------------------------------------------------------------")
            print(f"[CRITICAL FAILURE] {len(failures)}/{len(candidates)} dump(s) failed verification:")
            for path, err in failures:
                print(f"- {path}: {err}")
            print("----------------------------------------------------------------")
            return 1

        print("[SUCCESS] Backup is FRESH and VALID (all selected dumps passed gzip integrity).")
        return 0

    except rotation.RotationError as e:
        print(f"[CRITICAL FAILURE] No snapshot to verify: {e}")
        return 1
    except Exception as e:
        print(f"[CRITICAL ERROR] Script crashed: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
