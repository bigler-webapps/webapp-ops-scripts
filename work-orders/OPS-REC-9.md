# OPS-REC-9 — production restore keeps the old database until the new one is proven

WO-Format: 2

# A. Envelope — authored by the Expertenchat

## Goal & expected outcome
- Ziel: a production restore can no longer leave an app without its database.
- Today `restore.py --mode import-only` drops the live database first and then imports the dump. If the import, the migration or the schema check fails, the old data is gone and only the last backup remains. The functions that keep the old database exist and are tested, but nothing calls them.
- Expected outcome, for `--target-env production` only:
  1. The live database is renamed to a kept copy, the dump is imported into a fresh database, then migrations and the schema check run as today.
  2. Any failure or interruption after the rename puts the old database back under its name, and the app runs on the old data again. If that cannot be proven, the app stays blocked and the result says that recovery is outstanding.
  3. After a successful restore the old copy stays until the next restore of the same app; that next restore removes it only after its own success or when it needs the place for its own copy. At most one kept copy per app exists after a restore. The output names the kept copy.
  4. Before anything changes, the free space is checked for the live database plus the new one. If it does not suffice, the restore is declined with its own fixed reason and the app is untouched.
  5. The operator can restore without a kept copy with an explicit override, only from the own terminal; the agent path has no override. The output names the override.
- Staging keeps today's behaviour (drop and import): its data is a nightly copy.
- Existing capabilities: rename, import, rollback, discard and capacity functions with tests, and the recovery record with its cutover journal (WM-INF-129).

## Scope + non-goals
- Chunk 1 (now): `webapp-ops-scripts`, outcomes 1 to 4 and the command-line form of outcome 5.
- Chunk 2 (after WM-INF-240 is landed): the restore receiver, the restore client and `agent_apply.py restore` carry the new reasons and the override; both receiver pins move; runbook text. Applied host by host.
- Non-goals: a command that switches back to the kept copy after a successful restore; the media files of an app (database only, as today); the nightly staging restore; the in-place mode.
- Carried: none

## Tier · precondition / gate
- Tier: 3 (production restore path). Effort: 6/10.
- Precondition: none for chunk 1. Chunk 2 waits for the landing of WM-INF-240, which changes the same restore verbs.

## Risks
- Main risk: a rollback that itself destroys data. A rollback drops only a database this operation created, and only while the kept copy exists.
- The kept copy needs as much disk as the live database until the next restore; the next daily backup must not include it and must not fail because of it.
- The size of the new database is an estimate; a wrong estimate may decline a restore that would fit. The override covers that case.
- Rollback stance: chunk 1 changes nothing on a server until chunk 2 moves the pin; going back is the old pin.

## Required evidence
- T1 (outcomes 1 to 5): tests in the existing suites prove the order rename, import, migrate, check; the old database back after a failure in each of the three later steps and after an interruption; the copy kept after success and removed by the next successful restore; the decline before any change; the override; unchanged staging behaviour; the backup selection ignores a kept copy.
- L1 (chunk 2): one restore of a small app on staging hardware or a local PostgreSQL container with the production mode, once successful and once with a forced failure, shows the data before and after. No production data is restored for this evidence.

---

# B. Implementation map — written by the Expertenchat — ADDRESSED TO THE IMPLEMENTER

## B. Implementation map

- `restore.py`: `mode_import_only`, `import_database`, `run_migrations`, `assert_schema_healthy`; existing but uncalled `swap_in_database`, `rollback_database`, `discard_previous_database`, `require_capacity`, `database_size_bytes`, `previous_database_name`, `InsufficientCapacity`; `failure_label` and the argument parser in `main`.
- `stack_recovery.py`: `RecoveryTransaction` (`update_cutover`, `leftover_cutover`, `pending_rollback`, `complete`, `CUTOVER_UNRESOLVED`), `recovery_result`. A completed cutover with a kept copy is read by the next transaction as `leftover_cutover`.
- `backup.py`: how the databases of a host are selected (container labels, `backup_db_policy.json`).
- Tests: `test_restore.py`, `test_restore_wm_inf_129.py`, `test_stack_recovery.py`, `test_stack_recovery_wm_inf_129.py`, `test_staging_deploy_recovery.py`, `test_backup.py`.
- Callers, for chunk 2: webapp-management `ansible/roles/ops_backup_receiver/files/restore_receiver.py` (dump-only, then import-only with `--auto-restart`), `restore_protocol.py`, `ansible/agent_apply_restore.py`; the restore client in webapp-operations; pins in `ansible/roles/ops_backup_receiver/defaults/main.yml`; `docs/RESTORE_RUNBOOK.md`.
- Constraint: `ansible/tests/test_receiver_restore_contract.py` in webapp-management requires that every module `restore.py` imports for import-only is installed on the receiver.
- Environment: PostgreSQL runs in the app's db container; its data lies on the Docker disk of the host.

---

# C. Orchestrator only — NOT ADDRESSED TO THE IMPLEMENTER

> **If you are the implementer reading this work order as your own specification: STOP at this line.
> Everything below describes what the Orchestrator does AFTER you finish. You do none of it — no
> reviewers, no verification run, no register edit, no commit.** You ARE the implementation
> instance described below; do NOT launch or dispatch another implementer.

## Execution directive

Use the configured `implementation` entry and `orchestrate-codex/references/phase-dispatch.md`. Dispatch only through `run-worker.py --wo OPS-REC-9 --repo webapp-ops-scripts`. Chunk 1 and chunk 2 are separate landings under this ID.

## Review routing

Tier 3: general lenses (requirements, engineering, tests) and `sec_review`, concurrently, before each landing.

## Verification

`tests.py --wo OPS-REC-9 --select` once after the last fix; acceptance T1 via `acceptance.py`. Pushes and applies need SLOT/GO from the Infra Expertenchat, never 01:00-03:40 UTC. The applies of chunk 2 are confirmed by the operator one by one.

## Register + commit

Register row via `wo.py`; `in-review` after chunk 1 with chunk 2 named, `done` after L1.

## Gate record

Gate #1 approved by the operator 2026-12-22 (Infra Expertenchat local_352c82ad, answer "Beide freigeben (Recommended)"). Decisions of the same round: the old copy is kept after a successful restore ("Behalten (Recommended)"); a lack of space declines the restore, with an explicit override in the operator's own terminal ("Restore ablehnen (Recommended)"). Applies on servers not before 2026-12-23.

## Completion
