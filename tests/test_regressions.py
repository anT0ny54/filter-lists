import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
import sys
sys.path.insert(0, str(SCRIPTS))

import config
import fetch
import normalize
from _helpers import load_script, setup_config_root, setup_merge_root
from config import DEFAULT_SOURCE_QUALITY, canonical_url
from fetch import collect_sources, validate_download
from normalize import normalize_rule


class DeterministicFetchTests(unittest.TestCase):
    def test_result_order_is_deterministic_under_out_of_order_completion(self):
        def run(a_delay, z_delay, urls):
            with tempfile.TemporaryDirectory() as tmp:
                def fake_download(url, output, timeout, max_download_bytes):
                    if url.endswith("/a"):
                        time.sleep(a_delay)
                        content = "||a.example^\n! enough padding for validation\n"
                    else:
                        time.sleep(z_delay)
                        content = "||z.example^\n! enough padding for validation\n"
                    output.write_text(content, encoding="utf-8")
                    return True, "", output.stat().st_size

                with patch.object(fetch, "download", side_effect=fake_download):
                    files, stats = collect_sources(
                        urls,
                        Path(tmp),
                        time.monotonic(),
                        2,
                        lambda _: None,
                        total_timeout=30,
                        max_include_depth=0,
                        max_download_bytes=1024 * 1024,
                        max_total_download_bytes=1024 * 1024,
                        max_total_sources=10,
                    )

            return [p.name for p in files], [item["url"] for item in stats["results"]], stats

        urls = ["https://example.com/a", "https://example.com/z"]
        first_files, first_results, first_stats = run(0.03, 0.0, urls)
        second_files, second_results, second_stats = run(0.0, 0.03, list(reversed(urls)))

        self.assertEqual(first_results, urls)
        self.assertEqual(second_results, list(reversed(urls)))
        self.assertEqual(first_files, ["source-000000.txt", "source-000001.txt"])
        self.assertEqual(second_files, ["source-000000.txt", "source-000001.txt"])
        self.assertEqual(
            first_stats["successful"] + first_stats["failed"],
            first_stats["requested"],
        )
        self.assertEqual(
            first_stats["root_successful"] + first_stats["root_failed"],
            first_stats["root_requested"],
        )
        comparable = lambda items: [
            {key: value for key, value in item.items() if key != "path"}
            for item in items
        ]
        self.assertEqual(
            comparable(second_stats["results"]),
            list(reversed(comparable(first_stats["results"]))),
        )

    def test_validate_download_scans_entire_file_for_nul_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.txt"
            path.write_bytes(
                b"||example.com^\n"
                + b"x" * (256 * 1024)
                + b"\x00"
                + b"y" * 1024
            )
            with patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read")):
                ok, reason = validate_download(path, 1024 * 1024)
        self.assertFalse(ok)
        self.assertEqual(reason, "binary-data")


class ConfigRegressionTests(unittest.TestCase):
    def test_canonical_url_removes_default_ports(self):
        self.assertEqual(
            canonical_url("HTTPS://EXAMPLE.com:443/a#fragment"),
            "https://example.com/a",
        )
        self.assertEqual(
            canonical_url("http://example.com:80/a"),
            "http://example.com/a",
        )
        self.assertEqual(
            canonical_url("https://example.com:8443/a"),
            "https://example.com:8443/a",
        )

    def test_duplicate_source_names_are_rejected_case_insensitively(self):
        setup_config_root(self, config, sources_yaml="""sources:
  - name: Example List
    url: https://example.com/one.txt
  - name: example list
    url: https://example.org/two.txt
""", policies_yaml="""limits: {}
source_health: {}
history: {}
anomaly_detection:
  enabled: false
""")
        with self.assertRaisesRegex(ValueError, "duplicate source name"):
            config.load_config()

    def test_zero_enabled_sources_can_be_allowed_by_policy(self):
        setup_config_root(self, config, sources_yaml="sources: []\n",
                          policies_yaml="""source_health:
  fail_if_zero_sources: false
""")
        loaded = config.load_config()
        self.assertEqual(loaded.sources, ())
        self.assertFalse(loaded.fail_if_zero_sources)


