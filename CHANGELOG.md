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

### Modified (2026-12-31 review pass 18)

No builder, policy, source-registry, application, or report-schema version was bumped. The generated `filters.txt`, Build-ID, reports, and report history were left unchanged.

#### Review findings

- Reconstructed the exact requested merge by applying the original `filter-lists-main/` archive and overlays from passes 10, 13, 15, and 17 inside the project root. Read every file in the resulting 72-file tree in full before judgment (**7,789,730 bytes / 174,460 text lines**).
- Re-ran the full pytest and unittest suites on that exact merged tree: **389 tests passed** in each runner (pytest also reports **354 subtests passed**).
- Rechecked the pass 15 DNS-hostname validation across URL parsing and canonicalization. UTS #46 non-transitional IDNA with STD3 rules rejects malformed ASCII labels and A-labels before DNS resolution, while valid IPv4, IPv6, IDN, and terminal-dot hostnames remain supported. Legacy numeric IPv4 spellings that resolve to loopback were also confirmed to be rejected by the public-address gate.
- Rechecked streaming download validation from passes 10 and 13: LF/CRLF/CR-only line endings, Unicode whitespace and BOM prefixes, split multibyte sequences, long preambles, HTML/error-page rejection, semantically empty payloads, and bounded-memory scanning. The byte-prefix matcher was independently compared against Python's full Unicode whitespace set plus U+FEFF over all **1,112,064 Unicode scalar values**, with zero mismatches.
- Rechecked DNS pinning and SSRF protections, URL canonicalization, redirect/retry/byte-budget handling, include traversal, unsupported source-outcome schema preservation, report persistence, and build/publish workflows. No additional reproducible production-code defect or safely removable dead code was identified.
- The production AST/import review found no unused production imports, duplicate top-level definitions within a module, or unreferenced private production definitions. No merge-conflict markers were found. All 13 report/history JSON documents parse, all five repository YAML/workflow documents parse, and the 32 enabled URLs in `sources.txt` match the canonical `sources.yaml` registry in order.
- No further production-code change or safe production optimization was justified. Production sources, tests, generated filters, Build-ID, and report history therefore remain unchanged; only `README.md` and this latest modified log were updated.

#### Verification

- `python -m pytest -q`: **389 passed, 354 subtests passed**.
- `python -m unittest discover -s tests -p 'test_*.py'`: **389 tests passed**.
- `python -m compileall -q scripts tests` and `bash -n scripts/*.sh`: passed.
- `python scripts/validate.py filters.txt`: **146,073 accepted rules, 0 errors**.
- YAML syntax validation passed for policies, source registry, and all workflow files; all 13 report/history JSON documents parse.
- The 32 enabled URLs in `sources.txt` match the canonical `sources.yaml` registry in order.
- `python scripts/benchmark.py --input filters.txt --multiplier 1 --repeats 3`: normalization median **1.068 s** (**136,769 lines/s**) and merge median **1.672 s** (**87,370 lines/s**). Timings are machine-specific, not performance thresholds.
- The exhaustive Unicode prefix comparison checked **1,112,064 scalar values** with no mismatches; legacy numeric loopback host forms were blocked.
- `python scripts/differential.py` was not run because `FILTER_ENGINE_CMD` is not configured. `pyflakes`, `ruff`, and `shellcheck` were unavailable and were not run.
