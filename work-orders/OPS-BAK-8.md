# OPS-BAK-8 — README for the infrastructure architecture document (pointer)

Pointer to `webapp-management/work-orders/WM-INF-279.md` (private repository), which holds the single Envelope, Part B and Part C.

Deliverable in this repository: `README.md` rewritten to list the scripts that exist today with their purpose, how hosts receive and pin them, and to point to the architecture document; the statement that workflows push the scripts to the server is corrected. This repository is public: the README names no internal host, tailnet tag, port, IP address, account name or credential location. Tier 1, tests: none.

## Gate record

## Completion

Tier 1 · tests: none · self-check: `README.md` rewritten: script table checked against each script's own header, the false monthly-janitor and pushed-by-workflow statements removed, pinning by commit or LF-blob SHA-256 stated, link to `ARCHITECTURE.md`; its relative link resolves; no internal host, tag, port, IP or credential-location text. Part B: accurate. Foreign open paths: `hram_admission_v1.py` (modified), `hram_admission.py` (untracked), `__pycache__/`, `pytest-of-micha_bigler/` (untracked output).
