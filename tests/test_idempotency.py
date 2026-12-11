"""Normalization idempotency over the curated corpus and a fixed rule list.

Each rule that normalizes must normalize to itself again. The fixed list
covers representative shapes (network, exception, cosmetic, regex and IDN)
that previously lived in several separate test modules.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from normalize import normalize_rule  # noqa: E402

CORPUS_DIR = Path(__file__).resolve().parent / "corpus"

EXPLICIT_RULES = [
    # representative network and cosmetic shapes
    "||example.com^",
    "@@||example.com^$document",
    "||example.com^$script,third-party",
    "example.com##.ad",
    r"/foo\$bar/",
    # option-case, sorting and domain-list shapes
    "||example.com^$THIRD-PARTY,IMAGE",
    "@@||example.com^$SCRIPT,domain=example.com",
    "B.com,a.com,B.com##.ad",
    # path patterns and IDN domains
    "/ads/banner.gif",
    "/ads/*$image,domain=a.xn--p1ai",
    "b.xn--p1ai,a.com##.ad",
]


class NormalizeIdempotencyTests(unittest.TestCase):
    def test_normalize_is_idempotent(self):
        rules = list(EXPLICIT_RULES)
        for path in sorted(CORPUS_DIR.glob("*.txt")):
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped:
                    rules.append(stripped)
        for rule in dict.fromkeys(rules):
            with self.subTest(rule=rule):
                normalized = normalize_rule(rule)
                if normalized is not None:
                    self.assertEqual(normalize_rule(normalized), normalized)


if __name__ == "__main__":
    unittest.main(verbosity=2)
