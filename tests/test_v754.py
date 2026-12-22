import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import config  # noqa: E402
from config import BUILDER_VERSION, config_fingerprint, load_config, source_manifest_sha256  # noqa: E402
from fetch import validate_download  # noqa: E402
from parser import classify  # noqa: E402

from _helpers import load_script, run_validate, setup_config_root  # noqa: E402

validate = load_script("validate.py", "validate_v754")


class StrictConfigKeyTests(unittest.TestCase):
    def _load(self, sources_yaml="", policy_yaml=""):
        setup_config_root(self, config, sources_yaml=sources_yaml or None,
                          policies_yaml=policy_yaml or None)
        return config.load_config()

    def test_shipped_files_load(self):
        self.assertTrue(load_config().sources)

    def test_misspelled_source_key_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unknown keys: requried"):
            self._load("sources:\n  - name: a\n    url: https://a.test/l.txt\n    requried: true\n")

    def test_unknown_sources_top_level_key_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "sources.yaml: unknown keys: soruces"):
            self._load("sources: []\nsoruces: []\n")

    def test_misspelled_policy_keys_are_rejected(self):
        for section, key in (
            ("limits", "max_rule_lenght"),
            ("history", "retenton"),
            ("source_health", "minimum_sucess_ratio"),
            ("anomaly_detection", "max_bytes_change_ration"),
        ):
            with self.subTest(section=section):
                with self.assertRaisesRegex(ValueError, f"{section}: unknown keys: {key}"):
                    self._load(policy_yaml=f"{section}:\n  {key}: 1\n")


class ParserFastPathTests(unittest.TestCase):
    def test_comment_directive_and_bang_hash_lines(self):
        self.assertEqual(classify("! plain").kind, "comment")
        self.assertEqual(classify("!").kind, "comment")
        self.assertEqual(classify("  !#include x.txt").kind, "directive")
        self.assertEqual(classify("!#IF cond").kind, "directive")
        # `!#foo` is not a known directive, so it is an ordinary comment.
        self.assertEqual(classify("!#foo").kind, "comment")


class DownloadValidationTests(unittest.TestCase):
    def _check(self, data: bytes, max_bytes=1024 * 1024):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "list.txt"
            path.write_bytes(data)
            return validate_download(path, max_bytes, reject_html_error_pages=True)

    def test_http_1x_error_status_line_is_rejected(self):
        for body in (b"HTTP/1.1 404 Not Found\n\nnope nope nope nope", b"HTTP/2 500\n\nerror body here....."):
            with self.subTest(body=body[:14]):
                self.assertEqual(self._check(body), (False, "html-or-error-page"))

    def test_html_lookalike_tags_are_not_rejected(self):
        self.assertEqual(self._check(b"<header-ish>\n||example.com^\n||b.example^\n"), (True, ""))

    def test_body_only_html_error_page_is_rejected(self):
        body = b"<body>Access denied</body>\n||filter.example^\n||other.example^\n"
        self.assertEqual(self._check(body), (False, "html-or-error-page"))

    def test_whitespace_only_is_empty(self):
        self.assertEqual(self._check(b" \n" * 20), (False, "empty"))

    def test_large_leading_whitespace_does_not_make_nonempty_list_empty(self):
        self.assertEqual(
            self._check(b" " * 65536 + b"||example.com^\n"),
            (True, ""),
        )

    def test_html_error_page_after_large_whitespace_prefix_is_rejected(self):
        body = b" " * 65536 + b"<!doctype html><html><title>Access denied</title></html>"
        self.assertEqual(self._check(body), (False, "html-or-error-page"))

    def test_whitespace_only_across_multiple_chunks_is_empty(self):
        self.assertEqual(self._check(b" \n" * 33000), (False, "empty"))

    def test_html_error_page_after_many_blank_lines_is_rejected(self):
        body = (b" \n" * 10000) + b"<!doctype html><html><title>Access denied</title></html>"
        self.assertEqual(self._check(body), (False, "html-or-error-page"))

    def test_html_error_marker_split_at_initial_sample_boundary_is_rejected(self):
        # The body begins with enough whitespace to place the marker's first
        # bytes at the end of the 64 KiB sample, with the rest in the next read.
        body = b" " * (65536 - 2) + b"<!doctype html><html><title>Access denied</title></html>"
        self.assertEqual(self._check(body), (False, "html-or-error-page"))

    def test_html_error_marker_split_at_chunk_boundary_is_rejected(self):
        # The first two bytes of the marker land at the end of the first 1 MiB
        # remainder chunk; the rest arrives in the next chunk.
        prefix = b" " * (65536 + 1024 * 1024 - 2)
        body = prefix + b"<!doctype html><html><title>Access denied</title></html>"
        self.assertEqual(self._check(body, max_bytes=2 * 1024 * 1024), (False, "html-or-error-page"))

    def test_nul_beyond_first_chunk_is_binary(self):
        self.assertEqual(self._check(b"||a.example^\n" * 6000 + b"\x00"), (False, "binary-data"))


class ValidateHardeningTests(unittest.TestCase):
    def _run(self, header_hash=None, raw_bytes=None):
        cfg = load_config()
        rules = ["||a.example^", "||b.example^"]
        build_id = hashlib.sha256((config_fingerprint(cfg) + "\n" + "\n".join(rules)).encode()).hexdigest()
        lines = [
            f"! Version: v{BUILDER_VERSION}-{header_hash or build_id[:12]}",
            f"! Build-ID: {build_id}",
            f"! Source manifest SHA-256: {source_manifest_sha256(cfg)}",
            f"! Total rules: {len(rules)}",
            *rules,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filters.txt"
            path.write_bytes(raw_bytes if raw_bytes is not None else ("\n".join(lines) + "\n").encode())
            return run_validate(validate, path)

    def test_valid_list_passes(self):
        self.assertEqual(self._run()[0], 0)

    def test_version_suffix_must_match_build_id(self):
        code, out = self._run(header_hash="0" * 12)
        self.assertEqual(code, 1)
        self.assertIn("hash suffix does not match Build-ID", out)

    def test_invalid_utf8_is_reported_not_raised(self):
        code, out = self._run(raw_bytes=b"! Version: x\n\xff\xfe||a.example^\n")
        self.assertEqual(code, 1)
        self.assertIn("[ENCODING]", out)


if __name__ == "__main__":
    unittest.main()