class RulePolicyRegressionTests(unittest.TestCase):
    def normalize_with_rules(self, rules_yaml: str, rule: str):
        setup_config_root(self, config, policies_yaml=rules_yaml)
        config.load_rule_policy.cache_clear()
        config.load_policy_limits.cache_clear()
        try:
            return normalize_rule(rule)
        finally:
            config.load_rule_policy.cache_clear()
            config.load_policy_limits.cache_clear()

    def test_yaml_can_disable_network_filters(self):
        self.assertIsNone(
            self.normalize_with_rules(
                "rules:\n  allow_network_filters: false\n",
                "||example.com^",
            )
        )
        self.assertEqual(
            self.normalize_with_rules(
                "rules:\n  allow_network_filters: true\n",
                "||example.com^",
            ),
            "||example.com^",
        )

    def test_yaml_can_disable_cosmetic_and_extended_css_filters(self):
        # Disabling the cosmetic gate drops ordinary cosmetic rules; the
        # sub-feature switches must be disabled alongside it (an enabled
        # sub-feature under a disabled gate is a contradictory config, see
        # test_yaml_contradictory_cosmetic_policy_is_rejected).
        self.assertIsNone(
            self.normalize_with_rules(
                "rules:\n"
                "  allow_abp_cosmetic: false\n"
                "  allow_abp_snippets: false\n"
                "  allow_extended_css: false\n"
                "  allow_abp_inline_styles: false\n"
                "  allow_abp_remove_action: false\n",
                "example.com##.ad",
            )
        )
        self.assertIsNone(
            self.normalize_with_rules(
                "rules:\n  allow_extended_css: false\n",
                "example.com#?#div:-abp-has(.ad)",
            )
        )

    def test_yaml_contradictory_cosmetic_policy_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "allow_abp_cosmetic"):
            self.normalize_with_rules(
                "rules:\n  allow_abp_cosmetic: false\n",
                "example.com##.ad",
            )
        with self.assertRaisesRegex(ValueError, "allow_abp_cosmetic"):
            self.normalize_with_rules(
                "rules:\n"
                "  allow_abp_cosmetic: false\n"
                "  allow_abp_snippets: false\n"
                "  allow_extended_css: true\n",
                "example.com##.ad",
            )

    def test_remove_action_cannot_be_enabled_without_inline_styles(self):
        setup_config_root(self, config, policies_yaml=(
            "rules:\n  allow_abp_inline_styles: false\n"
            "  allow_abp_remove_action: true\n"
        ))
        with self.assertRaisesRegex(ValueError, "allow_abp_inline_styles"):
            config.load_config()

    def test_yaml_can_allow_ubo_only_cosmetic_forms(self):
        self.assertEqual(
            self.normalize_with_rules(
                "rules:\n  reject_ubo_procedural: false\n",
                "example.com##+js(set-constant, foo, true)",
            ),
            "example.com##+js(set-constant, foo, true)",
        )
        self.assertEqual(
            self.normalize_with_rules(
                "rules:\n  reject_ubo_extended_exceptions: false\n",
                "example.com#?@#.ad",
            ),
            "example.com#?@#.ad",
        )

    def test_snippet_switch_also_gates_snippet_exceptions(self):
        # allow_abp_snippets governs both #$# and #@$#; a disabled snippet
        # feature must not leave snippet exceptions behind.
        off = "rules:\n  allow_abp_snippets: false\n"
        self.assertIsNone(self.normalize_with_rules(off, "example.com#$#abort-on-property-read.js"))
        self.assertIsNone(self.normalize_with_rules(off, "example.com#@$#abort-on-property-read.js"))
        self.assertEqual(
            self.normalize_with_rules("rules: {}\n", "example.com#@$#abort-on-property-read.js"),
            "example.com#@$#abort-on-property-read.js",
        )

    def test_extended_css_switch_also_gates_ubo_extended_exceptions(self):
        # With the UBO exception rejection turned off, allow_extended_css must
        # still govern the #?@# form.
        self.assertIsNone(self.normalize_with_rules(
            "rules:\n  reject_ubo_extended_exceptions: false\n  allow_extended_css: false\n",
            "example.com#?@#div.ad",
        ))
        self.assertEqual(
            self.normalize_with_rules("rules:\n  reject_ubo_extended_exceptions: false\n", "example.com#?@#div.ad"),
            "example.com#?@#div.ad",
        )

    def test_gated_rejection_reasons_match_switches(self):
        policy = dict(normalize.load_rule_policy(), allow_abp_snippets=False)
        self.assertEqual(
            normalize.rejection_reason("example.com#@$#abort-on-property-read.js", rule_policy=policy),
            "abp-snippets-disabled",
        )
        policy = dict(normalize.load_rule_policy(), reject_ubo_extended_exceptions=False, allow_extended_css=False)
        self.assertEqual(
            normalize.rejection_reason("example.com#?@#div.ad", rule_policy=policy),
            "extended-css-disabled",
        )

    def test_yaml_can_control_option_and_rewrite_restrictions(self):
        self.assertEqual(
            self.normalize_with_rules(
                "rules:\n  reject_unknown_options: false\n",
                "||example.com^$foo=bar",
            ),
            "||example.com^$foo=bar",
        )
        self.assertEqual(
            self.normalize_with_rules(
                "rules:\n  reject_duplicate_options: false\n",
                "||example.com^$script,script",
            ),
            "||example.com^$script,script",
        )
        self.assertEqual(
            self.normalize_with_rules(
                "rules:\n  require_domain_for_rewrite: false\n",
                "||example.com^$rewrite=abp-resource:blank-js",
            ),
            "||example.com^$rewrite=abp-resource:blank-js",
        )


