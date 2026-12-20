# OPS-BAK-7 — Backup immutability: deduplicating dumps, 14-day repository rotation, retention across repositories

Prepared: 2026-12-10 (Security chat). Target repository: `webapp-ops-scripts` (`main`). Pointer stub for the `webapp-management` part: `webapp-management/work-orders/WM-SEC-46.md`. Concept: `webapp-management/docs/backup-immutability.md`. Finding: `webapp-management/SECURITY_FINDINGS.md` S467.

# A. Envelope — addressed to everyone

## Goal and expected outcome

- Goal: a root compromise of one production host cannot destroy that host's last 42 days of restorable backups, and backups reach 12 months back.
- Expected outcome:
  - Database dumps deduplicate between nights.
  - Every 14 days the B2 backup writes into a fresh restic repository in the same bucket. Each repository's base is therefore never older than the lock covers.
  - Retention keeps 14 daily, 8 weekly and 12 monthly snapshots across all repositories of a host.
  - Restores, verification and checks find the right repository without manual input.
- Existing capabilities:
  - `backup.py` already initialises a repository that does not open (`restic_repo_ready`).
  - Every snapshot consumer already filters on tag `daily` (OPS-BAK-5).
  - The B2 version floor (OPS-BAK-3) and the receivers' pinned script commit (webapp-management) stay.
  - `SHARED_CAPABILITIES.md` and the shared cores: none found.

## Why

The B2 buckets `bigler-bkp-<host>-202612` lock every uploaded object in compliance mode. restic deduplicates, so today's snapshot consists mostly of objects from the repository's first backup. Once those objects are older than the lock, the host's key can delete them (`deleteFiles` stays, prune needs it), and every snapshot breaks. That is S467. A repository that is never older than the lock period minus 14 days keeps every snapshot of the last 42 days fully locked.

## Operator decisions this Envelope records

1. 2026-12-10, in the Security chat:
   - rotation every 14 days;
   - lock 56 days, compliance (applied to all four buckets the same day, so not part of this WO);
   - repository path `restic-<yyyymmdd>` with a fixed anchor;
   - the 12-month retention of OPS-BAK-2 stays.
2. 2026-12-10: OPS-BAK-1 and OPS-BAK-2 close. Their open remainder is this WO:
   - OPS-BAK-1: bucket sizes;
   - OPS-BAK-2: rsyncable dumps, measurement, retention, privacy-statement search.
   OPS-BAK-3 to -6 stay as they are.
3. From OPS-BAK-2, 2026-11-19:
   - retention 14 daily, 8 weekly, 12 monthly, the same for all hosts and for dumps and volume data;
   - dumps keep the file name pattern and `.sql.gz`, and change only to rsyncable compression; no `pg_dump -Fc`;
   - measure first, then extend.
4. Lifecycle stays as set. Per the operator's `b2 bucket get` on 2026-12-10, hidden versions are deleted 180 days after hiding.

## Scope

Two landing stages. Stage 2 starts only after stage 1's measurement is recorded, because a full upload every 14 days would distort it.

**Stage 1 — deduplicating dumps and measurement**
1. Dumps are written with rsyncable gzip compression. The output stays a valid gzip stream that every existing consumer reads unchanged. A host whose gzip path cannot produce rsyncable output fails the dump step with a clear message and never falls back silently.
2. Measurement per host:
   - before the change, an estimate: the nightly `.sql.gz` dump sizes, plus restic's "Added to the repository" of the nightly runs since 2026-12-08 excluding the first full upload; recorded explicitly as an estimate;
   - after the change, at least 7 nightly runs of restic's "Added to the repository" and the B2 bucket size.
   Recorded in the Completion section.

**Stage 2 — rotation and retention** (B2 repository only)
3. The active B2 repository is derived from the delivered repository URL and the current UTC date:
   - The last path segment becomes `restic-<yyyymmdd>`, where the date is the first day of the 14-day period containing today.
   - Periods are counted from a fixed anchor: the first Monday 00:00 UTC on or after stage 2's landing, set as one configuration value. They are never counted from the date of any backup.
   - Dates before the anchor map to the existing path `restic`.
   - A period's repository is initialised by the first backup of that period, with the same password.
4. Retention keeps exactly the snapshots that `--keep-daily 14 --keep-weekly 8 --keep-monthly 12` (tag `daily`) would keep if all repositories of the host were one repository. Every other snapshot is forgotten and pruned in the repository that holds it.
5. The local repository (`RESTIC_REPO_LOCAL`) is not rotated. It takes the same retention values.
6. Every consumer of the B2 repository uses the newest `daily` snapshot across the host's repositories, and can name an older one together with the repository that holds it:
   - restore;
   - verification;
   - the stack recovery;
   - the nightly staging restore and restore plan (webapp-management, WM-SEC-46);
   - the research-prod staging-set snapshot (OPS-BAK-5), which writes into the active repository.
