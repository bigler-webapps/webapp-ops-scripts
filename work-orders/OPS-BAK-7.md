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
Operator decision 2026-12-22 (Infra Expertenchat local_352c82ad, answer "Heute alle vier"): roll out stage 2 with WM-SEC-46 this evening on ops and on all four production hosts, before the 01:00 UTC window. The Infra Expertenchat adds: ops consumers first, then one host at a time, each followed by an on-demand backup; stop at the first failure.

## Completion

<!-- closeout:begin -->
Close-out (generated by closeout_render.py from records; edit only outside these markers)

- Tier: 3
- Tests: MISSING: tests gate file (looked at .claude/scratch/test-gate/webapp-ops-scripts/OPS-BAK-7/*.json)
- Acceptance: MISSING: acceptance block (looked at webapp-ops-scripts/work-orders/OPS-BAK-7.md)
- Review: claude/haiku, claude/sonnet, agy/gemini-4-hydrogen-high · lenses: requirements, engineering, tests, sec_review · 43 raised · 20 accepted · worst accepted: defect (source: .claude/scratch/review-quality/ledger.jsonl, .claude/scratch/review-OPS-BAK-7-r1/collected.json, .claude/scratch/review-OPS-BAK-7-r2/collected.json, .claude/scratch/review-OPS-BAK-7-r3/collected.json, .claude/scratch/review-OPS-BAK-7-r4/collected.json, .claude/scratch/review-OPS-BAK-7-r4-patch-delta/collected.json)
- Findings not accepted: 75db432b none-for-rejected by_design; eb1aa903 none-for-rejected out_of_scope; 5664ce0b none-for-rejected by_design; c96f4be0 none-for-rejected incorrect; a213328d none-for-rejected incorrect; 75a29257 none-for-rejected incorrect; 1ef3bb6b none-for-rejected incorrect; 86986211 none-for-rejected incorrect; 57f931ee none-for-rejected by_design; 78b2a333 none-for-rejected by_design; 0d6e4f4b none-for-rejected by_design; d6ac8cc7 none-for-rejected incorrect; 52c2128b none-for-rejected by_design; 339f5ff5 none-for-rejected out_of_scope; 3599de20 none-for-rejected by_design; 56582777 none-for-rejected by_design; 2cd99331 none-for-rejected incorrect; dd673783 none-for-rejected out_of_scope; 04e52f3c none-for-rejected by_design; 6412891d none-for-rejected by_design; fc26b30d none-for-rejected by_design; 528f79b4 none-for-rejected other; 8469709a none-for-rejected incorrect [Judgement: add per-finding reason text]
- Carried: opened 0c3b7aaf, b0220236, d712d8de, 1da021d1, 927553d9, a03d8b4d, 656f609a; resolved none (source: webapp-ops-scripts/work-orders/carried.md)
- Runtime/model: claude/haiku, claude/sonnet, agy/gemini-4-hydrogen-high
- Part B: errors: `stack_recovery.py` is named in the map but has no restic call and needed no change (found by the Orchestrator); the WM-SEC-46 consumer list is unverified here (belongs to that WO)
- Lessons learned: (1) a reviewer without Part A and the Gate record raises "stage absent / no gate" noise; put a one-paragraph scope note into every lens brief. (2) the `wsl` runner of scope `ops-scripts` delivers no per-test results, so `--select --wo` writes no test-gate file; the affected set was therefore evidenced by named selection runs plus one unfiltered scope run (see stage 2 section), and the gap is a scope-declaration item (host-side JUnit result_file). (3) re-running a disposition script appends duplicate ledger rows; run it once.
<!-- closeout:end -->

### Stage 2 (2026-12-20), webapp-ops-scripts part

- Landed: one code commit on `main` (SHA in the register row, `in-review`). New `restic_rotation.py` (stdlib, self-contained so webapp-management can mirror it): ANCHOR Monday 2026-12-21, 14-day periods, `restic-<yyyymmdd>` names, dates before the anchor map to legacy `restic`; first backup of a period inits it only on a definite MISSING (restic exit 10), never on an unreadable repository; at most 40 periods are probed (about 20 months), read budget 15 min, per-read timeout 2 min. Retention 14 daily / 8 weekly / 12 monthly is computed across all repositories of the host (emulates `restic forget` grouping and buckets, validated by a hand-computed oracle table and an optional real-restic oracle test) and fails closed when any candidate is unreadable; forget runs by snapshot id in the repository that holds it. Staging-set snapshots go to the active repository, keep-last 3 across the family. `backup.py` writes to the active repository and takes one UTC instant per run; `restore.py` and `verify_backup.py` select the newest `daily` over readable repositories, refuse when a newer repository is unreadable, and accept `--snapshot-repository` for an older snapshot. The local KEEP rises 7/4/6 -> 14/8/12 (more host disk). README row added.
- Tests (all via `tests.py --scope ops-scripts`, unpiped): affected set by named selection runs, final run 412 tests, 0 failures, 2 skipped (real-restic oracle and rsyncable gzip need tools absent in WSL). Unfiltered scope run after the last edit: 609 tests, 0 failures, 3 skipped (log `.claude/scratch/tests-webapp-ops-scripts-20261220-133208/ops-scripts.log`). The `wsl` runner delivers no per-test results, so no test-gate file exists (close-out shows MISSING); the selection and scope runs above are the evidence. No acceptance block exists in this WO (it predates the acceptance loop); the stage 2 evidence is the live rollout below.
- Implementer: claude/sonnet via run-worker (initial implementation L3, two fix dispatches L2); codex is disabled on this laptop. Orchestrator edits: README row and one stale test expectation (active-repository read first).
- Review: rounds 3 (first pass) and 4 (closing) over the full diff, plus a patch-delta review of the closing fixes; claude/haiku (requirements, tests), claude/sonnet (engineering, sec_review), agy/gemini-4-hydrogen-high (delta). Accepted and fixed: staging retention across the family, MAX_PERIODS 31 -> 40 with a 20-month simulation, restored B2 coverage in tests, repository-name validation and `--` before ids, URL scrub of restic detail, read budget, active-first verify, short-id handling. Open nits are in `work-orders/carried.md` (7 rows). Findings of the round-3 requirements lens and the round-4 tests lens were only partly ingested by the parser; the Orchestrator read both lens outputs and handled or fixed each finding, so the ledger count (43 raised) may understate the raw count. Accepted residual: if a host key hides the active repository's config (S467 attack), the next night sees MISSING and inits a fresh repository; the runbook delete-marker step (WM-SEC-46) covers recovery.
- Privacy-statement search (scope point 9): searched md/po/html/jsx/json/txt/yaml and legal- or privacy-named files across the app repos. No app statement names a backup retention period. Only hit: `Cinevia/docs/legal/drafts/privacy.de.md:72` carries the placeholder `Sicherungskopien: [[Aufbewahrungsdauer der Backups]]`; the real figure to fill is up to 12 months plus B2 hidden versions kept 180 days after hiding. No conflicting text, nothing edited.
- Prerequisite (B2 check key can read object and bucket retention): not determinable from repo or docs; asked the Infra Expertenchat to have the operator run `b2 key list` for the four `bkp-<host>-202612-rw` keys and `ops-restore-b2-read`. No answer yet; the WM-SEC-46 check part stays on hold. Plan: read `allowed.capabilities` from `b2_authorize_account` (needs `readFileRetentions`, `readBucketRetentions`) and fail with a fixed code `retention_read_denied` otherwise.
- Not done here (WM-SEC-46, own review rounds, needs SLOT/GO): `restic_rotation.py` into the receiver copy list (`ops_backup_receiver/tasks/main.yml:26`) and the exact-set wiring test (`test_ops_backup_wiring.py:130`) together with the receiver pin move (otherwise ImportError on the hosts); restore consumers and `restic_init.py` to accept `restic-<yyyymmdd>`; B2 check failure codes; runbook delete-marker step. The pin move must land with or after those consumers, never before.
- Open (live evidence, after the rollout): first green nightly backup into a new period repository (first period start 2026-12-21; the first backup of a period uploads the whole data set, about 13.6 GB volumes plus dumps, so the research-prod run lengthens before the 03:45 UTC restore), green nightly restore from it, green B2 check on every host. 56-day lock ends about 2027-02-02; at least one completed rotation is needed well before.

### Rollout of stage 2 (2026-12-22)

All through `agent_apply.py`, all `ok`; slot from the Infra Expertenchat.

- Ops consumers: `ops-restore-install`, `ops-restore-activate`, `ops-restic-check-install`, then
  `ops-restore-client-install` and `ops-agent-runs-install`. `ops-restore-install` also delivered the other changes of
  webapp-management `main` for ops.
- Found before the first host: the restore client installed on ops rejected the plan line of the new receiver (it
  carries the repository), so `restore-plan` and the production restore would have failed on every upgraded host.
  Fixed as WOPS-INF-40 (webapp-operations `17975aef`), pin moved in webapp-management `a5ef5c72`.
- Hosts, one at a time: `backup-receiver-enable-<host>` (ok=34 changed=4 each), `run backup-<host>`, then
  `restore-plan <host> <app> zip-file latest`, which named a snapshot in `restic-20261221` on all four (UTC):

  | host | app queried | snapshot | time |
  |---|---|---|---|
  | innoservice-prod | innoservice | `6c3d8fa9` | 17:54:13 |
  | mhaas-prod | gustav | `d430f539` | 17:58:58 |
  | main-prod | cockpit | `1f67267b` | 18:03:55 |
  | research-prod | hram | `7c987a91` | 18:16:13 |

  The first full upload took about 2 minutes on innoservice-prod and about 10 minutes on research-prod.
- `run restic-check-<host>` ok on all four; `diagnose restic-check-status` at 18:22 UTC: every host and the aggregate
  `ok`. `diagnose restore-status`: timer active, next run 2026-12-23 03:45 UTC.
- Way back, corrected: research-prod ran the scripts of `1b5e6e27` before this rollout (`backup.py` checksum), not
  `a9de5901`; the receiver pins before stage 2 were `1b5e6e27` (backup) and `43904cc6` (restore). Returning is a
  reviewed code change (literal pin asserts and the copy lists with `restic_rotation.py`), not only a pin value. No way
  back was needed.
- Live evidence of the first night, read by the Infra Expertenchat 2026-12-23 09:20 UTC, all through `agent_apply.py`:
  - Nightly backup (`diagnose backup-state`): `ok`; all four hosts `success`, `verified`, `local_ok` and `retention_ok`.
    `restore-plan <host> <app> zip-file latest` names the same snapshots, all in `restic-20261221`: innoservice-prod
    `6217e64e` 02:27:24, mhaas-prod `cc063881` 02:39:07, main-prod `85ef6e32` 02:26:07, research-prod `eb01e9b9` 02:35:38.
  - Nightly staging restore (`diagnose restore-verdict`): `ok` for 2026-12-23, all 16 apps `restored`, no rollback.
  - Regular 07:00 B2 check (`diagnose restic-check-status`): every host and the aggregate `ok`.
- Not run live: a manual `restore` from a named older snapshot, and the first rotation to the next 14-day repository.

### Stage 1 (2026-12-10)

- Landed: webapp-ops-scripts `a9de5901bddb28af7d79874ff3a6a452e7d1efa5` (code), `f657395` (register in-review). `perform_db_dumps` pipes pg_dump through `gzip --rsyncable -c`; a probe runs once when targets exist and fails the dump step with a clear message if unsupported (no silent fallback). Dump file names, `.sql.gz` and the `gzip -t` check are unchanged. Tests: new `test_backup_rsyncable_dumps.py` (real-gzip round trip skips where `gzip --rsyncable` is unavailable), mock adjustments in `test_backup.py` and `test_db_dump_policy.py`. Scope `ops-scripts`: 469 tests, 0 failures, 1 skipped.
- Implementer: configured implementation worker, fix worker for review round 1 (all findings in one dispatch), one test line fixed by the Orchestrator after round 2.
- Review: codex/gpt-6-luna, gpt-6.1-terra · lenses: envelope, regression, duplication, tests, sec_review · 6 raised · 6 accepted · worst accepted: defect · carried: 0 (round 2 raised one test defect, fixed directly after the closing pass).
- Part B: accurate.
- Rollout: pin bump in WM-INF-244 (webapp-management `f8e7ba02fb15724ab74d77e1d619fd65081f710f`, receivers pin `dcd6d75` -> `a9de5901`); `backup-receiver-enable-main-prod|innoservice-prod|research-prod|mhaas-prod` applied 2026-12-10, all ok (ok=34 changed=2 failed=0). First rsyncable night: 2026-12-11 (about 02:46 UTC).
- Before-baseline: ESTIMATE, not a measurement (Gate #1 decision). No diagnose exposes dump sizes or restic "Added to the repository"; the figures are the operator's B2 console readout of 2026-12-10 about 11:00 UTC, after that night's backup. The buckets were created 2026-12-08, so each size includes the first full upload. innoservice-prod 360.6 MB / 72 files, main-prod 1.4 GB / 184 files, mhaas-prod 484.5 MB / 97 files, research-prod 3.4 GB / 275 files. OPS-BAK-1 volume figure: about 13.6 GB.
- After-measurement (Infra Expertenchat, 2026-12-20): B2 bucket sizes from the operator's B2 console readout of 2026-12-20 about 11:00 UTC, 10 rsyncable nights (2026-12-11 to 2026-12-20) after the before-baseline. innoservice-prod 376.2 MB / 263 files (+15.6 MB, about 1.6 MB per night); main-prod 1.8 GB / 599 files (+0.4 GB, about 40 MB per night); mhaas-prod 914.1 MB / 379 files (+430 MB, about 43 MB per night); research-prod 4.0 GB / 706 files (+0.6 GB, about 60 MB per night). The console rounds main-prod and research-prod to 0.1 GB, so their per-night figure is about +-5 MB. Restic "Added to the repository" per night is not readable: no diagnose exposes it and the B2 console does not show it, so this measurement, like the before-baseline, consists of bucket growth only.
- Open: stage 2; WM-SEC-46; privacy-statement search (scope point 9).