merge = load_script("merge.py", "merge_for_regressions")


class MergeRegressionTests(unittest.TestCase):
    def setUp(self):
        setup_merge_root(self, merge, "sources: []\n")
        self.base_config = SimpleNamespace(
            sources=(),
            minimum_success_ratio=0.8,
            fail_if_zero_sources=True,
            max_rule_length=100000,
            max_include_depth=5,
            max_download_bytes=1024 * 1024,
            max_total_download_bytes=1024 * 1024,
            max_total_sources=10,
            total_timeout_seconds=10,
            anomaly_detection={"enabled": False, "fail_on_warning": False},
            history_retention=10,
            source_quality=dict(DEFAULT_SOURCE_QUALITY),
        )
        self.empty_source_stats = {
            "root_requested": 0,
            "root_successful": 0,
            "root_failed": 0,
            "included_references": 0,
            "results": [],
            "failures": [],
            "source_limit_reached": False,
            "timed_out": False,
            "budget_exhausted": False,
        }

    def run_main(self, config):
        rules = {"||custom.example^"}
        rule_stats = {
            "input_lines": 1,
            "accepted_lines": 1,
            "rejected_lines": 0,
            "duplicate_lines": 0,
            "unique_rules": 1,
            "rejection_reasons": {},
            "per_file": [],
        }
        with patch.object(merge, "load_config", return_value=config), \
             patch.object(merge, "collect_sources", return_value=([], dict(self.empty_source_stats))), \
             patch.object(merge, "analyze_files", return_value=(rules, rule_stats)):
            return merge.main()

    def test_zero_sources_fails_when_policy_requires_sources(self):
        self.assertEqual(self.run_main(self.base_config), 1)
        self.assertFalse(merge.OUTPUT.exists())

    def test_zero_sources_allows_custom_rules_when_policy_permits(self):
        config_obj = SimpleNamespace(**{
            **self.base_config.__dict__,
            "fail_if_zero_sources": False,
        })
        self.assertEqual(self.run_main(config_obj), 0)
        self.assertIn("||custom.example^", merge.OUTPUT.read_text(encoding="utf-8"))

    def test_repeated_build_id_keeps_only_newest_report(self):
        report = {"status": "success", "build_id": "same-build", "generated_at": "2026-01-01T00:00:00+00:00"}
        merge.REPORT.write_text(json.dumps(report), encoding="utf-8")
        merge.archive_successful_report("same-build", retention=10)

        report["generated_at"] = "2026-01-01T01:00:00+00:00"
        merge.REPORT.write_text(json.dumps(report), encoding="utf-8")
        merge.archive_successful_report("same-build", retention=10)

        archived = sorted(merge.HISTORY_DIR.glob("build-same-build-*.json"))
        self.assertEqual(len(archived), 1)
        self.assertIn("2026-01-01T01", json.loads(archived[0].read_text())["generated_at"])

    def test_file_analysis_error_fails_build_without_publishing_partial_output(self):
        config_obj = SimpleNamespace(**{
            **self.base_config.__dict__,
            "fail_if_zero_sources": False,
        })
        rule_stats = {
            "input_lines": 2, "accepted_lines": 0, "rejected_lines": 2,
            "duplicate_lines": 0, "unique_rules": 0, "rejection_rate": 1.0,
            "rejection_reasons": {"read-error": 2},
            "per_file": [{
                "path": str(merge.CUSTOM_RULES), "input_lines": 2,
                "accepted_lines": 0, "rejected_lines": 2,
                "duplicate_lines": 0, "unique_rules": 0, "rejection_rate": 1.0,
                "rejection_reasons": {"read-error": 2}, "error": "simulated read failure",
            }],
        }
        with patch.object(merge, "load_config", return_value=config_obj), \
             patch.object(merge, "collect_sources", return_value=([], dict(self.empty_source_stats))), \
             patch.object(merge, "analyze_files", return_value=({"||partial.example^"}, rule_stats)):
            self.assertEqual(merge.main(), 1)

        self.assertFalse(merge.OUTPUT.exists())
        report = json.loads(merge.REPORT.read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["rules"]["rejection_reasons"], {"read-error": 2})


