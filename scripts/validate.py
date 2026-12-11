#!/usr/bin/env python3
"""Strict generated-list validator."""
from __future__ import annotations

import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
from config import BUILDER_VERSION, build_identity, config_fingerprint, load_config, source_manifest_sha256  # noqa: E402
from normalize import normalize_rule, rule_sort_key  # noqa: E402
from parser import classify  # noqa: E402

TOTAL_RE = re.compile(r"^! Total rules: ([0-9]+)$")
BUILD_RE = re.compile(r"^! Build-ID: ([0-9a-f]{64})$")
SOURCE_MANIFEST_RE = re.compile(r"^! Source manifest SHA-256: ([0-9a-f]{64})$")
VERSION_RE = re.compile(r"^! Version: v" + re.escape(BUILDER_VERSION) + r"-([0-9a-f]{12})$")
MAX_DISPLAYED_ERRORS = 100


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "filters.txt"
    if not path.is_file():
        print(f"[ERROR] Missing filter file: {path}")
        return 1
    try:
        config = load_config()
    except Exception as exc:
        print(f"[ERROR] Configuration: {exc}")
        return 1

    seen: set[str] = set()
    previous_key: tuple[str, str] | None = None
    errors: list[str] = []
    error_count = 0

    def add_error(message: str) -> None:
        """Count every error while retaining only the first bounded diagnostics."""
        nonlocal error_count
        error_count += 1
        if len(errors) < MAX_DISPLAYED_ERRORS:
            errors.append(message)

    declared_total: str | None = None
    declared_build_id = None
    declared_source_manifest = None
    # Duplicate metadata headers previously overwrote earlier values and the
    # validator checked only the final stored value. Track each required
    # header and fail validation on a second occurrence.
    metadata_seen: set[str] = set()
    version_hash = None

    def _numbered_lines():
        with path.open(encoding="utf-8", errors="strict") as handle:
            for number, raw in enumerate(handle, 1):
                yield number, raw.rstrip("\r\n")

    def note_header(key: str, header: str, number: int) -> None:
        # Each required header may appear once; a second copy is an error, not an override.
        if key in metadata_seen:
            add_error(f"[METADATA] line {number}: duplicate '{header}' header")
        metadata_seen.add(key)

    try:
        for number, raw in _numbered_lines():
            if m := TOTAL_RE.match(raw):
                note_header("total", "! Total rules:", number)
                # Keep the count as decimal text. Converting an untrusted
                # header with int() can raise on Python's configured maximum
                # digit count (4,300 by default), turning validation into a
                # traceback instead of a normal metadata error.
                declared_total = m.group(1)
                continue
            if m := BUILD_RE.match(raw):
                note_header("build-id", "! Build-ID:", number)
                declared_build_id = m.group(1)
                continue
            if m := SOURCE_MANIFEST_RE.match(raw):
                note_header("source-manifest", "! Source manifest SHA-256:", number)
                declared_source_manifest = m.group(1)
                continue
            if raw.startswith("! Version:"):
                note_header("version", "! Version:", number)
                if m := VERSION_RE.match(raw):
                    version_hash = m.group(1)
                else:
                    add_error(f"[VERSION] line {number}: invalid version")
            # Only unindented `!` lines are header/comment lines. An indented one
            # must reach the normalizer so it is reported, not silently skipped.
            # Known list directives are not generated ABP output: the builder
            # resolves includes and drops all directive lines before merge.
            if not raw or raw.startswith("!"):
                if raw.startswith("!") and classify(raw).kind == "directive":
                    add_error(
                        f"[DIRECTIVE] line {number}: list directives are not permitted in generated output"
                    )
                continue

            normalized = normalize_rule(raw, max_rule_length=config.max_rule_length)
            if normalized is None:
                add_error(f"[INVALID] line {number}: {raw[:180]}")
                continue
            if normalized in seen:
                add_error(f"[DUPLICATE] line {number}: {raw[:180]}")
            seen.add(normalized)
            # Track only the previous sort key instead of retaining every rule.
            current_key = rule_sort_key(normalized)
            if previous_key is not None and current_key < previous_key:
                add_error(f"[UNSORTED] line {number}: {raw[:180]}")
            previous_key = current_key
            if normalized != raw:
                add_error(f"[NONCANONICAL] line {number}: {raw[:180]}")
    except UnicodeDecodeError as exc:
        # errors="strict" is deliberate (a filter list must be valid UTF-8),
        # but it must be reported like every other validation failure rather
        # than crashing with a traceback.
        add_error(f"[ENCODING] not valid UTF-8: {exc.reason} at byte {exc.start}")
    except OSError as exc:
        # A file can disappear or become unreadable after the initial is_file()
        # check. Report that as a validation failure instead of a traceback.
        add_error(f"[IO] could not read filter file: {exc}")

    if declared_total is None:
        add_error("[COUNT] missing '! Total rules:' header")
    else:
        # Compare canonical decimal strings rather than parsing an arbitrarily
        # long integer. This preserves int()'s former leading-zero semantics.
        normalized_total = declared_total.lstrip("0") or "0"
        actual_total = str(len(seen))
        if normalized_total != actual_total:
            displayed_total = (
                declared_total
                if len(declared_total) <= 20
                else f"{declared_total[:20]}... ({len(declared_total)} digits)"
            )
            add_error(
                f"[COUNT] declared {displayed_total}, found {len(seen)} unique rules"
            )
    if declared_build_id is None:
        add_error("[BUILD-ID] missing or invalid")
    else:
        try:
            actual_id = build_identity(config_fingerprint(config), sorted(seen, key=rule_sort_key))
        except OSError as exc:
            add_error(f"[IO] could not read build inputs: {exc}")
        else:
            if actual_id != declared_build_id:
                add_error("[BUILD-ID] does not match configuration and normalized rules")
    if declared_source_manifest is None:
        add_error("[PROVENANCE] source manifest SHA-256 missing or invalid")
    else:
        try:
            actual_manifest = source_manifest_sha256(config)
        except OSError as exc:
            add_error(f"[IO] could not read source manifest: {exc}")
        else:
            if actual_manifest != declared_source_manifest:
                add_error("[PROVENANCE] source manifest hash does not match sources.yaml")
    if "version" not in metadata_seen:
        add_error("[VERSION] missing")
    elif version_hash and declared_build_id and not declared_build_id.startswith(version_hash):
        add_error("[VERSION] hash suffix does not match Build-ID")

    for error in errors:
        print(error)
    print(f"Accepted rules: {len(seen)}")
    print(f"Errors:         {error_count}")
    return 1 if error_count else 0


if __name__ == "__main__":
    raise SystemExit(main())
