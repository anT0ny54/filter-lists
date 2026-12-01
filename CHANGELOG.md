# Changelog

Only the latest modified log is kept here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

### Changed

- `README.md`: clarified that the local YAML/JSON preflight validates syntax only; configuration semantics, report invariants, and build behavior are covered by the unit suite and build gates.

### Reviewed

- Confirmed the malformed-include regression fix remains in `scripts/fetch.py`; a malformed URL authority is skipped without preventing later valid include discovery.
- Confirmed `sources.txt` has its generated comment header followed by exactly the 32 enabled URLs from `sources.yaml`.
- Reconciled `reports/latest.json` and `reports/baseline.json`: both describe the same successful build identity and timestamp, with 32 per-source records. The latest report records 32/32 successful root sources, 208,633 input lines, 179,354 accepted lines, 158,944 unique rules, and a 14.03% overall rejection rate.
- Checked all 55 entries in `reports/source-outcomes.json`: chronological from 2026-10-07 through 2026-11-30, each records only successful source outcomes, and the last entry matches the latest report.
- Parsed all 35 Python files and scanned imports/top-level definitions: no unused-import candidates or duplicate top-level definitions were found. No additional reproducible production bug, dead-code removal, or safe output-preserving optimization was demonstrated, so production code and generated filter/report outputs were left unchanged.

### Tests and checks

- Full unit suite: **343 tests passed**.
- Python compilation, shell syntax, YAML parsing, and JSON parsing: passed.
- Source registry/mirror and report cross-checks: passed.
- Three-repeat benchmark: normalization 196,928.6 lines/s; representative merge 195,269.8 lines/s (local, environment-specific).
- Optional external-engine differential test: not run in this pass; `FILTER_ENGINE_CMD` is not configured.
