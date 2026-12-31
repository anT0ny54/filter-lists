"""Tests for v7.6.0: source-quality gates and failed-run source outcomes."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _helpers import load_script, setup_merge_root
import health
import config
from health import _compact_daily_runs, build_source_reputation, load_outcomes, record_outcomes, set_outcome_status
from report import evaluate_source_quality, write_report

URL = "https://example.test/a"


def result(url="https://example.test/list", lines=1000, accepted=100, **reasons):
    return {"url": url, "status": "ok", "input_lines": lines, "accepted_lines": accepted,
            "rejection_reasons": reasons}


class SourceQualityTests(unittest.TestCase):
    def test_annoyances_like_feed_is_critical(self):
        out = evaluate_source_quality([result(lines=2743, accepted=1, comment=13, **{"unknown-option": 2712})], None)
        self.assertEqual(out["critical_count"], 1)
        self.assertFalse(out["enforced_failure"])  # advisory by default

    def test_comments_do_not_count_as_rejections(self):
        out = evaluate_source_quality([result(lines=1000, accepted=500, comment=500)], None)
        self.assertEqual(out["count"], 0)

    def test_warning_band_and_min_lines(self):
        self.assertEqual(evaluate_source_quality([result(accepted=650)], None)["warning_count"], 1)
        self.assertEqual(evaluate_source_quality([result(lines=50, accepted=0)], None)["count"], 0)

    def test_fail_on_critical_enforces(self):
        out = evaluate_source_quality([result(accepted=10)], {"fail_on_critical": True})
        self.assertTrue(out["enforced_failure"])

    def test_disabled(self):
        self.assertEqual(evaluate_source_quality([result(accepted=0)], {"enabled": False})["count"], 0)

    def test_policy_validation(self):
        base = config._load_policy
        try:
            config._load_policy = lambda: {"source_quality": {"warn_rejection_rate": 0.9, "critical_rejection_rate": 0.5}}
            with self.assertRaises(ValueError):
                config.load_config()
            config._load_policy = lambda: {"source_quality": {"warn_rate": 0.1}}
            with self.assertRaises(ValueError):
                config.load_config()
        finally:
            config._load_policy = base

    def test_shipped_policy_loads_quality_section(self):
        self.assertTrue(config.load_config().source_quality["enabled"])


class OutcomeHistoryTests(unittest.TestCase):
    def _record(self, root, when, ok, status="success"):
        record_outcomes(root / "source-outcomes.json", history_dir=root / "history", generated_at=when,
                        status=status, build_id="b", results=[{"url": URL, "status": "ok" if ok else "failed"}])


    def test_malformed_outcome_container_bootstraps_from_valid_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "history"
            history.mkdir()
            (history / "legacy.json").write_text(json.dumps({
                "status": "success",
                "generated_at": "2026-10-01T00:00:00+00:00",
                "build_id": "legacy",
                "sources": "not-an-object",
            }), encoding="utf-8")
            path = root / "source-outcomes.json"
            path.write_text(json.dumps({"schema": 1, "runs": 42}), encoding="utf-8")

            loaded = load_outcomes(path, history)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["build_id"], "legacy")
            self.assertEqual(loaded[0]["outcomes"], {})
            self.assertFalse(set_outcome_status(path, "2026-10-01T00:00:00+00:00", "failed"))

    def test_unsupported_outcome_schema_bootstraps_history_and_is_not_mutated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "history"
            history.mkdir()
            (history / "legacy.json").write_text(json.dumps({
                "status": "success",
                "generated_at": "2026-10-01T00:00:00+00:00",
                "build_id": "legacy",
                "sources": {"results": [{"url": URL, "status": "ok"}]},
            }), encoding="utf-8")
            path = root / "source-outcomes.json"
            unsupported = {
                "schema": 2,
                "runs": [{
                    "generated_at": "2026-10-02T00:00:00+00:00",
                    "status": "success",
                    "build_id": "future",
                    "outcomes": {URL: True},
                }],
            }
            path.write_text(json.dumps(unsupported), encoding="utf-8")

            loaded = load_outcomes(path, history)
            self.assertEqual([run["build_id"] for run in loaded], ["legacy"])
            recorded = record_outcomes(
                path,
                history_dir=history,
                generated_at="2026-10-03T00:00:00+00:00",
                status="success",
                build_id="current",
                results=[{"url": URL, "status": "ok"}],
            )
            self.assertFalse(recorded)
            self.assertFalse(set_outcome_status(path, "2026-10-02T00:00:00+00:00", "failed"))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), unsupported)

    def test_malformed_outcome_values_are_ignored_not_coerced_to_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "source-outcomes.json"
            valid_other = "https://example.test/valid"
            path.write_text(json.dumps({"schema": 1, "runs": [
                {"generated_at": "2026-10-01T00:00:00+00:00", "status": "success",
                 "build_id": "a", "outcomes": {URL: "false", valid_other: True, "": False}},
                {"generated_at": "2026-10-02T00:00:00+00:00", "status": "failed",
                 "build_id": "b", "outcomes": {URL: False}},
            ]}), encoding="utf-8")

            loaded = load_outcomes(path, None)
            self.assertEqual(loaded[0]["outcomes"], {valid_other: True})
            self.assertEqual(loaded[1]["outcomes"], {URL: False})
            reputation = build_source_reputation(
                root / "history", [{"url": URL, "status": "ok"}],
                generated_at="2026-10-03T00:00:00+00:00", runs=loaded,
            )[URL]
            self.assertEqual(
                (reputation["observations"], reputation["successes"], reputation["failures"]),
                (2, 1, 1),
            )

    def test_outcome_cleanup_failure_does_not_mask_original_persistence_error(self):
        original_unlink = Path.unlink

        def failing_cleanup(path, *args, **kwargs):
            if path.name.startswith("outcomes.") and path.suffix == ".tmp":
                raise OSError("simulated cleanup failure")
            return original_unlink(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "source-outcomes.json"
            with patch.object(health.os, "replace", side_effect=OSError("original replace failure")), \
                 patch.object(Path, "unlink", new=failing_cleanup):
                with self.assertRaisesRegex(OSError, "original replace failure"):
                    record_outcomes(
                        path, history_dir=None, generated_at="2026-10-01T00:00:00+00:00",
                        status="success", build_id="b", results=[{"url": URL, "status": "ok"}],
                    )

            # Exercise the status-update writer too; it shares the same cleanup
            # helper and must preserve its original replace exception.
            path.write_text(json.dumps({"schema": 1, "runs": [{
                "generated_at": "2026-10-01T00:00:00+00:00", "status": "success",
                "build_id": "b", "outcomes": {URL: True},
            }]}), encoding="utf-8")
            with patch.object(health.os, "replace", side_effect=OSError("status replace failure")), \
                 patch.object(Path, "unlink", new=failing_cleanup):
                with self.assertRaisesRegex(OSError, "status replace failure"):
                    set_outcome_status(path, "2026-10-01T00:00:00+00:00", "failed")

    def test_failed_runs_persist_and_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for day in ("01", "02", "03"):
                self._record(root, f"2026-10-{day}T00:00:00+00:00", False, "failed")
            rep = build_source_reputation(root / "history", [{"url": URL, "status": "ok"}],
                                          generated_at="2026-10-04T00:00:00+00:00")[URL]
            self.assertEqual((rep["observations"], rep["failures"], rep["consecutive_failures"]), (4, 3, 0))

    def test_same_day_reruns_are_one_observation_and_failure_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._record(root, "2026-10-01T01:00:00+00:00", True)
            self._record(root, "2026-10-01T02:00:00+00:00", True)
            self._record(root, "2026-10-02T01:00:00+00:00", False, "failed")
            self._record(root, "2026-10-02T02:00:00+00:00", True)
            rep = build_source_reputation(root / "history", [], generated_at="2026-10-03T00:00:00+00:00")[URL]
            self.assertEqual((rep["observations"], rep["failures"]), (2, 1))

    def test_bootstrap_from_successful_history_when_no_outcomes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / "history").mkdir()
            (root / "history" / "x.json").write_text(json.dumps({
                "status": "success", "generated_at": "2026-10-01T00:00:00+00:00",
                "sources": {"results": [{"url": URL, "status": "ok"}]}}))
            self.assertEqual(len(load_outcomes(root / "source-outcomes.json", root / "history")), 1)
            self._record(root, "2026-10-02T00:00:00+00:00", False, "failed")
            self.assertEqual(len(load_outcomes(root / "source-outcomes.json", root / "history")), 2)

    def test_malformed_timestamps_remain_separate_reputation_observations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "source-outcomes.json").write_text(json.dumps({"schema": 1, "runs": [
                {"generated_at": "", "status": "failed", "build_id": "a", "outcomes": {URL: False}},
                {"generated_at": "not-a-date", "status": "success", "build_id": "b", "outcomes": {URL: True}},
            ]}))
            rep = build_source_reputation(
                root / "history", [{"url": URL, "status": "ok"}],
                generated_at="2026-10-04T00:00:00+00:00",
            )[URL]
        self.assertEqual((rep["observations"], rep["successes"], rep["failures"]), (3, 2, 1))

    def test_daily_compaction_keeps_invalid_dates_separate(self):
        runs = [
            {"generated_at": "2026-99-99T00:00:00+00:00", "outcomes": {URL: False}},
            {"generated_at": "not-a-date", "outcomes": {URL: True}},
            {"generated_at": "2026-10-01T01:00:00+00:00", "outcomes": {URL: False}},
            {"generated_at": "2026-10-01T02:00:00+00:00", "outcomes": {URL: True}},
        ]
        compacted = _compact_daily_runs(runs)
        self.assertEqual(len(compacted), 3)
        self.assertEqual([run["generated_at"] for run in compacted].count("2026-99-99T00:00:00+00:00"), 1)
        self.assertEqual([run["generated_at"] for run in compacted].count("not-a-date"), 1)

    def test_extreme_iso_offsets_that_overflow_utc_are_retained_as_undated(self):
        # These are parseable ISO datetimes but converting to UTC would go
        # outside Python's supported year range. They must not crash sorting.
        runs = [
            {"generated_at": "0001-01-01T00:00:00+23:59", "outcomes": {URL: False}},
            {"generated_at": "9999-12-31T23:59:59-23:59", "outcomes": {URL: True}},
            {"generated_at": "2026-10-20T00:15:00+00:00", "outcomes": {URL: True}},
        ]
        compacted = _compact_daily_runs(runs)
        self.assertEqual(len(compacted), 3)
        self.assertEqual({run["generated_at"] for run in compacted}, {run["generated_at"] for run in runs})

    def test_daily_compaction_orders_different_offsets_by_utc_instant(self):
        # 02:00 +02:00 is 00:00 UTC, earlier than 00:15 UTC despite its
        # lexicographically later timestamp. Keep the newest run identity,
        # while combining outcomes conservatively so the failure is retained.
        runs = [
            {"generated_at": "2026-10-20T02:00:00+02:00", "status": "old-instant-failure",
             "build_id": "earlier", "outcomes": {URL: False}},
            {"generated_at": "2026-10-20T00:15:00+00:00", "status": "newer-instant-success",
             "build_id": "later", "outcomes": {URL: True}},
        ]
        compacted = _compact_daily_runs(runs)
        self.assertEqual(len(compacted), 1)
        self.assertEqual(compacted[0]["generated_at"], "2026-10-20T00:15:00+00:00")
        self.assertEqual(compacted[0]["build_id"], "later")
        self.assertEqual(compacted[0]["status"], "newer-instant-success")
        self.assertEqual(compacted[0]["outcomes"], {URL: False})

    def test_recording_compacts_legacy_same_day_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source-outcomes.json"
            path.write_text(json.dumps({"schema": 1, "runs": [
                {"generated_at": "2026-10-01T01:00:00+00:00", "status": "success", "build_id": "a",
                 "outcomes": {URL: True, "https://example.test/old": False}},
                {"generated_at": "2026-10-01T02:00:00+00:00", "status": "failed", "build_id": "b",
                 "outcomes": {URL: False, "https://example.test/new": True}},
                {"generated_at": "2026-10-02T01:00:00+00:00", "status": "success", "build_id": "c",
                 "outcomes": {URL: True}},
            ]}))
            record_outcomes(path, history_dir=None, generated_at="2026-10-03T00:00:00+00:00",
                            status="success", build_id="d", results=[{"url": URL, "status": "ok"}])
            runs = json.loads(path.read_text())["runs"]
            self.assertEqual([r["generated_at"][:10] for r in runs], ["2026-10-01", "2026-10-02", "2026-10-03"])
            self.assertEqual(runs[0]["build_id"], "b")  # newest identity for the day
            self.assertEqual(runs[0]["status"], "failed")
            self.assertEqual(runs[0]["outcomes"], {
                URL: False, "https://example.test/old": False, "https://example.test/new": True})

    def test_outcome_history_is_bounded_to_120_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source-outcomes.json"
            from datetime import datetime, timedelta, timezone
            start = datetime(2026, 1, 1, tzinfo=timezone.utc)
            for offset in range(125):
                when = (start + timedelta(days=offset)).isoformat()
                record_outcomes(path, history_dir=None, generated_at=when,
                                status="success", build_id=str(offset), results=[{"url": URL, "status": "ok"}])
            runs = json.loads(path.read_text())["runs"]
            self.assertEqual(len(runs), 120)
            self.assertEqual(runs[0]["generated_at"][:10], "2026-01-06")
            self.assertEqual(runs[-1]["generated_at"][:10], "2026-05-05")

    def test_failed_report_records_outcomes_but_not_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_report(root / "latest.json", source_stats={"root_requested": 1, "root_successful": 0, "results": [
                {"url": URL, "status": "failed", "depth": 0, "path": None, "bytes": 0, "reason": "timeout"}]},
                rule_stats={"unique_rules": 0}, elapsed_seconds=0.1, source_urls=[URL], build_id="a" * 64,
                status="failed")
            runs = json.loads((root / "source-outcomes.json").read_text())["runs"]
            self.assertEqual(runs[0]["outcomes"], {URL: False})
            self.assertEqual(runs[0]["status"], "failed")
            self.assertFalse((root / "history").exists())


class EnforcedRejectionStatusTests(unittest.TestCase):
    """A build rejected by policy after write_report must be 'failed' everywhere."""

    def test_set_outcome_status_only_changes_matching_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source-outcomes.json"
            for when in ("2026-10-01T00:00:00+00:00", "2026-10-02T00:00:00+00:00"):
                record_outcomes(path, history_dir=None, generated_at=when, status="success",
                                build_id="b", results=[{"url": URL, "status": "ok"}])
            self.assertTrue(set_outcome_status(path, "2026-10-02T00:00:00+00:00", "failed"))
            runs = json.loads(path.read_text())["runs"]
            self.assertEqual([r["status"] for r in runs], ["success", "failed"])
            self.assertEqual(runs[1]["outcomes"], {URL: True})  # per-source data untouched
            self.assertFalse(set_outcome_status(path, "2026-10-02T00:00:00+00:00", "failed"))

    def _run_rejected(self, **overrides):
        from types import SimpleNamespace
        merge = load_script("merge.py", "merge_v760_rejected")
        root = setup_merge_root(self, merge, "version: 1\nsources: []\n")
        src = SimpleNamespace(name="s", url=URL, category="t", priority=1, required=False, enabled=True, trusted_abp_features=False)
        cfg = SimpleNamespace(sources=(src,), minimum_success_ratio=0.8, fail_if_zero_sources=True, max_rule_length=100000,
                                 max_include_depth=5, max_download_bytes=1 << 20, max_total_download_bytes=1 << 20,
                                 max_total_sources=10, total_timeout_seconds=10, history_retention=10,
                                 anomaly_detection={"enabled": False, "fail_on_warning": False}, **overrides)
        stats = {"root_requested": 1, "root_successful": 1, "root_failed": 0, "included_requested": 0, "included_references": 0,
                 "results": [{"url": URL, "depth": 0, "status": "ok", "bytes": 10, "path": "/f.txt", "sha256": "a" * 64}], "failures": [],
                 "source_limit_reached": False, "timed_out": False, "budget_exhausted": False}
        rule_stats = {"input_lines": 1000, "accepted_lines": 1, "rejected_lines": 999, "duplicate_lines": 0, "unique_rules": 1,
                      "rejection_reasons": {}, "per_file": [{"path": "/f.txt", "input_lines": 1000, "accepted_lines": 1,
                      "rejected_lines": 999, "duplicate_lines": 0, "unique_rules": 1, "rejection_rate": 0.999,
                      "rejection_reasons": {"unknown-option": 999}, "sha256": "a" * 64}]}
        with patch.object(merge, "load_config", return_value=cfg), \
             patch.object(merge, "collect_sources", return_value=([], stats)), \
             patch.object(merge, "analyze_files", return_value=({"||custom.example^"}, rule_stats)), \
             patch.object(merge.shutil, "which", return_value="/usr/bin/curl"):
            code = merge.main()
        report = json.loads(merge.REPORT.read_text())
        runs = json.loads((root / "reports" / "source-outcomes.json").read_text())["runs"]
        return code, report, runs, merge

    def test_source_quality_rejection_marks_report_and_outcomes_failed(self):
        # Critical quality finding + fail_on_critical => build rejected after write_report.
        code, report, runs, merge = self._run_rejected(source_quality={
            "enabled": True, "min_lines": 1, "warn_rejection_rate": 0.3,
            "critical_rejection_rate": 0.9, "fail_on_critical": True})
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "failed")
        self.assertFalse(merge.OUTPUT.exists())
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], report["status"])
        self.assertEqual(runs[0]["generated_at"], report["generated_at"])
        self.assertEqual(runs[0]["outcomes"], {URL: True})

    def test_accepted_build_keeps_success_in_both(self):
        code, report, runs, _ = self._run_rejected(source_quality={
            "enabled": True, "min_lines": 1, "warn_rejection_rate": 0.3,
            "critical_rejection_rate": 0.9, "fail_on_critical": False})
        self.assertEqual(code, 0)
        self.assertEqual((report["status"], runs[0]["status"]), ("success", "success"))


if __name__ == "__main__":
    unittest.main()
