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
- Chunk 2 (after WM-INF-240 is landed): the restore receiver, the restore client and `agent_apply.py restore` carry the new reasons. The override is an operator-only form of the same command, started from the operator's own terminal like `--in-window`: an agent never passes it, and the command check for agents refuses it (proven by a test or an existing rule before the landing). The pins of `restore.py` and `stack_recovery.py` move together; runbook text. Applied host by host.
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

Clarified by the Infra Expertenchat 2026-12-22 after chunk 1: the chunk 2 line contradicted outcome 5. Outcome 5 and the operator's decision hold (override only from the own terminal); no scope change. Chunk 1 (7b4cfa1) checked against the Envelope and accepted.

## Completion

Chunk 1 is landed; chunk 2 (restore receiver, restore client, `agent_apply.py restore`, both receiver pins, runbook) and evidence L1 are open.

Part B: accurate

Gate: whole `ops-scripts` scope with `--full shared-core` (the WSL runner reports no per-test results, so only a whole-scope run counts, and `stack_recovery.py` is shared by several consumers): 654 tests, 0 failures, 0 errors, 3 skipped. The tree also held another session's uncommitted HRAM files during the run.

Consumer check before the push: no unpinned consumer picks up `main`. Server roles pin a commit or a file hash; the only checkouts of `main` without a ref are the template repository's own workflows (backup and janitor jobs are skipped there, restore is a manual dispatch only; no forks, no repository variables).

Review: the round 1 findings were fixed in one fix dispatch; round 2 closed the review. Fixed after the closing pass, with self-check and a new gate run: a one-off container that is gone before `docker stop` reaches it no longer fails the rollback; tests for that, for the dump size, for the names counted as kept copies, for unverified data keeping the older copy and for the default lock wait. The answer of the `tests` lens in round 2 was not parsed into the ledger (15 items, handled by hand: the data-relevant gaps are covered now, the rest is carried). Not fixed, below blocker: 6 rows in `work-orders/carried.md`.

For chunk 2:

- `restore.py` has no terminal or caller check on `--without-kept-copy`: chunk 2 has to keep the override out of the agent path and offer it only from the operator's own terminal. Outcome 5 ("the agent path has no override") and the chunk 2 scope line ("carry the new reasons and the override", `agent_apply.py restore` included) need one reading before chunk 2 starts.
- Results to carry: a decline exits 1 with `Restore declined (insufficient_capacity)`; success prints `Kept copy of the previous database: <name>`; a failure prints `The previous database is in place` or `Recovery is outstanding: the application stays blocked.`
- `restore.py` and `stack_recovery.py` move together: the new code calls `keep_blocked`, `stop_recovery_containers` and `interrupts_held`. Every commit pin and file hash on either module moves in the same step.
- Runbook: a killed restore (SIGKILL, reboot) stays blocked until the next production restore puts the old database back first; a missing kept copy needs manual recovery; with the override on a full disk an older kept copy is removed only after success, so the import can still run out of space.

Chunk 2 (2026-12-23): landed as webapp-operations 81e7e90 (WOPS-INF-41) and webapp-management 69fae9e9 (WM-OPS-16). The pins of `restore.py` and `stack_recovery.py` are on 7b4cfa1, the restore client pin `_OPS_RESTORE_CLIENT_REF` on 81e7e90. The review records of chunk 2 are in those two work orders.

Override stays operator-only (outcome 5): `.claude/hooks/gate-agent-apply.py` asks for a plain production restore and denies every form of `--without-kept-copy` (7 forms checked against `decide()`; existing test `.claude/hooks/tests/test_gate_agent_apply_restore.py`). No hook change.

L1 (2026-12-23, local PostgreSQL containers, `restore.py` and its modules at 7b4cfa1, `--target-env production --auto-restart`, no production data):

- Success: exit 0. Before: live marker `old-data`. After: live `restored-data`, kept copy `l1db__prev_1005970b1e2c` with `old-data`, backend running, output names the kept copy.
- Forced failure (a dump table without a primary key fails the schema check): exit 1, cutover `rolled_back`, failed phase `checks`, output "The previous database is in place; observed application state: running." Live unchanged, the kept copy of the first run still there.