class SplitOptionsRegressionTests(unittest.TestCase):
    def test_single_dollar_before_trailing_slash_still_splits(self):
        # A regex rule with exactly one unescaped `$` followed by a trailing
        # slash used to be accepted as one big unvalidated regex because the
        # final `$` was excluded from the split candidates.
        self.assertEqual(
            normalize.split_options(r"/banner\d/$script"),
            (r"/banner\d/", ["script"]),
        )
        self.assertEqual(normalize.split_options("/foo$/"), ("/foo$/", []))
        self.assertEqual(
            normalize_rule(r"/banner\d/$script"),
            r"/banner\d/$script",
        )


class NetworkReasonConsistencyTests(unittest.TestCase):
    """The fast reason path must agree with the full _rejection_reason."""

    def test_reason_matches_full_rejection_explainer(self):
        # Rejected network rules spanning every reason branch of the fast
        # path; the reasons must agree with the full explainer, and the
        # normalizer itself must keep rejecting these lines.
        cases = [
            "*",                      # overbroad-pattern
            "^|^",                    # overbroad-pattern (invalid shape too)
            "||",                     # overbroad-pattern
            "foo bar",                # invalid-network-rule (whitespace, no $)
            "foo$ bar",               # invalid-option-or-network-rule (unparsed option section)
            "$script",                # invalid-option-or-network-rule (empty pattern)
            "@@$script",              # invalid-option-or-network-rule (empty @@ pattern)
            "$foobar",                # unknown-option
            "foo$script,foobar",      # unknown-option
            "foo$script=1",           # unknown-option (value option with unknown name)
            "foo$domain=",            # invalid-option-value (empty value)
            "foo$domain=a b",         # invalid-option-value
            "foo$document",           # context-invalid-option (exception-only type)
            "foo$script,~script",     # duplicate-option
            "foo$script,SCRIPT",      # duplicate-option (case-insensitive)
            "||x^$rewrite=blank-js",  # invalid-option-or-network-rule (rewrite needs domain)
            "/foo\tbar/",            # invalid-network-rule (regex payload with raw TAB)
        ]
        policy = config.load_rule_policy()
        checked = 0
        for line in cases:
            rule, reason = normalize.normalize_rule_with_reason(line, rule_policy=policy)
            self.assertIsNone(rule, msg=f"expected rejection: {line!r}")
            self.assertIsNotNone(reason, msg=f"missing reason: {line!r}")
            classification = normalize.classify(normalize.clean_line(line))
            self.assertEqual(classification.kind, "network", msg=f"case not network: {line!r}")
            checked += 1
            self.assertEqual(
                reason,
                normalize._rejection_reason(
                    normalize.clean_line(line), 100_000, policy, True, classification
                ),
                msg=f"reason mismatch for line: {line!r}",
            )
        self.assertGreater(checked, 0)


