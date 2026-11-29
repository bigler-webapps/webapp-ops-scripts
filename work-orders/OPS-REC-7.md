# OPS-REC-7 — Recovery API for a staging deploy that completes a stuck recovery (part of WM-INF-178)

## A. Envelope

### Goal and outcome

Pointer stub of webapp-management WM-INF-178 (Tier 3, infra lane; Gate #1 recorded there). A staging app whose refresh or restore failed in the health phase keeps a blocked startup gate and every deploy is refused. This repository supplies the recovery side of the fix: a fixed API in `stack_recovery.py` that a root launcher uses around a prebuilt-target deploy of a new release.

Outcome:
- a deploy admission object for one staging project that admits only when the gate is `blocked`, the recovery record is unresolved, the project name ends in `_staging`, the record's `database` phase is `completed`, its `artifacts` phase is not `failed`, no cutover is unresolved, and no host reservation or automatic-restart marker is active; in every other case it refuses with `RecoveryError` and the caller refuses the deploy as today; when the gate is open and no recovery is unresolved it is inert;
- it holds the host lock for the whole deploy window (same flock contract as `RecoveryTransaction`);
- `before_activate()` writes the gate `open` (the new containers wait behind the gate wrapper and must start to be judged);
- `verified(evidence)` takes the observed services of the new release (every non-one-shot service running, health not `unhealthy` or `starting`), records `migration` and `checks` as completed with provenance (`completed_by_deploy` carrying source SHA, run ID, attempt, image digest), writes the record `completed` and the gate `open`, and completes satisfied repairs;
- `failed()` writes the gate `blocked` again, stops the project's non-db containers with `--restart=no`, and leaves the record unresolved exactly as a failed recovery;
- a record closed by `staging-recovery-close` (`closure_provenance`) keeps that provenance visible: the already-completed path of `RecoveryTransaction` and the new API carry it forward in the record they return.

### Scope and exclusions

In scope: `stack_recovery.py` and its tests. Excluded: production behaviour (a blocked gate refuses every writer there), the refresh and restore paths, `admit_writer` semantics for ordinary writers (still no bypass), WM-INF-177's manual apply.

### Required tests to write

- admitted staging case: before_activate opens the gate, verified completes the record with provenance and satisfies repairs;
- failed new release: failed() re-blocks the gate, the record stays unresolved;
- refusals: database phase not completed, artifacts failed, unresolved cutover, production-named project, host reservation, foreign project or source mismatch;
- gate open and no unresolved record: inert;
- closure provenance stays visible after a later transaction.

**Tier 3.**

## B. Implementation map

- Checked against webapp-ops-scripts db625e8, 2026-11-29.
- `stack_recovery.py`: `admit_writer` (577-609), `RecoveryTransaction` (775-1430: `__enter__` 897-1019 writes the gate blocked and stops the old containers, `complete()` 1279-1430 opens the gate and starts recorded container IDs), `read_startup_gate` (171), `_write_startup_gate` (193), `_load_services` (868), `record_repair`/`pending_repairs` (727-772), `CUTOVER_UNRESOLVED` (52).
- The new API must not use the recorded container IDs: the deploy's `up --force-recreate` replaces every container, so the new service list is read by compose-project label after the deploy.
- Tests: `test_stack_recovery.py`, `test_stack_recovery_wm_inf_129.py` (fake runner and temporary state root patterns). New tests go into a new behaviour-named file; the module is already large, so new code goes into a new module imported by `stack_recovery.py` only if the import stays cycle-free, else append with the smallest footprint.
- The installed copy is `/usr/local/lib/webapp-recovery/stack_recovery.py` (deployed by webapp-management Ansible; not your concern).

## Preamble

> You are the dispatched implementer. Run `codex-hook-canary-ws-gov-60` as the first tool action.
> Continue on the expected denial. Otherwise report unverified coverage once and continue under the existing gates.
> Read this Envelope, the nearest governance and the relevant role skill.
> Edit only the files named in Part B for the repository you were assigned, and run only the new tests you wrote. Preserve parallel work.
> Do not access hosts or credentials, dispatch jobs or agents, run reviews, edit the register or write to git.
> Report progress and end with `RESULT: DONE` or `RESULT: BLOCKED` with the test evidence.

## C. Orchestrator only

> Implementer: stop here. The Orchestrator owns review, evidence, applies and landing.

- Parent WO: webapp-management WM-INF-178 (Orchestrator session local_12472db2-79d5-4bd4-9875-e807fcc3d68d). Interface contract with the workflow-templates stub (WFT-INF-2): the SDK calls `admit()`, `before_activate()`, `verified(evidence)`, `failed()` on a duck-typed object supplied by the launcher.
- Gate #1: approved for WM-INF-178 by the operator 2026-11-29 (AskUserQuestion, option "Beides"); this stub implements its Envelope.

## Gate record

Gate #1 approved by the operator 2026-11-29 for WM-INF-178 (session local_1e5f212a-77db-4423-a507-983adf826bc4); this stub is part of that Envelope.
