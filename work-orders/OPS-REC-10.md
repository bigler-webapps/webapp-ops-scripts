# OPS-REC-10 — Readers clear a cleared hram reservation

Pointer stub. The Envelope, Part B and Gate record live in webapp-management `work-orders/WM-INF-218.md`. This ID carries the webapp-ops-scripts half: the readers of the hram reservation and `reserve_hram_admission` apply the existing clearance rule and remove a cleared record while the caller holds the host lock; tests in `test_hram_admission.py` and `test_hram_reservation_crash.py`.

## Gate record
Gate #1 approved by the operator 2026-12-11 via webapp-management WM-INF-218 (click in session local_1e5f212a-77db-4423-a507-983adf826bc4).

## Completion