class RejectionReasonAgreementTests(unittest.TestCase):
    """rejection_reason() and the in-pipeline reason must never disagree."""

    def test_public_reason_matches_pipeline_reason_on_fuzzed_rules(self):
        import random
        rng = random.Random(0xA11CE)
        tokens = [
            "||", "@@", "a.com", "^", "$", "script", "~script", "third-party", "domain=a.com",
            "domain=bad_d", "document", "addheader=response:x-a:b", "header=x", "bogus",
            "removeparam=x", "|", "*", "/", ",", " ", "csp=default-src 'none'", "~document",
            "+js(", "##", ".ad", "#?#", ":style(", "#$#", "#?@#", "#%#",
        ]
        for _ in range(20000):
            line = "".join(rng.choice(tokens) for _ in range(rng.randrange(1, 8)))
            rule, reason = normalize.normalize_rule_with_reason(line)
            if rule is None:
                self.assertEqual(reason, normalize.rejection_reason(line), msg=repr(line))

    def test_document_with_addheader_keeps_its_real_reason(self):
        # `document` is allowed beside addheader on a blocking rule, so a rule
        # rejected for another reason must not be blamed on `document`.
        rule = "||a.com^$document,addheader=response:x-a:b,script,script"
        self.assertEqual(normalize.rejection_reason(rule), "duplicate-option")

    def test_network_text_resembling_procedural_syntax_is_not_ubo_only(self):
        # The procedural-operator gate applies to cosmetic bodies only.
        self.assertEqual(normalize.rejection_reason("||a b:style(x)^"), "invalid-network-rule")

    def test_terminal_dollar_reason_is_consistent(self):
        for line in ("||a.example^$", "||a b$"):
            with self.subTest(line=line):
                rule, reason = normalize.normalize_rule_with_reason(line)
                self.assertIsNone(rule)
                self.assertEqual(reason, normalize.rejection_reason(line))