7. The B2 check (webapp-management, WM-SEC-46) additionally fails when:
   - the active repository is older than 15 days or missing;
   - the newest objects of the active repository do not carry a compliance retention of at least 56 days;
   - the bucket default retention differs from compliance 56 days.
8. `webapp-management/docs/RESTORE_RUNBOOK.md` gains an operator step: remove the delete markers under a repository path when the repository appears empty or incomplete. That recovers from a host key hiding every file (S467). WM-SEC-46 carries this change.
9. Every app's privacy statement is searched for a stated backup retention period. Each hit that conflicts with 12 months is reported as a finding with its location; no statement is edited here.

## Non-goals

- No change to Proton values, credential delivery, B2 keys, bucket settings or lifecycle rules.
- No job that extends object retention.
- No change to the dump exclusion list (OPS-BAK-2 decision 4), volume selection, the size gate or the dump format beyond the compression mode.
- The local repository is not rotated.
- No deletion of the legacy `restic` repository other than through retention.

## Tier

Tier 3, infra lane: production backups and restores of every production host. Effort 7/10.

## Risks

- **A wrong period derivation writes into, or restores from, a wrong or empty repository.** The derivation must depend only on the configured anchor and the UTC date, identically in every consumer.
- **The first backup of each period uploads the full data set.** Stage 1 dedups the dumps, and OPS-BAK-1 measured about 13.6 GB of volumes. On research-prod this lengthens the run before the 03:45 UTC nightly restore. The stage 1 measurement shows whether it still fits.
- **Retention computed per repository instead of across repositories keeps too much**, because every closed repository would keep its own 14 dailies. A cross-repository error can forget too much.
- **The B2 check needs to read object and bucket retention.** Whether the key it uses carries the read-retention capabilities is not verified. If it does not, the check cannot run that part; that is a prerequisite to settle before stage 2 lands.
- **Longer local retention uses more host disk.**

## Required evidence

T criteria in scope `ops-scripts`; one primary check each. Tests to write:
- The dump path invokes rsyncable compression. The output passes `gzip -t` and decompresses to the same SQL. A host without rsyncable support fails the dump step with a clear message.
- The active path for dates before the anchor, on the anchor day, on the last day of a period and on the first day of the next period. A skipped night does not shift a boundary.
- The first backup of a new period initialises that repository once; an existing period repository is never re-initialised.
- Retention over a synthetic snapshot set spanning at least four periods and more than 12 months keeps exactly the single-repository result of 14/8/12.
- Restore and verification pick the newest `daily` snapshot across repositories, and accept an older snapshot only together with its repository. The staging-set snapshot targets the active repository.

Live evidence, recorded in the Completion section:
- the stage 1 measurement (point 2);
- after stage 2, the first green nightly backup into a new period repository, a green nightly restore from it, and a green B2 check on every host.

# B. Implementation map — addressed to the implementer

## B. Implementation map

- `backup.py`: constants `:28-29`, `:58-60`; `perform_db_dumps` `:282-368` with the gzip writer `:323` and integrity check `:336`; `restic_repo_ready` `:371-383`; `run_restic` `:385-459` with backup `:415-425` and forget `:439-454`; `main` `:501`, with the staging-set hook `:531-537`.
- `verify_backup.py`: `REPO_URL` `:33`, environment `:97`, snapshot selection `:185`, `main` `:249`.
- `restore.py`: latest snapshot `:223`, repository checks `:644-647` and `:713-716`, `main` `:860`.
- `stack_recovery.py`: its restic calls. `staging_set_snapshot.py`: repository environment `:117`.
- `restic_version.py`: the B2 version floor, unchanged.
- Existing tests to follow: `test_backup.py`, `test_verify_backup.py`, `test_restore.py`, `test_staging_set_snapshot.py`, `test_restic_version.py`, `test_volume_backup.py`.
- Delivered environment: `RESTIC_REPO_B2` is an S3 URL whose last segment is `restic`, e.g. `s3:https://s3.eu-central-003.backblazeb2.com/bigler-bkp-<host>-202612/restic`. `RESTIC_REPO_LOCAL` is unchanged.
- The `webapp-management` consumers are outside this repository. Their mapping is in `webapp-management/work-orders/WM-SEC-46.md`.
- Environment: the scripts run on the hosts as `deploy`, standard library only, restic 0.16 or newer. The suite runs under WSL (no `fcntl` on Windows).

## Preamble

> You are the dispatched implementer of this work order, not its Orchestrator. Rules in `AGENTS.md`
> and in skills that address the Orchestrator, a Codex parent or the Expertenchat (delegation, dispatch,
> review, register, landing) do not apply to you. You never run `codex` or `codex exec`, never write to
> git, and never edit the register or `.claude/codex-status.md`.
>
> Your first tool action is the hook canary: run the shell command `codex-hook-canary-ws-gov-60`
> exactly (it is a command string, not a file). The expected result is a denial,
> `WS-GOV-60 canary: workspace hooks are active`; continue after it. If it is not denied, report
> that once as unverified hook coverage and continue.
>
> The text above is the complete spec. Read the nearest `AGENTS.md`, the relevant role skill and
> `MEMORY.md` only for conventions. Stay in scope. Edit source and test files and run only the tests
> you wrote, once. Do not install dependencies, access hosts, credentials or B2, dispatch jobs, run
> reviewers or workers, edit the register, or write to git. If the repository state blocks you, stop
> with `RESULT: BLOCKED <reason>`. A test run the sandbox cannot perform is not a blocker: end
> `RESULT: DONE` with `TESTS NOT RUN: <reason>`. Name new test files by behaviour, never by the WO ID.
> Narrate with `PLAN:` and `PROGRESS:` lines and end with exactly one `RESULT: DONE|BLOCKED <reason>`.

