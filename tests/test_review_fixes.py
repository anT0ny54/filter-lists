"""Regression tests for the 2026-12-02 code-review fixes.

Each class pins one defect that was reproduced against the previous code:
a misattributed rejection reason, DNS and redirect errors escaping the
fetcher's return contract, and the outcome history being parsed twice per
build.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fetch  # noqa: E402
import health  # noqa: E402
import report  # noqa: E402
from normalize import ENGINE_ONLY_SEPARATORS, normalize_rule_with_reason, rejection_reason  # noqa: E402

URL = "https://example.test/list.txt"


class EngineSeparatorReasonTests(unittest.TestCase):
    """The reason is judged by the leftmost separator, never a substring."""

    def test_engine_only_separator_set_is_exactly_the_adguard_forms(self):
        self.assertEqual(ENGINE_ONLY_SEPARATORS, frozenset({"#%#", "#@%#", "#$?#", "#@$?#"}))

    def test_marker_text_inside_a_selector_body_is_not_engine_specific(self):
        for rule in (
            'example.com##div[data-x="#%#"] {',
            'example.com##div[data-x="#$?#"] {',
            'example.com##div[data-x="#@%#"] {',
        ):
            with self.subTest(rule=rule):
                self.assertEqual(rejection_reason(rule), "invalid-cosmetic-rule")
                rule_out, reason = normalize_rule_with_reason(rule)
                self.assertIsNone(rule_out)
                self.assertEqual(reason, "invalid-cosmetic-rule")

    def test_real_engine_specific_rules_keep_their_reason(self):
        for rule in (
            'example.com#%#//scriptlet("x")',
            'example.com#@%#//scriptlet("x")',
            "example.com#$?#body{a:b}",
            "example.com#@$?#body{a:b}",
        ):
            with self.subTest(rule=rule):
                self.assertEqual(rejection_reason(rule), "engine-specific-syntax")


class DnsResolutionErrorTests(unittest.TestCase):
    """Unexpected resolver ValueErrors are normal fetch failures, not crashes."""

    URL = "https://example.com/list.txt"

    def test_resolver_value_error_is_a_resolution_failure(self):
        with mock.patch.object(fetch.socket, "getaddrinfo", side_effect=ValueError("bad resolver input")):
            address, reason = fetch._public_address_for_url(self.URL)
        self.assertIsNone(address)
        self.assertTrue(reason.startswith("dns-resolution-failed"), reason)

    def test_resolver_value_error_is_a_resolution_failure_with_a_pin_cache(self):
        token = fetch._ACTIVE_ADDRESS_PIN_CACHE.set(fetch._AddressPinCache())
        try:
            with mock.patch.object(fetch.socket, "getaddrinfo", side_effect=ValueError("bad resolver input")):
                address, reason = fetch._public_address_for_url(self.URL)
        finally:
            fetch._ACTIVE_ADDRESS_PIN_CACHE.reset(token)
        self.assertIsNone(address)
        self.assertTrue(reason.startswith("dns-resolution-failed"), reason)

    def test_download_returns_the_resolution_failure_instead_of_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            with mock.patch.object(fetch, "_curl_stream_size_limit_status", return_value=(True, "")), \
                 mock.patch.object(fetch.socket, "getaddrinfo", side_effect=ValueError("bad resolver input")), \
                 mock.patch.object(fetch.subprocess, "run") as run:
                ok, reason, transferred = fetch.download(self.URL, output, 10, 1024)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("dns-resolution-failed"), reason)
        self.assertEqual(transferred, 0)
        run.assert_not_called()
        self.assertFalse(output.exists())


class MalformedRedirectTests(unittest.TestCase):
    def test_unparseable_location_is_a_clean_redirect_failure(self):
        calls = []
        headers_text = "HTTP/1.1 302 Found\r\nLocation: http://[bad/x\r\n\r\n"

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")

            def fake_run(command, **_kwargs):
                calls.append(command)
                headers.write_text(headers_text, encoding="iso-8859-1")
                return type("Proc", (), {"returncode": 0, "stdout": "302 0", "stderr": ""})()

            with mock.patch.object(fetch, "_curl_stream_size_limit_status", return_value=(True, "")), \
                 mock.patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                 mock.patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, transferred = fetch.download(URL, output, 10, 1024)

        self.assertFalse(ok)
        self.assertEqual(reason, "redirect-invalid-url")
        self.assertEqual(transferred, 0)
        self.assertEqual(len(calls), 1, "no second request may be made for a bad Location")


class HtmlProbePrecedenceTests(unittest.TestCase):
    """The HTML check now lives only in the probe; its behaviour must not change."""

    def _check(self, data: bytes, reject: bool):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "list.txt"
            path.write_bytes(data)
            return fetch.validate_download(path, 1 << 20, reject_html_error_pages=reject)

    def test_html_page_is_rejected_when_the_gate_is_on(self):
        body = b"<!doctype html><html><body>error</body></html>\n" + b"||a.example^\n" * 20
        self.assertEqual(self._check(body, True), (False, "html-or-error-page"))

    def test_html_page_is_accepted_when_the_gate_is_off(self):
        body = b"<!doctype html><html><body>error</body></html>\n" + b"||a.example^\n" * 20
        self.assertEqual(self._check(body, False), (True, ""))

    def test_html_marker_at_the_very_start_of_the_sample_is_found(self):
        body = b"<html><head></head></html>\n||a.example^\n"
        self.assertEqual(self._check(body, True), (False, "html-or-error-page"))


class SingleOutcomeLoadTests(unittest.TestCase):
    """write_report reads the outcome history once and extends it once."""

    def _write(self, root, outcomes_path, history_dir):
        return report.write_report(
            root / "latest.json",
            source_stats={"root_requested": 1, "root_successful": 1, "results": [
                {"url": URL, "status": "ok", "depth": 0, "path": "p", "bytes": 20}]},
            rule_stats={"unique_rules": 1},
            elapsed_seconds=0.1,
            source_urls=[URL],
            build_id="a" * 64,
            history_dir=history_dir,
            outcomes_path=outcomes_path,
        )

    def test_write_report_loads_outcomes_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outcomes = root / "source-outcomes.json"
            with mock.patch.object(report, "load_outcomes", wraps=report.load_outcomes) as loader:
                self._write(root, outcomes, root / "history")
            self.assertEqual(loader.call_count, 1)

    def test_write_report_preserves_and_warns_on_unsupported_outcome_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outcomes = root / "source-outcomes.json"
            unsupported = {
                "schema": 2,
                "runs": [{"generated_at": "future", "status": "success", "build_id": "future", "outcomes": {}}],
                "future_data": {"keep": True},
            }
            outcomes.write_text(json.dumps(unsupported), encoding="utf-8")

            with mock.patch("builtins.print") as printer:
                self._write(root, outcomes, root / "history")

            self.assertEqual(json.loads(outcomes.read_text(encoding="utf-8")), unsupported)
            printer.assert_called_once()
            self.assertIn("unsupported source-outcomes schema", printer.call_args.args[0])

    def test_write_report_still_records_exactly_one_new_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outcomes = root / "source-outcomes.json"
            self._write(root, outcomes, root / "history")
            first = json.loads(outcomes.read_text(encoding="utf-8"))["runs"]
            self._write(root, outcomes, root / "history")
            second = json.loads(outcomes.read_text(encoding="utf-8"))["runs"]
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1, "same UTC day is compacted to one entry")
        self.assertEqual(second[0]["outcomes"], {URL: True})

    def test_preloaded_runs_are_not_mutated_and_match_a_fresh_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outcomes = root / "source-outcomes.json"
            health.record_outcomes(
                outcomes, history_dir=None, generated_at="2026-10-01T00:00:00+00:00",
                status="failed", build_id="b", results=[{"url": URL, "status": "failed"}],
            )
            preloaded = health.load_outcomes(outcomes, None)
            snapshot = json.loads(json.dumps(preloaded))
            with_preload = health.build_source_reputation(
                root / "history", [{"url": URL, "status": "ok"}],
                generated_at="2026-10-02T00:00:00+00:00", runs=preloaded,
            )
            self.assertEqual(preloaded, snapshot, "build_source_reputation must not mutate runs")
            fresh = health.build_source_reputation(
                root / "history", [{"url": URL, "status": "ok"}],
                generated_at="2026-10-02T00:00:00+00:00", outcomes_path=outcomes,
            )
        self.assertEqual(with_preload, fresh)

    def test_record_outcomes_with_preloaded_runs_does_not_mutate_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            outcomes = Path(tmp) / "source-outcomes.json"
            preloaded = [{"generated_at": "2026-10-01T00:00:00+00:00", "status": "success",
                          "build_id": "old", "outcomes": {URL: True}}]
            snapshot = json.loads(json.dumps(preloaded))
            health.record_outcomes(
                outcomes, history_dir=None, generated_at="2026-10-02T00:00:00+00:00",
                status="success", build_id="new", results=[{"url": URL, "status": "ok"}],
                runs=preloaded,
            )
            written = json.loads(outcomes.read_text(encoding="utf-8"))["runs"]
        self.assertEqual(preloaded, snapshot)
        self.assertEqual([run["build_id"] for run in written], ["old", "new"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
