import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from _helpers import load_script, run_validate  # noqa: E402

validate = load_script("validate.py", "validate")

from config import BUILDER_VERSION, config_fingerprint, load_config, source_manifest_sha256  # noqa: E402
from normalize import normalize_rule  # noqa: E402


class ValidateSortednessTests(unittest.TestCase):
    """`filters.txt` must be sorted by the same (casefold, raw) key merge.py
    uses when writing it. Two rules that share a casefold (only case
    differs) can be in file order that satisfies a casefold-only comparison
    while still violating the real tie-break, so the check must compare the
    full sort key rather than casefold() alone."""

    def _run(self, rule_order):
        config = load_config()
        rules = {normalize_rule(r) for r in rule_order}
        self.assertEqual(len(rules), len(rule_order), "fixture rules must normalize to distinct values")
        canonical_order = sorted(rules, key=lambda x: (x.casefold(), x))
        build_id = hashlib.sha256(
            (config_fingerprint(config) + "\n" + "\n".join(canonical_order)).encode()
        ).hexdigest()
        lines = [
            "! Title: Test",
            f"! Version: v{BUILDER_VERSION}-{build_id[:12]}",
            f"! Build-ID: {build_id}",
            f"! Source manifest SHA-256: {source_manifest_sha256(config)}",
            f"! Total rules: {len(rules)}",
            "!",
            *rule_order,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return run_validate(validate, path)

    def test_tie_break_violation_within_same_casefold_is_flagged(self):
        # Correct order per merge.py's (casefold, x) key is ["||A-rule.example^", "||a-rule.example^"]
        # (uppercase sorts first). Writing them the other way around only
        # differs in the tie-break, so a casefold()-only comparison would
        # miss it.
        exit_code, output = self._run(["||a-rule.example^", "||A-rule.example^"])
        self.assertIn("[UNSORTED]", output)
        self.assertEqual(exit_code, 1)

    def test_correct_tie_break_order_is_accepted(self):
        exit_code, output = self._run(["||A-rule.example^", "||a-rule.example^"])
        self.assertNotIn("[UNSORTED]", output)
        self.assertEqual(exit_code, 0)


class ValidateReadFailureTests(unittest.TestCase):
    def test_unreadable_filter_file_is_reported_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_text("! minimally populated fixture\n", encoding="utf-8")
            original_open = Path.open

            def fail_target_open(candidate, *args, **kwargs):
                if candidate == path:
                    raise OSError("simulated permission error")
                return original_open(candidate, *args, **kwargs)

            with patch.object(Path, "open", new=fail_target_open):
                exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertIn("[IO] could not read filter file: simulated permission error", output)
        self.assertNotIn("Traceback", output)

    def test_unreadable_build_input_is_reported_without_traceback(self):
        config = load_config()
        build_id = "a" * 64
        lines = [
            "! Title: Test",
            f"! Version: v{BUILDER_VERSION}-{build_id[:12]}",
            f"! Build-ID: {build_id}",
            f"! Source manifest SHA-256: {source_manifest_sha256(config)}",
            "! Total rules: 1",
            "!",
            "||read-error.example^",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with patch.object(
                validate,
                "config_fingerprint",
                side_effect=OSError("simulated configuration read error"),
            ):
                exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertIn("[IO] could not read build inputs: simulated configuration read error", output)
        self.assertNotIn("Traceback", output)


class ValidateMetadataHeaderTests(unittest.TestCase):
    """Each required metadata header may appear at most once."""

    def _write(self, extra_headers):
        config = load_config()
        rule = "||dup-header.example^"
        build_id = hashlib.sha256(
            (config_fingerprint(config) + "\n" + normalize_rule(rule)).encode()
        ).hexdigest()
        lines = [
            "! Title: Test",
            f"! Version: v{BUILDER_VERSION}-{build_id[:12]}",
            f"! Build-ID: {build_id}",
            *extra_headers,
            f"! Source manifest SHA-256: {source_manifest_sha256(config)}",
            "! Total rules: 1",
            "!",
            rule,
        ]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "filters.txt"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_duplicate_total_rules_header_is_rejected(self):
        exit_code, output = run_validate(validate, self._write(["! Total rules: 1"]))
        self.assertIn("[METADATA]", output)
        self.assertEqual(exit_code, 1)

    def test_duplicate_build_id_header_is_rejected(self):
        config = load_config()
        build_id = hashlib.sha256(
            (config_fingerprint(config) + "\n" + normalize_rule("||dup-header.example^")).encode()
        ).hexdigest()
        exit_code, output = run_validate(validate, self._write([f"! Build-ID: {build_id}"]))
        self.assertIn("[METADATA]", output)
        self.assertEqual(exit_code, 1)

    def test_duplicate_source_manifest_header_is_rejected(self):
        config = load_config()
        exit_code, output = run_validate(
            validate,
            self._write([f"! Source manifest SHA-256: {source_manifest_sha256(config)}"]),
        )
        self.assertIn("[METADATA]", output)
        self.assertEqual(exit_code, 1)


class ValidateOversizedMetadataTests(unittest.TestCase):
    def test_oversized_total_count_is_reported_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_text("! Total rules: " + "9" * 5000 + "\n", encoding="utf-8")
            exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertIn("[COUNT] declared", output)
        self.assertIn("5000 digits", output)
        self.assertNotIn("Traceback", output)

    def test_leading_zero_count_keeps_existing_decimal_semantics(self):
        config = load_config()
        rule = "||leading-zero-count.example^"
        build_id = hashlib.sha256(
            (config_fingerprint(config) + "\n" + normalize_rule(rule)).encode()
        ).hexdigest()
        lines = [
            "! Title: Test",
            f"! Version: v{BUILDER_VERSION}-{build_id[:12]}",
            f"! Build-ID: {build_id}",
            f"! Source manifest SHA-256: {source_manifest_sha256(config)}",
            "! Total rules: 0001",
            "!",
            rule,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 0, output)


class ValidateErrorOutputLimitTests(unittest.TestCase):
    def test_large_error_sets_keep_first_100_messages_but_count_every_error(self):
        config = load_config()
        rule = "||duplicate-output-limit.example^"
        build_id = hashlib.sha256(
            (config_fingerprint(config) + "\n" + normalize_rule(rule)).encode()
        ).hexdigest()
        lines = [
            "! Title: Error output limit fixture",
            f"! Version: v{BUILDER_VERSION}-{build_id[:12]}",
            f"! Build-ID: {build_id}",
            f"! Source manifest SHA-256: {source_manifest_sha256(config)}",
            "! Total rules: 1",
            "!",
            *([rule] * 150),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertEqual(output.count("[DUPLICATE]"), 100)
        self.assertIn("Errors:         149", output)
        self.assertNotIn("Traceback", output)


class ValidateDirectiveTests(unittest.TestCase):
    def test_known_list_directives_are_rejected_from_generated_output(self):
        config = load_config()
        rule = "||directive-output.example^"
        build_id = hashlib.sha256(
            (config_fingerprint(config) + "\n" + normalize_rule(rule)).encode()
        ).hexdigest()
        directives = [
            "!#include https://example.invalid/extra.txt",
            "!#if adblock",
            "!#else",
            "!#endif",
            "!#safari",
            "!#end",
        ]
        lines = [
            "! Title: Test",
            f"! Version: v{BUILDER_VERSION}-{build_id[:12]}",
            f"! Build-ID: {build_id}",
            f"! Source manifest SHA-256: {source_manifest_sha256(config)}",
            "! Total rules: 1",
            "!",
            *directives,
            rule,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertEqual(output.count("[DIRECTIVE]"), len(directives), output)
        self.assertNotIn("Traceback", output)



class ValidateIndentedCommentTests(unittest.TestCase):
    """Only unindented `!` lines are headers/comments; indented ones must be checked."""

    def test_indented_comment_like_line_is_reported_not_skipped(self):
        config = load_config()
        rule = "||indent-check.example^"
        build_id = hashlib.sha256(
            (config_fingerprint(config) + "\n" + normalize_rule(rule)).encode()
        ).hexdigest()
        lines = [
            "! Title: Test",
            f"! Version: v{BUILDER_VERSION}-{build_id[:12]}",
            f"! Build-ID: {build_id}",
            f"! Source manifest SHA-256: {source_manifest_sha256(config)}",
            "! Total rules: 1",
            "!",
            "  ! indented comment that must not be skipped",
            rule,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            exit_code, output = run_validate(validate, path)
        self.assertEqual(exit_code, 1)
        self.assertIn("[INVALID] line 7", output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
