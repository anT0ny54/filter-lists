# Changelog

Only the latest release is kept here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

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

### Review and verification

- Read every hand-written project file: all Python modules, both shell scripts, all three workflows, all four documentation files, the README, the CHANGELOG, the configuration files, and all 24 Python test files (23 test modules plus `_helpers.py`). Generated artifacts (`filters.txt`, `reports/`) were checked for structure and consistency; the README's published figures match `reports/latest.json`.
- Symbol scan across `scripts/` and `tests/`: no unused imports, no unreferenced top-level definitions, and no production symbols used only by tests.
- Unit suite: 364 tests run; 361 pass. The three failures are `tests/test_publish.py` hook-based cases (`test_branch_that_moves_again_during_retry_is_retried_again`, `test_gives_up_after_max_attempts`, `test_permanent_remote_rejection_is_not_retried`). The sandbox's git wrapper ignores repository hooks, so these cannot pass in this environment. They are environmental, not regressions.
- `filters.txt` still carries the `v7.6.2` header and Build-ID from the previous build. `scripts/validate.py` reports `[VERSION]` and `[BUILD-ID]` errors against it until the list is regenerated with `scripts/merge.sh` (live network access required).

### Action required

- Regenerate `filters.txt`, `sources.txt`, and `reports/` by running `scripts/merge.sh` with network access, then `python3 scripts/validate.py filters.txt`. The scheduled or push-triggered `update.yml` workflow performs this automatically.
