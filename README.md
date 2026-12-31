# 🚀 Filter-Lists

**Filter-Lists** is a deterministic, compatibility-first filter-list compiler. It fetches configured upstream lists, resolves bounded `!#include` graphs, normalizes and deduplicates rules, applies a strict Adblock Plus (ABP) compatibility policy, validates the generated output, and publishes build metadata with deterministic hashes and provenance.

**Current builder:** `v7.6.3`
**Output profile:** `strict-abp`

The project is designed around one principle: **prefer a predictable, portable filter list over accepting engine-specific syntax that may behave differently across blockers.**


## 📥 Subscribe

```text
https://raw.githubusercontent.com/anT0ny54/filter-lists/main/filters.txt
```

The generated `filters.txt` is a **strict ABP-compatible** list. It is intended to be consumable by Adblock Plus and compatible subsets/implementations in other blockers, but the project deliberately does not emit uBlock Origin- or AdGuard-only extensions.

## 🛡️ Syntax and compatibility

The compiler accepts documented ABP syntax and rejects unsupported engine-specific syntax.

### Supported

- Network blocking and exception filters.
- ABP request types (including `webbundle`) and their `~` inverse forms (`match-case` has no inverse; `~match-case` is reported as `unknown-option`); `elemhide`, `generichide`, and `genericblock` are exception-only. `document` is also exception-only except for ABP's documented `$addheader=...,document` blocking-rule case. None of these exception-only options has a `~` inverse.
- `domain=`, `sitekey=`, `csp=`, and ABP `rewrite=`.
- `header=` response-header matching.
- `addheader=` header injection, including the documented `document` targeting case.
- Element hiding: `##` and `#@#`.
- ABP extended CSS: `#?#`, including supported `:has()`, `:has-text()`, `:-abp-has()`, `:-abp-properties()`, `:-abp-contains()`, `:not()`, and `:xpath()` forms.
- ABP snippets (`#$#`, domain-scoped) and snippet exceptions (`#@$#`, optionally global).
- ABP inline CSS declarations under the documented safe property/value grammar. Inline `{...}` blocks are accepted only on `##` and `#?#`.
- ABP `remove: true`.

Security-sensitive features such as snippet execution (`#$#`), `header=`, and `addheader=` are policy-gated and should only be enabled for trusted sources. Snippet exceptions (`#@$#`) only disable matching snippets; they do not execute code and are not trust-gated. `remove: true` is controlled by the `allow_abp_remove_action` switch in `policies.yaml`; when it is off, a `remove` declaration is rejected wherever it appears in the style block. `allow_abp_snippets` governs both `#$#` snippets and `#@$#` snippet exceptions, and `allow_extended_css` governs `#?#` and, when `reject_ubo_extended_exceptions` is turned off, `#?@#`.

Input lines are trimmed of surrounding whitespace and a leading byte-order mark (BOM, also when whitespace follows it) before classification, so the same line always normalizes to the same rule and re-normalizing a published rule never changes it. The public `classify()` helper continues to accept raw input; the normalization pipeline classifies its already-cleaned value directly, avoiding a second whitespace/BOM pass without changing classification behavior.

### Rejected

- uBlock Origin procedural filters such as `##+js(...)`.
- uBO-only operators such as `:style()`, `:remove()`, `:upward()`, and `:matches-css()`.
- uBO-only extended-CSS exception syntax `#?@#`.
- Inline `{...}` style blocks on exception (`#@#`), snippet (`#$#`), or snippet-exception (`#@$#`) rules.
- ABP extended pseudo-classes (`:-abp-has()`, `:-abp-contains()`, `:-abp-properties()`, `:has-text()`, `:xpath()`) outside `#?#`. Without the extended-CSS separator they are not evaluated by ABP engines.
- AdGuard-only cosmetic extensions.
- Non-ABP network options such as `removeparam`, redirect/scriptlet options, and unknown options. Negated value options (`~domain=`, `~csp=`, `~sitekey=`, ...) are always rejected, whatever the unknown-option switch says, because `~` only negates request types and flags.
- Hosts-file syntax. This is not configurable: `rules.reject_hosts_format` and `rules.reject_html_error_pages` must stay `true` in `policies.yaml`, because the builder cannot emit those lines as ABP rules and a configuration that turns the gates off is refused at load time.
- HTML/error pages masquerading as filter lists.
- Malformed, duplicate, unsafe, or over-limit rules, including empty option-list tokens and repeated unescaped `$` delimiters; escaped literal dollars and `$` anchors in complete regex filters remain valid. Rules containing a byte-order mark (U+FEFF) after the first character are also rejected.
- Option-less patterns with no literal content (`*`, `||`, `^`, `@@*`, ...), which would match every request. Scoped forms such as `*$script,domain=example.com` remain valid.

`!#if` / `!#else` / `!#endif` conditional directives are **not evaluated**: the directive lines (together with `!#safari` and `!#end`) are dropped and the rules inside the blocks are processed like any other rule. `!#include` is resolved (bounded, see below) and its line is dropped from the output as well.

See [docs/SYNTAX-POLICY.md](docs/SYNTAX-POLICY.md) and [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md) for the exact contract.

