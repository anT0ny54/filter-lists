#!/usr/bin/env python3
"""Historical source reliability and health scoring.

Two separate histories exist on purpose:

* ``reports/history/`` holds *successful* reports only. They are the baseline
  for output-change (anomaly) detection.
* ``reports/source-outcomes.json`` records the per-source fetch outcome of
  *every* run, successful or failed. It feeds source reputation only, so a
  failed build still counts against a flaky source without ever becoming an
  anomaly baseline.

Reputation counts one observation per source per UTC day. A day is a success
only if every run that day fetched the source successfully, so frequent
rebuilds (push-triggered runs, retries) cannot overweight a single day and a
failure is never hidden by a later same-day success.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from config import remove_temporary_file

OUTCOMES_FILENAME = "source-outcomes.json"
OUTCOMES_SCHEMA = 1
MAX_STORED_RUNS = 120
# Rolling-reputation labels. Kept separate from the build-level success gate
# (config.DEFAULT_MINIMUM_SUCCESS_RATIO) on purpose: these grade a source's history.
WATCH_SUCCESS_RATIO = 0.80
EXCELLENT_SUCCESS_RATIO = 0.95
POOR_CONSECUTIVE_FAILURES = 3


def _has_supported_outcomes_schema(data: object) -> bool:
    """Return whether a JSON outcomes document uses this builder's schema."""
    return (
        isinstance(data, dict)
        and type(data.get("schema")) is int
        and data.get("schema") == OUTCOMES_SCHEMA
    )


def _utc_timestamp(timestamp: object) -> datetime | None:
    """Parse an ISO timestamp and normalize it to UTC, or return ``None``."""
    value = str(timestamp or "")
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        # UTC normalization can overflow at datetime.min/max for extreme but
        # syntactically valid offsets, so keep it inside the same guard.
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def timestamp_sort_key(timestamp: object) -> tuple[int, datetime | str, str]:
    """Sort malformed timestamps first, then valid timestamps by UTC instant.

    Bad/undated history entries remain distinct and age out before valid runs.
    Lexicographically sorting ISO strings is insufficient when their UTC
    offsets differ: a locally later clock reading may be an earlier instant.
    """
    raw = str(timestamp or "")
    parsed = _utc_timestamp(raw)
    return (0, raw, raw) if parsed is None else (1, parsed, raw)


def _run_sort_key(run: dict) -> tuple[int, datetime | str, str]:
    """Apply timestamp_sort_key to a stored report/outcome run."""
    return timestamp_sort_key(run.get("generated_at", ""))


def history_reports(history_dir: Path, limit: int = 30) -> list[dict]:
    reports = []
    for path in history_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("status", "success") == "success":
                reports.append(data)
        except (OSError, ValueError):
            continue
    reports.sort(key=_run_sort_key, reverse=True)
    return reports[:limit]


def default_outcomes_path(history_dir: Path) -> Path:
    return history_dir.parent / OUTCOMES_FILENAME


def _entry(generated_at: str, status: str, build_id: str, results: list[dict]) -> dict:
    """Build a stored run entry, ignoring malformed per-source records."""
    return {
        "generated_at": generated_at,
        "status": status,
        "build_id": build_id,
        "outcomes": {
            item["url"]: item.get("status") == "ok"
            for item in results
            if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"].strip()
        },
    }


def _valid_outcome_run(run: object) -> dict | None:
    """Copy a stored run while discarding malformed URL/outcome values.

    The persisted schema uses booleans. Coercing arbitrary JSON values with
    ``bool()`` would treat strings such as ``"false"`` and integers such as
    ``1`` as successful fetches, inflating source-reputation scores.
    """
    if not isinstance(run, dict) or not isinstance(run.get("outcomes"), dict):
        return None
    clean = dict(run)
    clean["outcomes"] = {
        url: outcome
        for url, outcome in run["outcomes"].items()
        if isinstance(url, str) and url.strip() and isinstance(outcome, bool)
    }
    return clean