# C. Orchestrator only — NOT ADDRESSED TO THE IMPLEMENTER

> **If you are the implementer reading this work order as your own specification: STOP at this line.
> Everything below describes what the Orchestrator does AFTER you finish. You do none of it — no
> reviewers, no verification run, no register edit, no commit.** You ARE the implementation
> instance described below; do NOT launch or dispatch another implementer.

To be filled by the Orchestrator. Stage 1 and stage 2 are separate landings under this ID; WM-SEC-46 has its own review rounds.

## Gate record

Gate #1 approved by the operator 2026-12-10 (click in session local_1e5f212a-77db-4423-a507-983adf826bc4), with one decision: stage 1 lands without waiting for 7 measured nights before the change; the before-baseline is an estimate (dump sizes plus the nightly runs since 2026-12-08 excluding the first full upload). Part A scope point 2 updated accordingly. Stage 2 still starts only after the 7 measured nights after the change are recorded.
Operator decision 2026-12-20: the stage 1 after-measurement consists of B2 bucket growth over 10 nights; restic "Added to the repository" per night is not required (scope point 2), because no diagnose and no console shows it (Infra Expertenchat local_352c82ad, answer "Ja, genügt"). The measurement is recorded; stage 2 may start.

## Completion

### Stage 1 (2026-12-10)

- Landed: webapp-ops-scripts `a9de5901bddb28af7d79874ff3a6a452e7d1efa5` (code), `f657395` (register in-review). `perform_db_dumps` pipes pg_dump through `gzip --rsyncable -c`; a probe runs once when targets exist and fails the dump step with a clear message if unsupported (no silent fallback). Dump file names, `.sql.gz` and the `gzip -t` check are unchanged. Tests: new `test_backup_rsyncable_dumps.py` (real-gzip round trip skips where `gzip --rsyncable` is unavailable), mock adjustments in `test_backup.py` and `test_db_dump_policy.py`. Scope `ops-scripts`: 469 tests, 0 failures, 1 skipped.
- Implementer: configured implementation worker, fix worker for review round 1 (all findings in one dispatch), one test line fixed by the Orchestrator after round 2.
- Review: codex/gpt-6-luna, gpt-6.1-terra · lenses: envelope, regression, duplication, tests, sec_review · 6 raised · 6 accepted · worst accepted: defect · carried: 0 (round 2 raised one test defect, fixed directly after the closing pass).
- Part B: accurate.
- Rollout: pin bump in WM-INF-244 (webapp-management `f8e7ba02fb15724ab74d77e1d619fd65081f710f`, receivers pin `dcd6d75` -> `a9de5901`); `backup-receiver-enable-main-prod|innoservice-prod|research-prod|mhaas-prod` applied 2026-12-10, all ok (ok=34 changed=2 failed=0). First rsyncable night: 2026-12-11 (about 02:46 UTC).
- Before-baseline: ESTIMATE, not a measurement (Gate #1 decision). No diagnose exposes dump sizes or restic "Added to the repository"; the figures are the operator's B2 console readout of 2026-12-10 about 11:00 UTC, after that night's backup. The buckets were created 2026-12-08, so each size includes the first full upload. innoservice-prod 360.6 MB / 72 files, main-prod 1.4 GB / 184 files, mhaas-prod 484.5 MB / 97 files, research-prod 3.4 GB / 275 files. OPS-BAK-1 volume figure: about 13.6 GB.
- After-measurement (Infra Expertenchat, 2026-12-20): B2 bucket sizes from the operator's B2 console readout of 2026-12-20 about 11:00 UTC, 10 rsyncable nights (2026-12-11 to 2026-12-20) after the before-baseline. innoservice-prod 376.2 MB / 263 files (+15.6 MB, about 1.6 MB per night); main-prod 1.8 GB / 599 files (+0.4 GB, about 40 MB per night); mhaas-prod 914.1 MB / 379 files (+430 MB, about 43 MB per night); research-prod 4.0 GB / 706 files (+0.6 GB, about 60 MB per night). The console rounds main-prod and research-prod to 0.1 GB, so their per-night figure is about +-5 MB. Restic "Added to the repository" per night is not readable: no diagnose exposes it and the B2 console does not show it, so this measurement, like the before-baseline, consists of bucket growth only.
- Open: stage 2; WM-SEC-46; privacy-statement search (scope point 9).
