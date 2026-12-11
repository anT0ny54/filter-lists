import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from parser import _classify_cleaned, classify, clean_line

class ParserTests(unittest.TestCase):
    def test_classifies_network(self):
        self.assertEqual(classify("||example.com^").kind, "network")
    def test_classifies_cosmetic(self):
        self.assertEqual(classify("example.com##.ad").kind, "cosmetic")
    def test_classifies_comment(self):
        self.assertEqual(classify("! comment").kind, "comment")
    def test_classifies_hosts_as_invalid(self):
        self.assertEqual(classify("0.0.0.0 ads.example.com").reason, "hosts-format")

    def test_cleaned_classifier_matches_public_classifier(self):
        for raw in (
            "  \ufeff||example.com^  ",
            "  \ufeff!#include https://example.com/list.txt",
            "!#if adblock",
            "  ! plain comment  ",
            "\ufeffexample.com##.ad",
            "  0.0.0.0 ads.example.com  ",
            "  <!doctype html>",
            "  <html><body>error</body></html>",
            " # hosts-style comment",
            "   ",
            "",
        ):
            with self.subTest(raw=repr(raw)):
                self.assertEqual(_classify_cleaned(clean_line(raw)), classify(raw))

if __name__ == "__main__":
    unittest.main(verbosity=2)
