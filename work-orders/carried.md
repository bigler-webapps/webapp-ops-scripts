# Carried findings

Accepted review findings that a WO deliberately did not fix (`orchestrate-codex` → "Record the disposition"). One line per finding; no register row and no WO of its own. The operator decides when collected items are built; a finding that causes observed harm becomes a regular defect WO. Remove a line when it is built or dropped, naming the WO or reason in the commit.

| Date | Source WO | File | Finding | Severity |
|---|---|---|---|---|
| 2026-12-20 | OPS-BAK-7 | restic_rotation.py `read_candidates`, backup.py `run_restic` | The active repository is probed for readiness and then read again as a candidate, so a nightly run reads its snapshot list twice (one extra `restic snapshots` call per night and host). | nit |
| 2026-12-20 | OPS-BAK-7 | backup.py, staging_set_snapshot.py | The retention loops (plan across repositories, then `forget` by id per repository) exist twice with small differences, once for the nightly set and once for the staging set. | nit |
| 2026-12-20 | OPS-BAK-7 | backup.py | The module keeps growing (rotation branch added); it is over the preferred size and a candidate for a split. | nit |
| 2026-12-20 | OPS-BAK-7 | restic_rotation.py `_scrub_urls` | The URL scrub regex is greedy and also removes trailing text that follows a URL in a restic error line; a diagnostic detail may lose words, no secret is exposed. | nit |
| 2026-12-20 | OPS-BAK-7 | restic_rotation.py `read_candidates` | The read budget is checked between repositories, so one slow read can overshoot `TOTAL_READ_BUDGET_SECONDS` by up to `READ_TIMEOUT_SECONDS` (2 minutes). | nit |
| 2026-12-20 | OPS-BAK-7 | restic_rotation.py `read_candidates` | Candidates are read oldest first; when the budget is exhausted the newest (most relevant) repositories are the ones left unread, which then refuses the run (fail closed) rather than degrading. | nit |
| 2026-12-20 | OPS-BAK-7 | verify_backup.py | The verification marker records only the short snapshot id, not the repository name, so a later reader cannot tell which period repository the verified snapshot lived in. | nit |