class HeaderBlockParsingTests(unittest.TestCase):
    def _headers(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "h"
        path.write_text(text, encoding="iso-8859-1")
        return path

    def test_interim_response_block_does_not_hide_final_headers(self):
        path = self._headers(
            "HTTP/1.1 100 Continue\r\n\r\n"
            "HTTP/1.1 302 Found\r\nLocation: /next\r\nContent-Encoding: GZIP\r\n\r\n"
        )
        blocks = fetch._header_blocks(path)
        self.assertEqual(fetch._redirect_location_from(blocks), "/next")
        self.assertEqual(fetch._response_content_encodings_from(blocks), ["gzip"])

    def test_interim_location_is_not_used_when_final_response_has_none(self):
        path = self._headers(
            "HTTP/1.1 100 Continue\r\nLocation: /interim\r\n\r\n"
            "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n"
        )
        self.assertIsNone(fetch._redirect_location_from(fetch._header_blocks(path)))

    def test_missing_header_file_is_empty_not_an_error(self):
        missing = Path(tempfile.gettempdir()) / "filter-lists-no-such-headers"
        blocks = fetch._header_blocks(missing)
        self.assertIsNone(fetch._redirect_location_from(blocks))
        self.assertEqual(fetch._response_content_encodings_from(blocks), [])


class UnreadableFileRecordTests(unittest.TestCase):
    def test_unreadable_file_is_recorded_as_fully_rejected(self):
        from report import analyze_files
        missing = Path(tempfile.gettempdir()) / "filter-lists-no-such-source.txt"
        rules, stats = analyze_files([missing], max_rule_length=1000)
        self.assertEqual(rules, set())
        record = stats["per_file"][0]
        self.assertEqual(record["input_lines"], 0)
        self.assertEqual(record["rejected_lines"], 0)
        self.assertEqual(record["rejection_rate"], 1.0)
        self.assertEqual(record["rejection_reasons"], {})
        self.assertIn("error", record)
        self.assertEqual(stats["input_lines"], 0)
        self.assertEqual(stats["rejected_lines"], 0)
        self.assertEqual(stats["rejection_rate"], 0.0)
        self.assertEqual(stats["rejection_reasons"], {})

    def test_hash_error_discards_rules_and_uses_a_distinct_reason(self):
        from report import analyze_files

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.txt"
            path.write_text("||first.example^\n||second.example^\n", encoding="utf-8")
            with patch("report.sha256_file", side_effect=OSError("simulated hash failure")):
                rules, stats = analyze_files([path], max_rule_length=1000)

        self.assertEqual(rules, set())
        self.assertEqual(stats["input_lines"], 2)
        self.assertEqual(stats["accepted_lines"], 0)
        self.assertEqual(stats["rejected_lines"], 2)
        self.assertEqual(stats["rejection_reasons"], {"hash-error": 2})
        self.assertIn("simulated hash failure", stats["per_file"][0]["error"])

    def test_mid_read_error_discards_partial_rules(self):
        from report import analyze_files

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.txt"
            path.write_text("placeholder", encoding="utf-8")
            original_open = Path.open

            class FailsAfterTwoLines:
                def __enter__(self):
                    self.lines = iter(("||first.example^\n", "||second.example^\n"))
                    return self

                def __exit__(self, exc_type, exc, traceback):
                    return False

                def __iter__(self):
                    return self

                def __next__(self):
                    try:
                        return next(self.lines)
                    except StopIteration:
                        raise OSError("simulated mid-read failure") from None

            def failing_open(target, *args, **kwargs):
                if target == path:
                    return FailsAfterTwoLines()
                return original_open(target, *args, **kwargs)

            with patch.object(Path, "open", new=failing_open):
                rules, stats = analyze_files([path], max_rule_length=1000)

        self.assertEqual(rules, set())
        self.assertEqual(stats["input_lines"], 2)
        self.assertEqual(stats["accepted_lines"], 0)
        self.assertEqual(stats["rejected_lines"], 2)
        self.assertEqual(stats["rejection_reasons"], {"read-error": 2})
        record = stats["per_file"][0]
        self.assertEqual(record["accepted_lines"], 0)
        self.assertEqual(record["rejection_rate"], 1.0)
        self.assertIn("simulated mid-read failure", record["error"])


class NonAbpPassThroughRegressionTests(unittest.TestCase):
    """Disabling the hosts/HTML gates used to publish non-ABP lines verbatim."""

    def test_disabling_hosts_or_html_gate_is_a_configuration_error(self):
        for switch in ("reject_hosts_format", "reject_html_error_pages"):
            with self.subTest(switch=switch):
                setup_config_root(self, config, sources_yaml="sources: []\n",
                                  policies_yaml=f"rules:\n  {switch}: false\n")
                with self.assertRaisesRegex(ValueError, f"rules.{switch} cannot be false"):
                    config.load_config()

    def test_hosts_and_html_lines_are_never_accepted_as_rules(self):
        policy = config.load_rule_policy()
        for line, reason_expected in (
            ("0.0.0.0 ads.example.com", "hosts-format"),
            ("127.0.0.1 tracker.example", "hosts-format"),
            ("<html><body>error", "html-or-error-page"),
            ("<!doctype html><html>", "html-or-error-page"),
        ):
            with self.subTest(line=line):
                rule, reason = normalize.normalize_rule_with_reason(line, rule_policy=policy)
                self.assertIsNone(rule)
                self.assertEqual(reason, reason_expected)


if __name__ == "__main__":
    unittest.main()