Staging: no named apply delivers the new private modules of the staging receiver (`/usr/local/lib/dbrecv`). The next full staging play from the controller does, and needs its sources from webapp-ops-scripts 7b4cfa1 (the role asserts the new hashes). The nightly staging restore does not depend on it.

Applies (2026-12-23, operator-confirmed per call, all `ok`): `ops-restore-client-install`, `ops-agent-runs-install` (each with no release in flight), then `backup-receiver-enable-` innoservice-prod, mhaas-prod, main-prod, research-prod. After each host a read-only `restore-plan <host> <app> zip-file latest` returned the snapshot of the same day (innoservice, gustav, spesix, hpc-bridge). No production data was restored.

Follow-up: the gate's ask text for a production restore still says that live data is dropped and that there is no rollback (wording only).


<!-- acceptance:begin -->
Acceptance (tests, ; derived cause: none)

| ID | Type | Status | Run time | Evidence | Reason |
|---|---|---|---|---|---|
| OPS-REC-9-T1 | T | pass | 2026-12-22 21:06 | .claude/scratch/acceptance-OPS-REC-9 @fff8d39+4a8bf121; scope ops-scripts, 654 tests; wall time includes runner startup; execution timing unavailable |  |
<!-- acceptance:end -->

<!-- closeout:begin -->
Close-out (generated by closeout_render.py from records; edit only outside these markers)

- Tier: 3
- Tests: MISSING: tests gate file (looked at .claude/scratch/test-gate/webapp-ops-scripts/OPS-REC-9/*.json)
- Acceptance: 1 pass, 0 fail, 0 unclear (source: webapp-ops-scripts/work-orders/OPS-REC-9.md, acceptance block)
- Review: agy/gemini-helium-medium, agy/gemini-helium-high, claude/haiku · lenses: requirements, engineering, tests, sec_review · 64 raised · 32 accepted · worst accepted: defect (source: .claude/scratch/review-quality/ledger.jsonl, .claude/scratch/review-OPS-REC-9-r1/collected.json, .claude/scratch/review-OPS-REC-9-r2/collected.json)
- Findings not accepted: c55db5cb unknown out_of_scope; 6b17db58 unknown by_design; aa4d38b5 unknown by_design; 24ee7ce0 unknown incorrect; 7a3a8a5e unknown by_design; e08c3a45 unknown by_design; 5927593b unknown other; 5b77662f defect other; ae04bdcc defect by_design; 18758fa6 defect by_design; 3b73e4f3 defect by_design; a4c3fc39 defect other; 7613a36e nit other; e8bdb23f nit by_design; 629dc46e unknown by_design; 3872b5cd unknown other; a25d8bfc unknown incorrect; fd71b72d unknown other; 355c4365 unknown other; 0e082723 unknown by_design; b0d3b498 unknown by_design; 351efd46 unknown incorrect; 80fb4b50 unknown other; f3929fee unknown by_design; abf0aa48 unknown out_of_scope; d32b5e92 defect by_design; 966bb524 nit incorrect; 0e6bfcd4 nit by_design; 3fb3f644 nit other; 4061ee3b unknown by_design; 61007c92 unknown other; 3519e0ce unknown other [Judgement: add per-finding reason text]
- Carried: opened 2f841b62, 19202657, 984527d6, b9095386, cd95c3b4, 449d6884; resolved none (source: webapp-ops-scripts/work-orders/carried.md)
- Runtime/model: agy/gemini-helium-medium, agy/gemini-helium-high, claude/haiku
- Part B: accurate | errors: ...
- Lessons learned: JUDGEMENT: add lessons learned
<!-- closeout:end -->

Tests line above: no gate record is written for the WSL runner; the evidence is the whole-scope run named under "Gate" (log `.claude/scratch/tests-webapp-ops-scripts-20261222-210304/ops-scripts.log`) and the acceptance block.

Rejected findings: intended design (a new restore on a blocked application is its repair path; the override removes older copies after success; the backup selects by container labels), chunk 2 scope (caller check for the override), no reachable effect (one database per instance, operator-owned dump file, terminate on an exited client) or module convention (literal `docker`, one file because the receiver requires installed modules).

Lessons learned: a container-control call with `check=True` inside a rollback turns a harmless race into a blocked application; the `tests` lens on the small Claude model answers in a format the review ledger does not parse.