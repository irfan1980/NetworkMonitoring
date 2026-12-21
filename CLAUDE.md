# Project rules

- Never execute any script under `scripts/`, in any case: no `python scripts/...`, no `--selftest`, no running its `.sql` files, no seeding or migration runs. These scripts write to the live mars/abafar databases. Write, edit, read and statically check them (e.g. `py_compile`, SQL parsing) only; the user runs them.
- Migration/restore scripts (`mars_abafar_*`, `local-abafar_mars_*`, `local-seed_*`) are insert-only: they add rows missing in the target and never update or delete existing target rows (user decision 2026-12-17).
- Every script under `scripts/` is self-contained: no imports of shared project modules (each reads `scripts/.env` itself). Duplication between scripts is accepted (user decision 2026-12-17).
- Scripts work in batches: page source reads by key, insert and commit per batch (`BATCH_SIZE` from `scripts/.env`, default 100; batches run one after another, never in parallel). A failed batch is rolled back, reported and skipped; the run continues, and a re-run fills the gap (user decision 2026-12-17).
