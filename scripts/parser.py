#!/usr/bin/env python3
"""Small, dependency-free filter-list line classifier."""
from __future__ import annotations

import re
from dataclasses import dataclass

DIRECTIVE_RE = re.compile(r"^!#(?:if|else|endif|include|safari|end)\b", re.I)
HOSTS_RE = re.compile(r"^(?:0\.0\.0\.0|127\.0\.0\.1|::1)(?:\s+|$)")
HTML_RE = re.compile(r"(?:<!doctype\b|<html\b|<head\b|<body\b)", re.I)
# Includes every cosmetic separator recognized by the normalizer (including
# engine-specific forms) so unsupported syntax is rejected as cosmetic rather
# than leaking through as bogus network filters.
COSMETIC_MARKERS = (
    "#?#", "#@#", "#$#", "##", "#?@#",
    "#%#", "#@%#", "#@$#", "#$?#", "#@$?#",
)
# One compiled alternation replaces ten `in` scans per line. No marker is a
# prefix of another at the same position (they diverge at the 2nd/3rd char),
# so alternation order cannot change which marker matches first.
COSMETIC_RE = re.compile("|".join(re.escape(marker) for marker in COSMETIC_MARKERS))


BOM = "\ufeff"


def clean_line(line: str) -> str:
    """Strip surrounding whitespace and any leading BOM, even behind whitespace.

    Single definition shared by the classifier and every normalizer entry
    point. They used to strip `\\ufeff` and whitespace in different orders, so
    `"  \\ufeffads.js"` kept its BOM inside the accepted rule and the validator
    (which re-normalizes) then reported it as NONCANONICAL. Idempotent.
    """
    value = line.strip()
    while value.startswith(BOM):
        value = value[1:].lstrip()
    return value


@dataclass(frozen=True, slots=True)
class LineClassification:
    kind: str
    reason: str | None = None
    # Leftmost cosmetic marker, set only for `cosmetic` lines. Carried here so
    # normalization does not rescan the line for the same marker.
    separator: str | None = None


def _classify_cleaned(value: str) -> LineClassification:
    """Classify a value already normalized by :func:`clean_line`.

    The build hot path cleans each input once before both normalization and
    classification. Keeping the classification body separate avoids repeating
    the full whitespace/BOM scan for every source line while preserving the
    public :func:`classify` contract for callers that pass raw input.
    """
    if not value:
        return LineClassification("blank")
    # Directives (`!#include`, `!#if`, ...) start with the same `!` prefix as
    # comments, so the directive check must run first or it is unreachable
    # and every directive line is silently misreported as a comment. The value
    # is already stripped, so only a leading `!#` can be a directive; comments
    # (the most common non-rule line) skip the regex entirely.
    if value[0] == "!":
        if value.startswith("!#") and DIRECTIVE_RE.match(value):
            return LineClassification("directive")
        return LineClassification("comment")
    if HOSTS_RE.match(value):
        return LineClassification("invalid", "hosts-format")
    if HTML_RE.match(value):
        return LineClassification("invalid", "html-or-error-page")
    if "#" in value:
        match = COSMETIC_RE.search(value)
        if match:
            return LineClassification("cosmetic", separator=match.group())
    # A leading single `#` is a hosts-style comment (e.g. `#domain-note`), not
    # an ABP network pattern; without this it slipped through as a "rule".
    if value.startswith("#"):
        return LineClassification("invalid", "hash-comment")
    return LineClassification("network")


def classify(line: str) -> LineClassification:
    """Classify a raw line after applying the shared whitespace/BOM cleaner."""
    return _classify_cleaned(clean_line(line))