## 🏗️ Build pipeline

```text
sources.yaml
    │
    ▼
fetch.py ──► downloads + bounded !#include traversal
    │
    ▼
parser.py ──► line cleaning (whitespace/BOM) + rule classification
    │
    ▼
normalize.py ──► canonical rules (policy gate from policies.yaml; constants in policy.py)
    │
    ▼
merge.py ──► deduplication + deterministic ordering, staged write of filters.txt
    │          └─ report.py ──► build report + anomaly/source-quality checks
    │                └─ health.py ──► per-source rolling reliability reputation
    ▼
filters.txt + sources.txt + reports/latest.json + reports/baseline.json + reports/history/ + reports/source-outcomes.json

Run afterwards by the workflow (not called by merge.py):
    validate.py ──► final integrity / Build-ID validation of filters.txt
    publish.sh  ──► commit + race-safe push (see Automation)
```

## 🔐 Reliability and correctness

The builder currently enforces the following:

- **Single-source configuration:** policy limits are loaded from `policies.yaml`.
- **Strict configuration validation:** duplicate YAML mapping keys, unknown keys in `policies.yaml` (including every `rules:` switch) and `sources.yaml`, wrong value types, contradictory rule switches (including turning off the hosts-file or HTML error-page gates), and a mismatched policy `version`/`profile` fail the build immediately with a clean `[ERROR] Configuration` message, before any download starts.
- **HTML/error-page and empty-download rejection:** fetch validation recognizes line-start `<!doctype>`, `<html>`, `<head>`, and `<body>` markers across LF, CRLF, and CR-only line endings. Its bounded streaming scan checks the full download, including markers after long comment/whitespace preambles and across read boundaries. Leading whitespace is matched using the same Unicode whitespace set as Python's `str.strip()` (including non-breaking and em spaces), and UTF-8 BOMs are handled even when a multi-byte sequence crosses a read boundary. The same streaming pass rejects semantically empty downloads containing only whitespace and/or BOMs; it does not rely on `bytes.strip()`, which recognizes only ASCII whitespace. The line classifier also rejects HTML structural tags, so denial-page text cannot be normalized into published rules merely because it uses non-ASCII leading whitespace.
- **Authoritative source registry:** `sources.yaml` is the only source registry; `sources.txt` is generated as a compatibility mirror containing one explanatory comment header followed by the enabled source URLs (it is not a URL-only file).
- **Bounded includes:** malformed include references (including invalid URL authorities) are skipped without aborting discovery of later valid includes. Relative `!#include` references are resolved against the final URL that served the parent list, so redirects do not incorrectly rebase child paths to the pre-redirect URL. `download()` returns a tuple-compatible `DownloadResult`: unpacking, indexing, length, and tuple equality retain the three-item `(ok, reason, transferred_bytes)` contract, while the `effective_url` attribute exposes the canonical final response URL. Older tuple-only downloader adapters remain supported; because a plain three-item tuple cannot carry redirect metadata, their relative includes fall back to the originally requested URL. Include depth, total source traversal, and download budgets are enforced globally. Before a request is scheduled, its worst-case byte allocation is reserved against the remaining global budget and the transfer is limited to that allocation. The fetcher requests identity encoding and does not auto-decompress response bodies, so compressed payloads cannot expand past the byte cap; a server that ignores identity encoding is rejected based on its `Content-Encoding` response header. Response headers are parsed once per redirect hop. Only final 2xx responses are accepted: supported redirects are validated hop-by-hop, while unsolicited `206 Partial Content` and other non-success statuses (including non-redirect 3xx) are rejected. Curl 8.4.0 or newer is required for size-limit enforcement on responses with unknown length; older versions are rejected before any network request. Transferred bytes count against the budget for accepted, rejected, partially failed, and retried attempts; each retry is a separate bounded transfer, so an overwritten partial file cannot erase bytes already received. After each concurrent wave finishes, unused request reservations are released; the global budget is reported exhausted only when actual transferred bytes have consumed the ceiling and eligible, unattempted work remains (an include blocked by the source-count limit is not a byte-budget failure).
- **Correct source health:** the health ratio is calculated from configured root sources; nested includes cannot inflate it.
- **Required-source gates:** configured required root sources must succeed.
- **SSRF protection:** source/include targets are resolved before connection, only public unicast addresses are allowed, multicast and reserved/special-purpose IPv6 ranges (including NAT64, Teredo, 6to4, and ORCHIDv2) are blocked, and validated DNS answers are pinned for curl. A URL-shaped but invalid/unresolvable ASCII hostname such as `a..example` is reported as `dns-resolution-failed`, and a malformed redirect `Location` as `redirect-invalid-url`; neither raises. Invalid Unicode hostname labels are rejected before DNS lookup instead of being silently remapped by platform-specific legacy IDNA handling. A standalone `download()` keeps a thread-safe DNS cache only for that download and its redirects/retries; a normal collection shares one cache across its workers, while overlapping or later collections remain isolated and re-resolve DNS. Direct resolver-helper calls do not retain pins between operations. Curl is invoked with `--disable` as its first option so user configuration files cannot override the request settings; `--noproxy "*"` bypasses proxy environment settings, and `--globoff` keeps literal `[]` and `{}` in one exact request instead of expanding them into multiple transfers. Redirects are validated hop-by-hop.
- **Deadline-aware fetching:** each transfer attempt receives only the remaining global fetch deadline; retryable timeouts, connection refusals, and transient HTTP statuses (408, 429, 500, 502, 503, 504) are retried with bounded backoff. `Retry-After` is honored, permanent 4xx failures are not retried, and bytes received by failed attempts are charged before another request is allowed.
- **Canonical source identity:** scheme/host normalization, literal `.` / `..` path-segment normalization (matching curl's outgoing request path), and fragment removal are used for source identity and include-cycle detection. Percent-encoded path segments remain distinct. Already-visited include targets are ignored before the source cap is evaluated, so an include cycle cannot falsely trigger the global source limit; only genuinely new canonical targets count toward that cap.
- **Deterministic rule output and identity:** normalization, sorting, deduplication, and Build-ID generation are deterministic. `filters.txt` also contains a `Last updated` timestamp, while `reports/latest.json` records `generated_at` and `build_seconds`; those operational fields intentionally vary between runs.
- **Full Build-ID validation:** `validate.py` recomputes the build identity from the active configuration and normalized rules, rejects duplicate metadata headers and out-of-order/noncanonical rules, and rejects all six recognized `!#` directives (`!#include`, `!#if`, `!#else`, `!#endif`, `!#safari`, and `!#end`) in generated output. Oversized decimal count headers are compared without unbounded integer conversion, so malformed metadata produces a normal validation error rather than a traceback. On invalid files, the validator retains and prints at most the first 100 diagnostic messages while still counting every error and returning a failing status.
- **Separator-aware feature gating:** `#$#` snippet execution, `header=` and `addheader=` are detected from the parsed rule. `#@$#` snippet exceptions are not trust-gated. Marker text inside the selector body of a rule that has a real separator (for example `example.com##div[data-x="#$#"]`) is ordinary element hiding and is not treated as a restricted feature. A marker that appears before the first real separator (for example `div[data-x="#$#"]##.ad`, whose prefix is not a valid domain) is read as the leftmost marker, so it is classified as a snippet and rejected; the rule is invalid either way, and only the reason text differs.
- **Strict grammar validation:** malformed options, unsupported procedural syntax, unsafe inline styles, malformed regex envelopes, C0/C1 control characters, interior byte-order marks, and over-limit rules are rejected.
- **Single-pass line cleaning:** normalization trims whitespace and leading BOMs once, then passes the cleaned value to the internal classifier. The public `classify()` interface still accepts and cleans raw input.
- **Detailed diagnostics:** rejection reasons, per-source statistics, SHA-256 hashes, fetch failures, and anomaly information are retained. Network-rule rejection reasons come from one validator, so the reason recorded in a report is always the same one `rejection_reason()` returns. Cosmetic reasons are derived from the leftmost separator, so marker text inside a selector (for example `div[data-x="#%#"]`) never changes the reason. If a source read or hash operation fails, only lines actually observed are included in aggregate counters; an unreadable empty file still carries a per-file error without a fabricated input/rejection line. A post-download hash read failure is recorded as a failed source instead of aborting the build.
- **Strict source encoding:** downloaded and custom rule files are decoded as UTF-8 (an optional leading UTF-8 BOM is accepted). Malformed byte sequences are recorded as per-file analysis errors; the source is rejected as a unit and the build fails rather than replacing invalid bytes and potentially publishing altered rules. Include discovery uses the same strict decoding rule and discards every include found in a source if a later byte sequence is malformed, so partially trusted files cannot trigger child fetches.
- **Strict URL validation:** source and redirect URLs containing raw control characters or whitespace—including leading/trailing whitespace—are rejected before parsing. Canonicalization never trims or silently rewrites an invalid URL, and invalid explicit ports are not silently removed.
- **Internationalized hostnames:** non-ASCII DNS names are canonicalized by the third-party `idna` package using UTS #46 non-transitional processing with `std3_rules=True` before source de-duplication, DNS resolution, and `curl --resolve`. This preserves distinct modern IDN names such as `faß.de` instead of mapping them to the IDNA 2003 alias `fass.de`; invalid contextual code points (for example, an incorrectly placed zero-width joiner) are rejected rather than silently removed. Python's built-in IDNA 2003 codec is not an equivalent substitute. The URL authority, resolver input, and validated address pin therefore use the same ASCII hostname.
- **Bounded default concurrency:** the builder uses ten download workers by default — the ceiling implied by the shipped download budget (`max_total_download_bytes // max_download_bytes` = 500 MiB // 50 MiB), since the build is network-bound well before it is CPU-bound (override with the `FILTER_LISTS_WORKERS` environment variable); effective concurrency is additionally capped by the configured global download budget and the reservations required by active transfers.
- **Historical reports:** only *successful* reports are archived under `reports/history/` as anomaly baselines, kept chronologically up to the configured retention limit. A newer run with the same Build-ID replaces the older archived report, so retention counts distinct builds; retention ordering compares UTC-normalized timestamps rather than raw ISO strings. Failed builds are never archived there, and unreadable, malformed, or non-object JSON entries are skipped during retention. A slim per-source baseline (`reports/baseline.json`, carrying only the fields anomaly detection compares) is written alongside each archive; when selecting a baseline the builder prefers the current report, then the slim baseline, and only then scans the full history files.
- **Source reputation:** per-URL success rate, consecutive failures, and a `poor`/`watch`/`good`/`excellent` label are computed from `reports/source-outcomes.json`, which records the per-source fetch outcome of **every** run, including failed builds. Consecutive runs on the same UTC day are compacted into a single stored entry (a source's outcome for the day is the AND of that day's runs, so a failure is never hidden by a later same-day success, and the entry keeps the newest run's identity); up to 120 day-entries are retained. One observation is counted per source per UTC day; a day counts as a success only if every run that day succeeded, so rebuilds cannot overweight a day and failures are not hidden. ISO timestamps are normalized to UTC when the instant fits Python’s datetime range; malformed, missing, or out-of-range timestamps stay as separate observations instead of collapsing into one undated bucket. The first run after upgrading seeds the file from retained successful reports. The report lists reputation only for the sources of the current run, so a disabled source disappears from it (its history is kept in case it is re-enabled).
- **Source quality gate:** `source_quality` in `policies.yaml` flags sources whose rule lines (comments, blanks and directives excluded) are mostly rejected, recorded in the report and logged as `[WARN]`. Optional `fail_on_critical` makes critical sources fail the build.
- **Safe anomaly handling:** warning-level anomalies are advisory by default; critical anomalies fail the build. Anomalies compare each source against the previous *successful* report; sources that failed in that report are not used as a baseline.
- **Safe publication:** `filters.txt` is staged to a temporary file and only replaced after report generation and anomaly/source-quality checks pass. Any source-analysis read or hash error also fails the build before staging. If report persistence or final publication fails, the report and matching run-level outcome are marked failed while the last good list is preserved; an archive-only failure after publication is warning-only. Temporary-file cleanup is best-effort and cannot mask the original build error or skip the status correction. The CI publisher refuses pre-staged index changes and treats `git add` failures as fatal rather than reporting a false no-op.

## ⚙️ Limits and policy

The shipped `policies.yaml` currently defines:

| Setting | Value |
|---|---:|
| Maximum rule length | 100,000 |
| Maximum include depth | 5 |
| Maximum per-download bytes | 52,428,800 (50 MiB) |
| Maximum total download bytes | 524,288,000 (500 MiB) |
| Maximum total sources | 500 |
| Global fetch/traversal deadline | 1,800 seconds |
| Minimum root-source success ratio | 80% |
| Successful report retention | 10 |
| Anomaly detection | Enabled |
| Source-quality gate | Enabled; warn ≥ 30%, critical ≥ 90% effective rejection (sources with ≥ 100 lines) |
| Critical source quality fails build | No |
| Warning anomalies fail build | No |

When upstream syntax is ambiguous, the compiler follows the documented policy and **rejects rather than guessing**.

Anomaly thresholds accept byte/rule change ratios from 0–10 (0–1000%) and a rejection-rate change from 0–1; the shipped `policies.yaml` uses 0.75 / 0.75 / 0.25.

## 📊 Build reports

`reports/latest.json` uses **schema 5**. Per-source `input_lines` and rejection counts include every input line, so comments, blank lines, and directives are accounted for with the reasons `comment`, `blank`, and `directive`. Successful-build `build_id` values are deterministic hashes of the active source manifest, policy/custom-rule content, and normalized rules. A pre-analysis source-health failure uses the configuration fingerprint as its diagnostic `build_id` because no normalized output has been assembled yet.

The report records:

- root and nested source requests/results
- total visited sources and download bytes
- source-limit and timeout status
- required-source failures
- root-source health ratio
- input, accepted, rejected, duplicate, and unique-rule counts
- rejection reasons
- per-source diagnostics and content hashes
- per-source rolling reliability reputation (daily observations, success rate, consecutive failures)
- per-source rule-yield findings (`source_quality`)
- anomaly baseline, thresholds, severity, and enforcement
- deterministic Build-ID and provenance hashes (successful builds)
- operational timestamps and elapsed build duration

See [docs/REPORT-SCHEMA.md](docs/REPORT-SCHEMA.md).

## ⚙️ Source configuration

`sources.yaml` is the **only authoritative source registry**.

The shipped registry enables 32 root sources (AdGuard Annoyances is present but disabled, see below):

- **EasyList family (ABP-native, `*-minified.txt`):** EasyList, EasyPrivacy, Fanboy Social, and 17 regional lists (China, Dutch, Germany, Liste FR, RU AdList, Portuguese, Spanish, Indo, Vietnam, Bulgarian, Israel, Italy, Lithuania, Polish, Indian, Latvian, RO).
- **AdGuard family (`filters.adtidy.org/extension/ublock/filters/<id>_optimized.txt`):** Base, Tracking Protection, Social Media, and regional lists (Chinese, Dutch, German, Japanese, French, Russian, Spanish, Turkish, Ukrainian) — 12 enabled AdGuard lists in total. These are the **uBlock-flavoured** AdGuard builds, which contain a lot of syntax the strict-ABP profile rejects (see [Source quality](#-source-quality)).

EasyList and EasyPrivacy are `required: true`; all others are optional and only count toward the root-source success ratio. Root-source health is judged by download success; rule yield is checked separately by the [source-quality gate](#-source-quality).

**AdGuard Annoyances is disabled** (`enabled: false` in `sources.yaml`): its uBlock build yielded 1 accepted rule from 2,743 lines under the strict-ABP profile. No ABP-compatible upstream URL is currently configured, so keep it disabled unless such a source is verified.

To disable a source:

```yaml
enabled: false
```

ABP security-sensitive features (`#$#` snippet execution, `header=`, `addheader=`) are rejected from every
source by default. `#@$#` snippet exceptions are not restricted because they do not run code. To allow the
security-sensitive features for a source you trust, opt in per source:

```yaml
trusted_abp_features: true
```

Comment and directive lines are never counted as restricted features, even if their text mentions `$header=` or `#$#`. `custom-rules.txt` is always trusted. The flag must be a real YAML boolean.

Do not edit `filters.txt` or `sources.txt` directly; they are generated artifacts.

## 🔧 Local build

Requirements:

- Python 3.12+
- `curl` 8.4.0 or newer
- PyYAML (`>=6.0,<7`) and the third-party `idna` package (`>=3.10,<4`; install both with `pip install -r requirements.txt`). The fetcher uses `idna.encode(..., uts46=True, transitional=False, std3_rules=True)` so internationalized hostnames are validated with UTS #46 non-transitional processing and STD3 rules; Python’s built-in IDNA 2003 codec is not an equivalent substitute.

Run:

```bash
pip install -r requirements.txt

# Offline checks first; these do not fetch upstream filter lists.
python3 -m compileall -q scripts tests
for script in scripts/*.sh; do bash -n "$script"; done
python3 - <<'PYVALIDATE'
import json
from pathlib import Path
import yaml

for path in (
    Path("policies.yaml"),
    Path("sources.yaml"),
    *Path(".github/workflows").glob("*.yml"),
):
    yaml.safe_load(path.read_text(encoding="utf-8"))
for path in (
    Path("reports/latest.json"),
    Path("reports/baseline.json"),
    Path("reports/source-outcomes.json"),
):
    json.loads(path.read_text(encoding="utf-8"))
print("YAML and JSON syntax: OK")
PYVALIDATE
python3 -m unittest discover -s tests -p 'test_*.py' -v
# Optional alternative runner when pytest is installed (not a runtime dependency).
pytest -q
python3 scripts/benchmark.py --repeats 3
python3 scripts/differential.py

# Live build and generated-list validation; this step requires network access.
bash scripts/merge.sh
python3 scripts/validate.py filters.txt
```

The YAML/JSON preflight above checks syntax only. Configuration keys and types, report invariants, and build behavior are checked separately by the unit suite and build gates.

Three cases in `tests/test_publish.py` (the moved-branch retry, retry exhaustion, and hook-declined push) simulate a competing push with git `pre-push` and `pre-receive` hooks. Environments that disable repository hooks, such as some sandboxes and hardened git wrappers, fail exactly those three cases. They are not builder defects; run them on a normal git installation.

The entry points are `merge.sh` (a thin wrapper that runs `merge.py`, the build orchestrator), `validate.py`, `benchmark.py`, and `differential.py`; `publish.sh` is the CI publisher. The remaining modules in `scripts/` (`config.py`, `fetch.py`, `normalize.py`, `parser.py`, `policy.py`, `report.py`, `health.py`) are import-only building blocks.

`benchmark.py` repeats its small fixture `--multiplier` times (default 5000) so the reported lines/second is stable. It benchmarks both per-line normalization and a representative merge workload (normalize → deduplicate → deterministic sort); pass `--skip-merge` to run only the normalization benchmark. To profile the checked-in output instead of the small fixture, use `python3 scripts/benchmark.py --input filters.txt --multiplier 1 --repeats 3`. Benchmark results are local measurements, not CI performance thresholds. `differential.py` is skipped unless `FILTER_ENGINE_CMD` is set; the command must contain the `{input}` placeholder or the script exits with status 2. Each fixture runs with a 300 s timeout, and a timeout counts as a failure.

`scripts/publish.sh` is for CI; it commits and pushes, so do not run it in a working copy you care about.

A live build requires network access to the configured upstream lists. The builder fails instead of publishing an incomplete result when the root-source health threshold is missed, a required source fails, the global source limit is reached, the global download-byte budget is exhausted, or the global fetch/traversal deadline is exceeded.

## 🤖 Automation

- **`update.yml`** uses `actions/checkout@v7` and `actions/setup-python@v7` on GitHub-hosted `ubuntu-latest` runners. It runs daily at 03:17 UTC, on manual dispatch, and on pushes to `main` that touch `sources.yaml`, `custom-rules.txt`, `policies.yaml`, `scripts/**`, `tests/**`, `requirements.txt`, or the workflow itself. It runs the test suite, builds, and strictly validates the generated list. Before publishing, its report gate checks the schema and builder version, a nonzero rule count, root-source success ratio and required-source status, absence of timeout/source-limit/download-budget exhaustion, zero critical anomalies and no enforced anomaly failure, source-manifest hash shape, and total transferred bytes within the configured ceiling. It then publishes `filters.txt`, `sources.txt`, `reports/latest.json`, `reports/baseline.json`, `reports/history/`, and `reports/source-outcomes.json` only if they changed. If the build fails, only `reports/source-outcomes.json` is published (nothing else) so failures still count toward source reputation.
- **`validate.yml`** also uses the current v7 checkout and Python setup actions. It runs on pull requests that touch the same paths (plus `.github/workflows/**`) and on manual dispatch: byte-compile, test suite, benchmark, and the optional differential test. It never publishes.
- **`Keep-Alive.yml`** uses `actions/checkout@v7` and runs on the 1st and 15th of each month at 03:47 UTC (and manually); it rewrites `.github/keep-alive.txt` with a timestamp so scheduled workflows are not disabled for repository inactivity.

- **`scripts/publish.sh`** is the only code that pushes from CI (both `update.yml` steps and `Keep-Alive.yml` use it). The workflows check out `main` once and push minutes later, so a human push in between makes a plain `git push` fail as a non-fast-forward. `publish.sh` handles that:
  1. It commits the generated paths and pushes.
  2. If the push is rejected because the branch moved, it fetches the new tip, resets onto it, copies the freshly built files over the top (deletions such as history pruning included) and pushes again, up to 5 attempts (`PUBLISH_MAX_ATTEMPTS`) with a short backoff (`PUBLISH_RETRY_DELAY`). Generated files are overwritten rather than merged, so this cannot hit a merge conflict.
  3. `update.yml` passes its build inputs (`sources.yaml`, `custom-rules.txt`, `policies.yaml`, `scripts/`, `tests/`, `requirements.txt`, the workflow file) as `--guard`s. If any of them changed on the new tip, the output just built is stale, so it is **not** published (the step exits 0 with a warning) and the run that the change triggers, or the next scheduled run, rebuilds.
  4. Failures that are not a moved branch (permissions, branch protection or hook declines reported as `[remote rejected]`, network) fail immediately instead of being retried. Only git's `[rejected]` non-fast-forward / `fetch first` forms, stale-info and ref-lock errors are retried. Pre-staged index changes are refused, and failures while staging the requested paths stop publication.

Human pushes are not part of the `repo-write` concurrency group, which only serializes `update.yml` and `Keep-Alive.yml` with each other; `publish.sh` covers the rest. Note that a human push that touches build inputs and carries `[skip ci]` will not trigger its own rebuild, so the next scheduled run picks it up.

`actions/checkout@v7` refuses fork-pull-request checkout by default under the privileged `pull_request_target` and `workflow_run` events. These workflows do not use either event: `validate.yml` uses ordinary `pull_request`, while the update and keep-alive workflows use push, schedule, or manual-dispatch triggers. Preserve that distinction when changing workflow triggers. Do not set `allow-unsafe-pr-checkout: true` unless fork code has been explicitly reviewed and a privileged trigger is genuinely required.
The workflows currently use GitHub-hosted `ubuntu-latest` runners. If they are moved to self-hosted runners, require Actions Runner `v2.327.1` or later: `actions/setup-python` uses the Node 24 action runtime, whose minimum runner version is `v2.327.1`.

## 🧪 Verification coverage

Latest repository verification (2026-12-31, review pass 18; builder `v7.6.3`, generated list unchanged): `python -m pytest -q` passes **389 tests** (including **354 subtests**), and `python -m unittest discover -s tests -p 'test_*.py'` passes **389 tests**. `python -m compileall -q scripts tests` and `bash -n scripts/*.sh` pass. The checked-in `filters.txt` passes `scripts/validate.py` with **146,073 accepted rules and zero errors**. The three-repeat benchmark on all 146,090 lines (`python scripts/benchmark.py --input filters.txt --multiplier 1 --repeats 3`) reported normalization median **1.068 s** (**136,769 lines/s**) and merge median **1.672 s** (**87,370 lines/s**); timings are machine-specific, not CI thresholds. The pass 15 ASCII/Unicode DNS-hostname validation fix remains covered: UTS #46 non-transitional IDNA with STD3 rules rejects malformed ASCII labels and A-labels before DNS resolution, while valid IPv4, IPv6, IDN, and terminal-dot hostnames remain supported. The pass 13 streaming download checks still cover LF/CRLF/CR-only boundaries, all Python Unicode whitespace characters, BOMs, split UTF-8 sequences, and semantically empty payloads; the prefix matcher was independently compared with Python's whitespace set across all **1,112,064 Unicode scalar values**, with no mismatches. All 13 report/history JSON documents parse, and the 32 enabled URLs in `sources.txt` match the `sources.yaml` registry in order. The requested merged project (original archive plus passes 10, 13, 15, and 17) was read in full before judgment (**72 files, 7,789,730 bytes, 174,460 text lines**). The production import/AST review found no unused imports, duplicate top-level definitions, or unreferenced private production definitions; no merge-conflict markers or additional reproducible production-code defects were found. No safe production-code optimization or dead-code removal was identified, so production source and generated artifacts were left unchanged; only this verification record and the latest changelog log were updated. The optional differential harness was not run because `FILTER_ENGINE_CMD` is not configured. Static lint tools (`pyflakes`, `ruff`, and `shellcheck`) were unavailable and were not run.

The repository test suite covers:

- parser classification, including raw-input/pre-cleaned equivalence for network and cosmetic rules, comments/directives, whitespace/BOM, hosts/HTML errors, hash comments, and blank lines
- strict ABP normalization and canonicalization
- normalization idempotency (corpus, fuzz-property and regression inputs)
- network options and option validation
- cosmetic and extended-CSS rules
- ABP header/addheader/snippet/snippet-exception/inline-style/remove features
- nested includes, relative includes after redirects (resolved against the final response URL), backward-compatible three-item downloader results for older tuple-only callers, malformed URL authorities (including unmatched IPv6 brackets), literal dot-segment URL canonicalization, exact single-request handling for bracket/brace URL paths and queries (curl globbing disabled), canonical include-cycle detection, and source-limit accounting that distinguishes cycles from unseen children
- non-transitional UTS #46 IDN canonicalization (including distinct `faß.de` / `fass.de` handling), canonical IP-literal identity, including expanded/compressed IPv6 forms, rejection of bracketed non-IPv6 authorities and scoped IPv6 endpoints, rejection of invalid contextual joiners before DNS, and consistency between the canonical hostname, resolver input, and curl DNS pin
- source-health and required-source accounting
- global source/download limits and deadlines, including fail-closed handling when the total download-byte budget is exhausted
- stable report record ordering and Build-ID generation
- per-source diagnostics and hashes
- anomaly detection and historical baselines
- deterministic Unicode/property fuzzing (**at least 5,000 iterations per fuzz property**)
- SSRF protection, hop-by-hop redirect validation, and operation-scoped DNS pin caching (shared within a collection, isolated across standalone downloads and concurrent collections); reference-counted single-flight locks remain shared by queued waiters and are removed after the final caller exits, even when all resolver attempts raise
- malformed-UTF-8 include traversal, raw URL control characters and surrounding whitespace, and invalid explicit ports
- staged-output publication and failed-report baseline handling
- per-source quality gate and failed-run source-outcome history
- UTC-day outcome-history compaction across timestamp offsets, with malformed and out-of-range timestamps preserved as separate observations; the stored outcomes schema is checked before reading or writing (unknown formats are preserved and logged), and only non-empty source URLs with real boolean outcomes are accepted, so strings and numbers cannot be coerced into successful fetches
- download validation (binary data, HTML/error pages including body-only responses, LF/CRLF/CR-only line endings, markers after long comment/whitespace preambles and across read boundaries, ASCII/Unicode-whitespace- and BOM-only empty files including split UTF-8 sequences, valid content after split Unicode whitespace, and bounded 1 MiB streaming reads)
- download-byte accounting and per-request reservations across rejected responses and partial transfer failures, including chunked bodies with unknown size, plus reuse of unused concurrent reservations before global-budget cutoff
- compressed response rejection when servers ignore identity encoding
- valid CSS hex color lengths in inline-style declarations
- explicit zero-port preservation in DNS resolution and connection pinning
- malformed inline-style rejection (unbalanced braces, trailing text after a style block, and blocks with no declarations)
- duplicate metadata-header rejection (`Total rules`, `Build-ID`, `Source manifest SHA-256`, `Version`) and rejection of all recognized `!#` directives in the generated-list validator
- `allow_abp_remove_action` honoured in every declaration position
- BOM/whitespace cleaning: BOM-prefixed rules and HTML error pages, includes after leading whitespace or a BOM on later lines, plus a BOM fuzz idempotency check
- comment/directive lines never labelled as restricted ABP features
- cosmetic rejection reasons judged by the leftmost separator (`engine-specific-syntax` only for real AdGuard/uBO separators)
- DNS resolution and malformed-redirect failures returned as reasons, not raised
- outcome history read once per build, and the reputation and record paths agree
- source reputation limited to the sources of the current run
- two-phase benchmark covering normalization and a representative merge workload
- curated real-world syntax corpus
- strict configuration key/type validation and fail-fast policy loading
- generated-list validator hardening (encoding, file-read errors, version/Build-ID suffix, sort order, indented comment-like lines, all six recognized list directives, and 5,000-digit numeric count headers are reported without crashing); diagnostic storage is bounded to 100 messages while the full error total is preserved
- strict source-file UTF-8 decoding, malformed-byte rejection, preservation of a valid leading UTF-8 BOM, and C1 control rejection in non-regex filters
- explicit rejection of incomplete HTTP 206 responses and non-redirect 3xx responses
- over-broad pattern rejection
- hosts-file and HTML error-page lines never accepted as rules, and refusal of configurations that would allow them
- interior byte-order-mark rejection, and a failed build whose report cannot be written is logged and still fails cleanly
- rejection-reason agreement between the build pipeline and `rejection_reason()` (fuzzed), header-block parsing, and unreadable-source records
- regression tests
- race-safe publishing (`publish.sh`) against a real bare remote: moved branch, generated-file conflicts, pruned history files, stale build inputs, repeated races, non-retryable failures including hook declines, failed `git add`, and pre-staged index changes
- optional external-engine differential testing executed directly as an argument vector, without invoking a shell
- repeatable normalization and representative merge benchmark


## 🔍 Source quality

Download success does not mean a source contributes rules, so each build also evaluates rule yield per source. The **effective rejection rate** is the share of rule lines (input lines minus comments, blanks, and directives) that the strict-ABP profile rejected. With the shipped policy, sources of at least 100 lines at or above 30% are reported as `warning` and at or above 90% as `critical` in `reports/latest.json` (`source_quality`) and in the build log. They are advisory unless `source_quality.fail_on_critical: true`.

Snapshot from the newest checked-in report (`reports/latest.json`, generated 2026-12-31 10:48:17 UTC by builder v7.6.3): 32/32 root sources OK, 194,119 input lines (including 3 custom-rule lines), 164,770 accepted, 146,073 unique rules, and 29,349 rejected (15.12% overall rejection rate). The only source flagged by the quality gate is AdGuard Ukrainian (`warning`, 32.73% effective rejection rate).

| Source | Input lines | Accepted | Rejection rate* | Main rejection reasons |
|---|---:|---:|---:|---|
| AdGuard Ukrainian | 5,343 | 3,583 | 32.94% | `unknown-option` (1,608), `ubo-only-syntax` (123) |
| AdGuard Social Media | 33,940 | 24,308 | 28.38% | `ubo-only-syntax` (7,856), `unknown-option` (702) |
| AdGuard Turkish | 6,953 | 5,347 | 23.10% | `ubo-only-syntax` (794), `invalid-cosmetic-rule` (506) |
| AdGuard Russian | 6,693 | 5,302 | 20.78% | `ubo-only-syntax` (634), `unknown-option` (585) |
| AdGuard Base | 44,719 | 36,199 | 19.05% | `ubo-only-syntax` (5,071), `unknown-option` (1,478) |
*The table shows the five highest plain rejection rates among sources meeting the 100-line quality-gate minimum; this rate is the share of all input lines rejected (comments included). The quality gate uses effective rejection rate, excluding comments, blanks and directives; AdGuard Ukrainian's effective rate is 32.73%.

Most EasyList-family sources reject under 5% of lines (mostly comments). Rejection of AdGuard/uBO-only syntax is intentional under the strict-ABP policy. Figures change with every upstream update; consult `reports/latest.json`.

## 📄 License

[`LICENSE`](LICENSE) is the standard MIT License followed by informational notices (no affiliation, third-party list ownership, no warranty, limitation of liability, compliance with local law, severability). The notices do not restrict the MIT grant. Earlier versions of the file added personal-use-only, no-distribution and no-commercial-use terms that contradicted MIT; those were removed in v7.6.0. This is not legal advice — if you want a restrictive license instead, replace the file with one coherent text and consult a lawyer. Third-party upstream lists remain under their own licenses.

## 📚 Documentation

- [Syntax policy](docs/SYNTAX-POLICY.md)
- [Compatibility matrix](docs/COMPATIBILITY.md)
- [Build report schema](docs/REPORT-SCHEMA.md)
- [Differential engine testing](docs/DIFFERENTIAL-TESTING.md)
- [Changelog](CHANGELOG.md)

## 🔗 Related projects (not part of this repository)

The services below are maintained separately and are **not** part of this repository, its build pipeline, or its release cycle. They are listed here for convenience only.

### 🌐 Free DNS Services

High-performance DNS utilizing HaGeZi Blocklists (Multi Pro + TIF).

| Blocklist | DNS-over-HTTPS (DoH) |
| :--- | :--- |
| Multi Pro + TIF | `https://freedns.koyeb.app/dns-query` (Recommended) |
| Multi Pro + TIF | `https://dns.mydoh.workers.dev/dns-query` (Recommended) |
| Multi Pro + TIF | `https://dns-pi.vercel.app/api/doh/dns-query` (Recommended) |
| Multi Pro + TIF | `https://dnssix.netlify.app/api/doh/dns-query` |
| Multi Pro + TIF | `https://dns-93aca.containers.snapdeploy.app/dns-query` |
| Multi Pro + TIF | `https://doh-93aca.containers.snapdeploy.app/dns-query` |

### ⚡ Bandwidth Hero Server

A lightweight image optimization proxy designed to slash bandwidth usage and accelerate web browsing.

Bandwidth Hero Server fetches remote images, compresses them on the fly, and delivers optimized versions to the client. This significantly reduces data consumption while improving page load performance.

🖥️ **Live Demo:** [Bandwidth Hero](https://bhserv.netlify.app/).

## Supporting the Project

If you find this project useful, donations are appreciated:

- **Bitcoin**: `1HntwKxyqGCfnSGvGLMUTRAqLnTvLarAQP`
