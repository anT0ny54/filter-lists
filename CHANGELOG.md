# Changelog

Only the latest release and the most recent modified log are kept here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [7.6.3] - 2026-12-12

### Changed

- Builder version bumped from `7.6.2` to `7.6.3` in `scripts/config.py` (`BUILDER_VERSION`), `policies.yaml` and `sources.yaml` headers, and `README.md`.
- `scripts/merge.py`: the two duplicated failed-report writes share one `record_failed_report` helper. Behavior is unchanged: a report-write error is still logged and never raised.
- `scripts/merge.py`: the `curl` availability check runs before the previous-report baseline is loaded.
- `scripts/config.py`: the built-in fallback for each `policies.yaml` limit and for `history.retention` is a named constant (`DEFAULT_MAX_RULE_LENGTH`, `DEFAULT_MAX_DOWNLOAD_BYTES`, and so on) instead of a repeated literal. Values are unchanged.
- `README.md`: the entry-point list now names `merge.py`, and a duplicated paragraph on `!#if` handling is removed.
- `tests/test_regressions.py`: the `_helpers` import moved to the top of the module.
- `tests/test_fetch.py`: `FetchBudgetWaveTests` reuses the module-level `allow_local_fixture_fetch` helper.
- `tests/test_idempotency.py`: comments that referred to test modules are replaced with descriptions of the corpus shapes.

### Removed

- `scripts/normalize.py`: the `pattern == "/"` branch in `valid_network_pattern` could never run, because a lone `/` also ends with `/` and is decided by the regex-envelope check first. Behavior is unchanged: `/` is still rejected.
- `scripts/merge.py`: the `zero_source_failure` flag was unreachable, since the build already returns early when no sources are configured and `fail_if_zero_sources` is set. The health gate is otherwise unchanged.

### Fixed

- `scripts/fetch.py`: `_AddressPinCache.get_or_resolve` releases its per-host lock if the resolver raises an unexpected exception, instead of leaving a stale entry in the cache's bookkeeping. Ordinary DNS failures were already returned as results and are unaffected.
- `tests/test_hardening.py`: docstring version reference updated.

### Modified (2026-12-22 review pass 2)

No builder, policy, or source version was bumped. Runtime output is unchanged: `filters.txt`, the Build-ID, and the generated reports are identical to the previous build.

#### Changed

- `scripts/config.py`: `_idna_ascii_hostname` is memoized with `lru_cache`. Each URL, redirect, and include was re-running UTS #46 processing for hostnames that repeat across a build. The function is pure, so results are unchanged.
- `scripts/fetch.py`: stdlib imports are ordered alphabetically (`pathlib` before `threading`).
- `README.md`: the paragraph on marker text in CSS attributes overstated the behavior. A marker inside a selector body after a real separator (`example.com##div[data-x="#$#"]`) is ordinary element hiding. A marker before the first real separator is classified as a snippet and rejected, which changes only the rejection reason text.

#### Fixed

- `tests/test_fetch.py`: the comment above `test_global_budget_queues_sources_instead_of_marking_them_failed` described a budget that does not match the test (it says "1-byte-sized reservations"; the test uses a 256-byte global budget and 64-byte per-request caps).
- `tests/test_normalize.py`: missing blank line before `test_c1_unicode_controls_are_rejected_in_all_rule_shapes`.

#### Verification

- Full review of all 72 repository files: every script, workflow, configuration file, document, and test module was read. The 6.5 MB `filters.txt` and the report JSON files were checked programmatically, not line by line.
- AST scan for unused imports and unreferenced top-level definitions: none.
- Production-reference scan for every top-level symbol in `scripts/`: none unused.
- `unittest discover`: 368 tests. The 3 `test_publish.py` hook cases fail in sandboxes that ignore git hooks (see README); the other 365 pass.
- `scripts/validate.py filters.txt`: 144,305 accepted rules, 0 errors.
- Probes: about 50 network and cosmetic rule shapes confirmed that accepted rules are idempotent and that rejection reasons match the documented grammar. Source-reputation same-day compaction and UTC-offset ordering behave as documented.
- Known limitation, not changed: cosmetic separator classification uses the leftmost marker, so a marker placed before the first real separator changes only the rejection reason.
