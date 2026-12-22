import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from _helpers import load_script, run_validate, signed_list_lines  # noqa: E402

validate = load_script("validate.py", "validate")


def _write_lines(directory, lines):
    path = Path(directory) / "filters.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class ValidateSortednessTests(unittest.TestCase):
    """`filters.txt` must be sorted by the same (casefold, raw) key merge.py
    uses when writing it. Two rules that share a casefold (only case
    differs) can be in file order that satisfies a casefold-only comparison
    while still violating the real tie-break, so the check must compare the
    full sort key rather than casefold() alone."""

    def _run(self, rule_order):
        from normalize import normalize_rule

        self.assertEqual(len({normalize_rule(r) for r in rule_order}), len(rule_order),
                         "fixture rules must normalize to distinct values")
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_lines(tmp, signed_list_lines(rule_order))
            return run_validate(validate, path)

    def test_tie_break_violation_within_same_casefold_is_flagged(self):
        # Correct order per merge.py's (casefold, x) key is ["||A-rule.example^", "||a-rule.example^"]
        # (uppercase sorts first). Writing them the other way around only
        # differs in the tie-break, so a casefold()-only comparison would miss it.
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
            path = _write_lines(tmp, ["! minimally populated fixture"])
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
        lines = signed_list_lines(["||read-error.example^"], build_id="a" * 64)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_lines(tmp, lines)
            with patch.object(validate, "config_fingerprint",
                              side_effect=OSError("simulated configuration read error")):
                exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertIn("[IO] could not read build inputs: simulated configuration read error", output)
        self.assertNotIn("Traceback", output)


class ValidateMetadataHeaderTests(unittest.TestCase):
    """Each required metadata header may appear at most once."""

    RULE = "||dup-header.example^"

    def _run(self, extra_headers):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_lines(tmp, signed_list_lines([self.RULE], extra_headers=extra_headers))
            return run_validate(validate, path)

    def test_duplicate_total_rules_header_is_rejected(self):
        exit_code, output = self._run(["! Total rules: 1"])
        self.assertIn("[METADATA]", output)
        self.assertEqual(exit_code, 1)

    def test_duplicate_build_id_header_is_rejected(self):
        build_id = signed_list_lines([self.RULE])[2].split(": ", 1)[1]
        exit_code, output = self._run([f"! Build-ID: {build_id}"])
        self.assertIn("[METADATA]", output)
        self.assertEqual(exit_code, 1)

    def test_duplicate_source_manifest_header_is_rejected(self):
        manifest = signed_list_lines([self.RULE])[3].split(": ", 1)[1]
        exit_code, output = self._run([f"! Source manifest SHA-256: {manifest}"])
        self.assertIn("[METADATA]", output)
        self.assertEqual(exit_code, 1)


class ValidateOversizedMetadataTests(unittest.TestCase):
    def test_oversized_total_count_is_reported_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_lines(tmp, ["! Total rules: " + "9" * 5000])
            exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertIn("[COUNT] declared", output)
        self.assertIn("5000 digits", output)
        self.assertNotIn("Traceback", output)

    def test_leading_zero_count_keeps_existing_decimal_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_lines(tmp, signed_list_lines(["||leading-zero-count.example^"], total="0001"))
            exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 0, output)


class ValidateErrorOutputLimitTests(unittest.TestCase):
    def test_large_error_sets_keep_first_100_messages_but_count_every_error(self):
        rule = "||duplicate-output-limit.example^"
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_lines(tmp, signed_list_lines([rule] * 150, total=1))
            exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertEqual(output.count("[DUPLICATE]"), 100)
        self.assertIn("Errors:         149", output)
        self.assertNotIn("Traceback", output)


class ValidateDirectiveTests(unittest.TestCase):
    def test_known_list_directives_are_rejected_from_generated_output(self):
        directives = [
            "!#include https://example.invalid/extra.txt",
            "!#if adblock",
            "!#else",
            "!#endif",
            "!#safari",
            "!#end",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_lines(tmp, signed_list_lines(["||directive-output.example^"], body_before=directives))
            exit_code, output = run_validate(validate, path)

        self.assertEqual(exit_code, 1)
        self.assertEqual(output.count("[DIRECTIVE]"), len(directives), output)
        self.assertNotIn("Traceback", output)


class ValidateIndentedCommentTests(unittest.TestCase):
    """Only unindented `!` lines are headers/comments; indented ones must be checked."""

    def test_indented_comment_like_line_is_reported_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_lines(tmp, signed_list_lines(
                ["||indent-check.example^"],
                body_before=["  ! indented comment that must not be skipped"],
            ))
            exit_code, output = run_validate(validate, path)
        self.assertEqual(exit_code, 1)
        self.assertIn("[INVALID] line 7", output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