def _write_json_atomic(path: Path, payload: dict) -> None:
    """Write `payload` as JSON to `path` via a same-directory temp file and replace."""
    fd, temporary = tempfile.mkstemp(prefix="outcomes.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=1, ensure_ascii=False)
            handle.write("\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except Exception:
        remove_temporary_file(temporary)
        raise


def load_outcomes(outcomes_path: Path | None, history_dir: Path | None = None) -> list[dict]:
    """Load stored run outcomes, bootstrapping from successful history once.

    When the outcomes file is missing or uses an unsupported schema, the
    retained successful reports seed the history so reputation is not reset.
    """
    if outcomes_path is not None and outcomes_path.is_file():
        try:
            data = json.loads(outcomes_path.read_text(encoding="utf-8"))
            runs = data.get("runs") if _has_supported_outcomes_schema(data) else None
            if isinstance(runs, list):
                return [clean for run in runs if (clean := _valid_outcome_run(run)) is not None]
            # Valid JSON is not necessarily a valid outcomes document. Treat a
            # malformed container like a missing file and bootstrap from the
            # retained successful reports below instead of crashing on it.
        except (OSError, ValueError):
            pass
    if history_dir is None or not history_dir.is_dir():
        return []
    seeded = []
    for report in history_reports(history_dir, MAX_STORED_RUNS):
        sources = report.get("sources")
        results = sources.get("results", []) if isinstance(sources, dict) else []
        if not isinstance(results, list):
            results = []
        seeded.append(_entry(
            str(report.get("generated_at", "")),
            "success",
            str(report.get("build_id", "")),
            results,
        ))
    seeded.sort(key=_run_sort_key)
    return seeded


def _utc_day(timestamp: object) -> str | None:
    """Return an ISO timestamp's UTC calendar day, or None if it is malformed."""
    parsed = _utc_timestamp(timestamp)
    return parsed.date().isoformat() if parsed is not None else None


def _compact_daily_runs(runs: list[dict]) -> list[dict]:
    """Collapse legacy or out-of-order entries to one conservative entry per UTC day.

    The newest run supplies identity/status. Outcomes are combined with AND so
    an earlier failure for a URL cannot be hidden by a later same-day success.
    Entries without a usable ISO date are retained separately rather than all
    being accidentally merged into one undated bucket.
    """
    valid_runs = [clean for run in runs if (clean := _valid_outcome_run(run)) is not None]
    ordered = sorted(valid_runs, key=_run_sort_key)
    compacted: list[dict] = []
    by_day: dict[str, int] = {}
    for run in ordered:
        timestamp = str(run.get("generated_at", ""))
        day = _utc_day(timestamp)
        if day is None:
            compacted.append(run)
            continue
        index = by_day.get(day)
        if index is None:
            by_day[day] = len(compacted)
            compacted.append(run)
            continue
        previous = compacted[index]
        merged = {url: bool(previous.get("outcomes", {}).get(url, True)) and bool(ok)
                  for url, ok in run.get("outcomes", {}).items()}
        for url, ok in previous.get("outcomes", {}).items():
            merged.setdefault(url, bool(ok))
        newest = dict(run)
        newest["outcomes"] = merged
        compacted[index] = newest
    compacted.sort(key=_run_sort_key)
    return compacted


def record_outcomes(
    outcomes_path: Path,
    *,
    history_dir: Path | None,
    generated_at: str,
    status: str,
    build_id: str,
    results: list[dict],
    runs: list[dict] | None = None,
) -> bool:
    """Append this run's per-source outcomes (successful or failed) atomically.

    Reputation counts one observation per source per UTC day, so consecutive
    same-day runs are compacted into a single stored entry instead of keeping
    one per rerun. The per-source outcome is the AND of the day's runs (a
    failure is never hidden by a later same-day success) and the entry keeps
    the newest run's identity, so set_outcome_status() can still find it by
    the report's generated_at. `runs` may carry outcomes already loaded for
    this build (see load_outcomes); it is not modified. Documents that declare
    an unsupported schema are preserved rather than overwritten. Return
    ``False`` when such a document prevents a safe write.
    """
    if outcomes_path.is_file():
        try:
            existing = json.loads(outcomes_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if (
            isinstance(existing, dict)
            and "schema" in existing
            and not _has_supported_outcomes_schema(existing)
        ):
            return False
    runs = list(load_outcomes(outcomes_path, history_dir) if runs is None else runs)
    runs.append(_entry(generated_at, status, build_id, results))
    # Also normalize pre-existing files written before daily compaction was
    # introduced. This prevents old same-day duplicates from consuming the
    # rolling retention window forever.
    runs = _compact_daily_runs(runs)[-MAX_STORED_RUNS:]
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(outcomes_path, {"schema": OUTCOMES_SCHEMA, "runs": runs})
    return True


def set_outcome_status(outcomes_path: Path, generated_at: str, status: str) -> bool:
    """Update the run-level status of an already-recorded run.

    write_report() records outcomes before merge.py applies the anomaly and
    source-quality policies, so a build rejected afterwards must have its
    entry corrected to match the report. Per-source outcomes are untouched.
    Returns True if an entry was changed.
    """
    if not outcomes_path.is_file():
        return False
    try:
        data = json.loads(outcomes_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not _has_supported_outcomes_schema(data):
        return False
    runs = data.get("runs")
    if not isinstance(runs, list):
        return False
    changed = False
    for run in runs:
        if isinstance(run, dict) and run.get("generated_at") == generated_at and run.get("status") != status:
            run["status"] = status
            changed = True
    if changed:
        _write_json_atomic(outcomes_path, data)
    return changed


def build_source_reputation(
    history_dir: Path,
    current_results: list[dict],
    *,
    history_limit: int = 30,
    outcomes_path: Path | None = None,
    generated_at: str | None = None,
    runs: list[dict] | None = None,
) -> dict:
    """Return per-URL rolling reliability (one observation per source per UTC day).

    Inputs are the stored run outcomes (successful and failed runs; seeded from
    successful reports when no outcomes file exists yet) plus the current run.
    `history_limit` is the number of most recent days considered per source.
    `runs` may carry outcomes already loaded for this build; it is not modified.
    """
    if runs is None:
        if outcomes_path is None:
            outcomes_path = default_outcomes_path(history_dir)
        runs = load_outcomes(outcomes_path, history_dir)
    runs = [clean for run in runs if (clean := _valid_outcome_run(run)) is not None]
    now = generated_at or datetime.now(timezone.utc).isoformat()
    runs.append(_entry(now, "current", "", current_results))
    runs.sort(key=_run_sort_key)

    days: dict[str, dict[str, bool]] = {}
    for index, run in enumerate(runs):
        day = _utc_day(run.get("generated_at", ""))
        # Keep each malformed/undated run as its own oldest observation. A
        # shared empty-string key would collapse unrelated runs together.
        bucket = day if day is not None else f"\0undated:{index:08d}"
        for url, ok in run["outcomes"].items():
            per_day = days.setdefault(url, {})
            per_day[bucket] = per_day.get(bucket, True) and bool(ok)

    result = {}
    for url, per_day in days.items():
        outcomes = [per_day[d] for d in sorted(per_day)][-history_limit:]
        successes = sum(outcomes)
        total = len(outcomes)
        consecutive_failures = 0
        for ok in reversed(outcomes):
            if ok:
                break
            consecutive_failures += 1
        success_rate = successes / total if total else 0.0
        score = round(success_rate * 100, 2)
        if consecutive_failures >= POOR_CONSECUTIVE_FAILURES:
            reputation = "poor"
        elif success_rate < WATCH_SUCCESS_RATIO:
            reputation = "watch"
        elif success_rate >= EXCELLENT_SUCCESS_RATIO:
            reputation = "excellent"
        else:
            reputation = "good"
        result[url] = {
            "observations": total,
            "successes": successes,
            "failures": total - successes,
            "success_rate": round(success_rate, 4),
            "score": score,
            "consecutive_failures": consecutive_failures,
            "reputation": reputation,
        }
    return result
