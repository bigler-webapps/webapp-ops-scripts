# OPS-REC-8 — Crash-persistent hram writer admission

Pointer to the approved Tier 3 Envelope in `webapp-operations/work-orders/WOPS-INF-15.md` and its operator scope approval of 2026-11-30. The parent Gate #1 and scope govern this work.

## B. Implementation map

- Target: webapp-ops-scripts, main. `stack_recovery.py`, `hram_admission.py`, `hram_admission_v1.py`, `hram_daemon_peer.py`, and `test_hram_*.py`. The caller is the inactive `webapp-management/ansible/roles/hram_operations/` receiver.
- The hram-specific reservation binds the full container ID and deadline, survives supervisor failure, and blocks writers until the deadline plus margin or verified container disappearance/change or stopped state. Ambiguity retains the reservation; result observation alone never clears it. Preserve existing recovery, gate and writer behavior.

## Preamble

> You are the dispatched implementer. Run `codex-hook-canary-ws-gov-60` as the first tool action.
> Continue on the expected denial. Otherwise report unverified coverage once and continue under the existing gates.
> Read WOPS-INF-15, its Gate record, the nearest governance and the relevant role skill.
> Edit only the files named in Part B for the repository you were assigned, and run only the new tests you wrote. Preserve parallel work.
> Do not access hosts or credentials, dispatch jobs or agents, run reviews, edit the register or write to git.
> Report progress and end with `RESULT: DONE` or `RESULT: BLOCKED` with the test evidence.

## C. Orchestrator only

> Implementer: stop here. The Orchestrator owns review, evidence, applies and landing.

## Gate record

Gate #1 for WOPS-INF-15 approved 2026-11-29 in `webapp-operations@881b064`. The operator approved the scoped shared-recovery extension 2026-11-30 in this session, as recorded in WOPS-INF-15.
