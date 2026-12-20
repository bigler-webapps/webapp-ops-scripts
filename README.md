# webapp-ops-scripts

Host-side operational scripts of the bigler-webapps infrastructure: backup, backup verification, restore, disk
cleanup and stack recovery. They run on the servers that host the applications; this repository holds only the scripts,
their declarations and their tests.

The repository is public. Its trunk is `main`. The overall architecture, including how the scripts are scheduled
and invoked, is described in
[ARCHITECTURE.md of webapp-management](https://github.com/bigler-webapps/webapp-management/blob/main/ARCHITECTURE.md).

## Contents

| File | Purpose |
|---|---|
| `backup.py` | Creates compressed database dumps from labelled containers and runs a restic backup to a local and an off-site repository |
| `verify_backup.py` | Checks that the snapshot the run just created contains fresh, gzip-valid dumps |
| `restore.py` | Restores a named application's data from a restic snapshot |
| `generate_paths.py`, `volume_selection.py` | Build the restic include list from Docker volumes and declared infrastructure paths |
| `backup_volumes.json`, `backup_db_policy.json` | Declarations of which volumes and which databases are backed up |
| `restic_version.py` | Enforces the minimum restic version for the off-site repository |
| `restic_rotation.py` | Off-site repository rotation: the active repository `restic-<yyyymmdd>` per 14-day period from a fixed anchor, snapshot lookup across all repositories, retention (14 daily, 8 weekly, 12 monthly) computed across them |
| `stack_recovery.py` | Host-wide exclusion and durable recovery state for application stacks |
| `staging_set_snapshot.py` | Builds a tagged snapshot of a selected data set for staging (not for disaster recovery) |
| `janitor.sh` | Docker clean-up and a disk usage report; it never prunes volumes |
| `runner_janitor.sh` | Daily Docker clean-up for the CI runner host |
| `recover_missing_media.py` | One-off helper that finds referenced media files missing from storage (see `recover_missing_media.md`) |

## Versioning and pinning

The repository has no tags, releases or version file. A consumer pins one of:

- a full commit SHA of this repository, or
- the SHA-256 of the file's LF blob (`git show <rev>:<file>`), which it verifies before installing the script.

Never hash a checked-out working copy on Windows: line-ending conversion changes the digest. A change merged here
reaches a host only when its consumer bumps the pin, so a merge alone changes no running system.

## Development

Tests sit beside the scripts (`test_*.py`) and run with pytest. Work is tracked in [WORK_ORDERS.md](WORK_ORDERS.md)
with the `OPS-*` prefix; the register is `work-orders/`.
