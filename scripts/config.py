#!/usr/bin/env python3
"""Centralized build configuration loading and validation."""
from __future__ import annotations

import hashlib
import ipaddress
import math
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import idna
import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from policy import PROFILE_NAME

ROOT = Path(__file__).resolve().parents[1]
SOURCE_REGISTRY = ROOT / "sources.yaml"
POLICY_FILE = ROOT / "policies.yaml"
CUSTOM_RULES = ROOT / "custom-rules.txt"


@lru_cache(maxsize=4096)
def _idna_ascii_hostname(hostname: str) -> str:
    """Validate a DNS hostname and return its standards-based ASCII form.

    Apply UTS #46 non-transitional processing with STD3 rules to both ASCII
    and Unicode names. Python's built-in
    ``idna`` codec implements the older IDNA 2003 mapping, which can silently
    redirect names such as ``faß.de`` to ``fass.de`` and discard contextual
    joiners. The third-party ``idna`` package validates those labels using
    modern IDNA rules instead.
    """
    try:
        return idna.encode(
            hostname,
            uts46=True,
            transitional=False,
            std3_rules=True,
        ).decode("ascii").lower()
    except idna.IDNAError as exc:
        raise ValueError(f"invalid DNS hostname: {exc}") from exc


# Single source of truth for the builder version. merge.py, report.py,
# validate.py, and fetch.py's outbound User-Agent all import this instead of
# each keeping an independent copy, which previously let the string drift
# out of sync between modules on a version bump.
BUILDER_VERSION = "7.6.3"

# Schema revision of policies.yaml itself (its `version:` key).
POLICY_SCHEMA_VERSION = 3

# Single source of truth for anomaly-detection defaults (used by load_config()
# and by report.py's fallbacks).
DEFAULT_ANOMALY_MAX_BYTES_CHANGE_RATIO = 0.75
DEFAULT_ANOMALY_MAX_RULE_COUNT_CHANGE_RATIO = 0.75
DEFAULT_ANOMALY_MAX_REJECTION_RATE_CHANGE = 0.25
DEFAULT_ANOMALY_MIN_LINES = 100
# Schema revision of sources.yaml (its `version:` key).
SOURCE_SCHEMA_VERSION = 1
# Fallback used when policies.yaml omits source_health.minimum_success_ratio.
# Kept equal to the shipped policies.yaml value so that deleting the key does
# not silently loosen the health gate.
DEFAULT_MINIMUM_SUCCESS_RATIO = 0.80
POLICY_TOP_LEVEL_KEYS = frozenset({
    "version", "profile", "rules", "limits", "history",
    "source_health", "anomaly_detection", "source_quality",
})
# Allowed keys inside each policies.yaml section. Unknown keys are rejected so
# a typo such as `max_bytes_change_ration` cannot silently fall back to the
# default and loosen a gate. (`rules` has its own table, RULE_POLICY_DEFAULTS.)
POLICY_SECTION_KEYS = {
    "limits": frozenset({
        "max_rule_length", "max_include_depth", "max_download_bytes",
        "max_total_download_bytes", "max_total_sources", "total_timeout_seconds",
    }),
    "history": frozenset({"retention"}),
    "source_health": frozenset({"minimum_success_ratio", "fail_if_zero_sources"}),
    "anomaly_detection": frozenset({
        "enabled", "max_bytes_change_ratio", "max_rule_count_change_ratio",
        "max_rejection_rate_change", "min_lines", "fail_on_warning",
    }),
    "source_quality": frozenset({
        "enabled", "min_lines", "warn_rejection_rate",
        "critical_rejection_rate", "fail_on_critical",
    }),
}
# Per-source rule-yield gate defaults (kept equal to the shipped policies.yaml).
DEFAULT_SOURCE_QUALITY = {
    "enabled": True,
    "min_lines": 100,
    "warn_rejection_rate": 0.30,
    "critical_rejection_rate": 0.90,
    "fail_on_critical": False,
}
# Fallbacks used when policies.yaml omits a limit. Kept equal to the shipped file.
DEFAULT_MAX_RULE_LENGTH = 100_000
DEFAULT_MAX_INCLUDE_DEPTH = 5
DEFAULT_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_TOTAL_DOWNLOAD_BYTES = 500 * 1024 * 1024
DEFAULT_MAX_TOTAL_SOURCES = 500
DEFAULT_TOTAL_TIMEOUT_SECONDS = 1800
DEFAULT_HISTORY_RETENTION = 10
SOURCES_TOP_LEVEL_KEYS = frozenset({"version", "sources"})
SOURCE_ITEM_KEYS = frozenset({"name", "url", "category", "enabled", "priority", "required", "trusted_abp_features"})


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate explicit mapping keys.

    PyYAML's default mapping constructor silently keeps the last occurrence,
    which can override security-sensitive source or policy settings. YAML merge
    keys retain their standard precedence semantics; only duplicate keys
    written explicitly in the same mapping are rejected.
    """

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict:
        if not isinstance(node, MappingNode):
            raise ConstructorError(
                "while constructing a mapping", node.start_mark,
                "expected a mapping node", node.start_mark,
            )

        seen: set[object] = set()
        for key_node, _value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in seen
                seen.add(key)
            except TypeError as exc:
                raise ConstructorError(
                    "while constructing a mapping", node.start_mark,
                    "found an unhashable key", key_node.start_mark,
                ) from exc
            if duplicate:
                raise ConstructorError(
                    "while constructing a mapping", node.start_mark,
                    f"found duplicate key {key!r}", key_node.start_mark,
                )

        self.flatten_mapping(node)
        return super().construct_mapping(node, deep=deep)


def _load_yaml_file(path: Path, label: str) -> object:
    """Load one trusted project YAML file with duplicate-key protection."""
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeySafeLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"{label}: invalid YAML: {exc}") from exc
    return {} if data is None else data


def _reject_unknown_keys(section: dict, allowed: frozenset, label: str) -> None:
    unknown = sorted(set(section) - allowed, key=str)
    if unknown:
        raise ValueError(f"{label}: unknown keys: {', '.join(map(str, unknown))}")


def _strict_bool(value, field: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"{field} must be a boolean")


def _strict_str(value, field: str, *, strip: bool = True) -> str:
    if isinstance(value, str):
        return value.strip() if strip else value
    raise ValueError(f"{field} must be a string")


def _strict_int(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    return value


def _strict_float(value, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field} must be a finite number")
    return result


def _canonical_path(path: str) -> str:
    """Match curl's literal dot-segment and leading-slash path normalization.

    curl removes literal `.` and `..` path segments before sending the request.
    Keeping those segments in source identity made equivalent URLs look like
    distinct sources and could fetch the same include repeatedly. Preserve
    interior repeated slashes and percent-encoded segments, which curl keeps.
    """
    output: list[str] = []
    segments = path.split("/")
    for index, segment in enumerate(segments):
        is_last = index == len(segments) - 1
        if segment == ".":
            if is_last:
                output.append("")
            continue
        if segment == "..":
            # HTTP URLs have an absolute path. Do not walk above its root.
            if len(output) > 1:
                output.pop()
            if is_last:
                output.append("")
            continue
        output.append(segment)

    normalized = "/".join(output) or "/"
    # curl collapses extra leading slashes in the request path, but preserves
    # repeated slashes after the first path segment.
    return "/" + normalized.lstrip("/")


def canonical_url(url: str) -> str:
    """Canonicalize URL identity for source de-duplication and include traversal.

    Default ports are removed so `https://example.com/a` and
    `https://example.com:443/a` have one canonical identity. Unicode DNS
    hostnames are converted with non-transitional UTS #46 IDNA processing so
    the resolver and curl use the same ASCII name. Literal dot segments are
    normalized to match curl's request path; scheme/hostname case is
    normalized without retaining credentials/fragments.
    """
    if not isinstance(url, str) or not valid_url(url):
        raise ValueError("invalid URL")
    p = urlsplit(url)
    # urlsplit() already lowercases both the scheme and the hostname.
    scheme = p.scheme
    hostname = p.hostname or ""
    try:
        # Different textual IP spellings identify the same endpoint. Compress
        # literals before de-duplication so IPv6 aliases share one URL identity.
        hostname = ipaddress.ip_address(hostname).compressed
    except ValueError:
        if not hostname.isascii():
            # curl expects DNS names in ASCII IDNA form. Keep UTS #46 processing
            # non-transitional so the resolver, DNS lookup, and curl pin use the
            # same modern IDN rather than an IDNA 2003 alias.
            hostname = _idna_ascii_hostname(hostname)
    # Do not silently erase an invalid explicit port. `urlsplit().port`
    # raises ValueError for non-numeric or out-of-range ports; callers must
    # reject that URL rather than canonicalizing it to a different endpoint.
    port = p.port
    if ":" in hostname:
        hostname = f"[{hostname}]"
    if port == {"http": 80, "https": 443}.get(scheme):
        port = None
    netloc = hostname if port is None else f"{hostname}:{port}"
    return urlunsplit((scheme, netloc, _canonical_path(p.path or "/"), p.query, ""))


def valid_url(url: str) -> bool:
    try:
        if not isinstance(url, str):
            return False
        # urlsplit() strips or normalizes some ASCII controls on modern
        # Python versions. Reject controls and whitespace before parsing so
        # the accepted URL is exactly the URL that will be fetched/logged.
        if any(c.isspace() or unicodedata.category(c) == "Cc" for c in url):
            return False
        p = urlsplit(url)
        if p.scheme not in {"http", "https"} or not p.netloc or not p.hostname:
            return False
        # urllib.parse accepts bracketed IPvFuture and even bracketed reg-name
        # text as hostnames. The builder supports IPv4, IPv6, and DNS names,
        # not those alternative authority forms; accepting them would let
        # canonical_url() strip the brackets and silently change the target.
        if p.netloc.startswith("["):
            try:
                ipaddress.IPv6Address(p.hostname)
            except ValueError:
                return False
        if ":" not in p.hostname:
            # Validate ASCII labels too, not only Unicode U-labels. Skipping
            # IDNA/STD3 checks for ASCII input admitted malformed DNS names
            # such as empty labels, malformed A-labels, and leading/trailing
            # hyphens, deferring a configuration error until DNS resolution.
            # The encoder leaves valid ASCII names (including IPv4 text and a
            # terminal root dot) unchanged while enforcing the same label
            # grammar for every DNS hostname.
            _idna_ascii_hostname(p.hostname)
        # Source/redirect URLs are written to logs and reports. Reject
        # userinfo so credentials can never be accidentally exposed there.
        if p.username is not None or p.password is not None:
            return False
        # Force URL port parsing here so malformed ports fail configuration
        # validation instead of surfacing later during a network fetch.
        _ = p.port
        # An explicit trailing colon is an empty port, not an omitted port.
        if p.netloc.endswith(":"):
            return False
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    category: str = "uncategorized"
    enabled: bool = True
    priority: int = 999999
    required: bool = False
    trusted_abp_features: bool = False


@dataclass(frozen=True)
class BuildConfig:
    sources: tuple[Source, ...]
    minimum_success_ratio: float
    fail_if_zero_sources: bool
    max_rule_length: int
    max_include_depth: int
    max_download_bytes: int
    max_total_download_bytes: int
    max_total_sources: int
    total_timeout_seconds: int
    anomaly_detection: dict
    history_retention: int
    source_quality: dict = field(default_factory=lambda: dict(DEFAULT_SOURCE_QUALITY))


def _positive_int(value: object, name: str) -> int:
    result = _strict_int(value, f"policies.yaml: {name}")
    if result <= 0:
        raise ValueError(f"policies.yaml: {name} must be > 0")
    return result


def _policy_limits(policy: dict) -> tuple[int, int, int, int, int, int]:
    limits = policy.get("limits", {})
    if not isinstance(limits, dict):
        raise ValueError("policies.yaml: limits must be an object")
    _reject_unknown_keys(limits, POLICY_SECTION_KEYS["limits"], "policies.yaml: limits")
    return (
        _positive_int(limits.get("max_rule_length", DEFAULT_MAX_RULE_LENGTH), "max_rule_length"),
        _positive_int(limits.get("max_include_depth", DEFAULT_MAX_INCLUDE_DEPTH), "max_include_depth"),
        _positive_int(limits.get("max_download_bytes", DEFAULT_MAX_DOWNLOAD_BYTES), "max_download_bytes"),
        _positive_int(limits.get("max_total_download_bytes", DEFAULT_MAX_TOTAL_DOWNLOAD_BYTES), "max_total_download_bytes"),
        _positive_int(limits.get("max_total_sources", DEFAULT_MAX_TOTAL_SOURCES), "max_total_sources"),
        _positive_int(limits.get("total_timeout_seconds", DEFAULT_TOTAL_TIMEOUT_SECONDS), "total_timeout_seconds"),
    )


RULE_POLICY_DEFAULTS = {
    "allow_network_filters": True,
    "allow_abp_cosmetic": True,
    "allow_extended_css": True,
    "reject_ubo_procedural": True,
    "reject_ubo_extended_exceptions": True,
    "reject_hosts_format": True,
    "reject_html_error_pages": True,
    "reject_unknown_options": True,
    "reject_duplicate_options": True,
    "require_domain_for_rewrite": True,
    "allow_abp_header": True,
    "allow_abp_addheader": True,
    "allow_abp_snippets": True,
    "allow_abp_inline_styles": True,
    "allow_abp_remove_action": True,
}


def _load_policy() -> dict:
    if not POLICY_FILE.is_file():
        raise FileNotFoundError(f"Missing policy file: {POLICY_FILE}")
    data = _load_yaml_file(POLICY_FILE, "policies.yaml")
    if not isinstance(data, dict):
        raise ValueError("policies.yaml: top level must be an object")
    # Reject unknown top-level keys so a typo (or a stale, never-read key)
    # cannot sit in the file looking like it has an effect.
    unknown = sorted(set(data) - POLICY_TOP_LEVEL_KEYS, key=str)
    if unknown:
        raise ValueError(f"policies.yaml: unknown top-level keys: {', '.join(map(str, unknown))}")
    if "version" in data:
        version = _strict_int(data["version"], "policies.yaml: version")
        if version != POLICY_SCHEMA_VERSION:
            raise ValueError(
                f"policies.yaml: unsupported version {version!r} (expected {POLICY_SCHEMA_VERSION})"
            )
    if "profile" in data and data["profile"] != PROFILE_NAME:
        raise ValueError(
            f"policies.yaml: unsupported profile {data['profile']!r} (this builder implements {PROFILE_NAME!r})"
        )
    return data


@lru_cache(maxsize=1)
def load_policy_limits() -> tuple[int, int, int, int, int, int]:
    """Return policy limits in one cached, single-source-of-truth tuple."""
    return _policy_limits(_load_policy())


def _rule_policy(policy: dict) -> dict[str, bool]:
    """Validate and complete the `rules:` section of an already-loaded policy."""
    rules = policy.get("rules", {})
    if not isinstance(rules, dict):
        raise ValueError("policies.yaml: rules must be an object")
    # YAML keys need not be strings (`1: true`); sort/join via str() so a bad
    # key produces the clean configuration error instead of a raw TypeError.
    unknown = sorted(set(rules) - set(RULE_POLICY_DEFAULTS), key=str)
    if unknown:
        raise ValueError(f"policies.yaml: unknown rule policies: {', '.join(map(str, unknown))}")
    merged = {
        key: _strict_bool(rules.get(key, default), f"policies.yaml: rules.{key}")
        for key, default in RULE_POLICY_DEFAULTS.items()
    }
    # Cosmetic sub-features are unreachable when the cosmetic gate itself is
    # off (_normalize_line returns before normalize_cosmetic runs). The remove
    # action is also unreachable when inline-style rules are disabled. Reject
    # these contradictory combinations instead of silently masking switches.
    dependent: list[str] = []
    if not merged["allow_abp_cosmetic"]:
        dependent.extend(
            name for name in (
                "allow_abp_snippets", "allow_extended_css",
                "allow_abp_inline_styles", "allow_abp_remove_action",
            ) if merged[name]
        )
    elif not merged["allow_abp_inline_styles"] and merged["allow_abp_remove_action"]:
        dependent.append("allow_abp_remove_action")
    # These two switches used to let non-ABP lines through: with them off,
    # normalization returned hosts-file entries and HTML error-page lines
    # verbatim, so they were published as rules. Such lines are never valid ABP
    # syntax, so the setting is refused instead of emitting invalid output.
    for name in ("reject_hosts_format", "reject_html_error_pages"):
        if not merged[name]:
            raise ValueError(
                f"policies.yaml: rules.{name} cannot be false; the builder would publish "
                "non-ABP lines as filter rules"
            )
    if dependent:
        if not merged["allow_abp_cosmetic"]:
            explanation = "have no effect unless rules.allow_abp_cosmetic is true"
        else:
            explanation = "has no effect unless rules.allow_abp_inline_styles is true"
        raise ValueError(
            "policies.yaml: rules."
            + ", rules.".join(dependent)
            + f" {explanation}"
        )
    return merged


@lru_cache(maxsize=1)
def load_rule_policy() -> dict[str, bool]:
    """Load rule-processing switches that control normalization."""
    return _rule_policy(_load_policy())


def load_config() -> BuildConfig:
    if not SOURCE_REGISTRY.is_file():
        raise FileNotFoundError(f"Missing source registry: {SOURCE_REGISTRY}")
    policy = _load_policy()
    # Validate `rules:` now. Previously a bad switch only surfaced as a
    # traceback inside normalize_rule(), after every source was downloaded.
    _rule_policy(policy)
    source_data = _load_yaml_file(SOURCE_REGISTRY, "sources.yaml")
    if not isinstance(source_data, dict):
        raise ValueError("sources.yaml: top level must be an object")
    _reject_unknown_keys(source_data, SOURCES_TOP_LEVEL_KEYS, "sources.yaml")
    if "version" in source_data:
        version = _strict_int(source_data["version"], "sources.yaml: version")
        if version != SOURCE_SCHEMA_VERSION:
            raise ValueError(
                f"sources.yaml: unsupported version {version!r} (expected {SOURCE_SCHEMA_VERSION})"
            )
    raw_sources = source_data.get("sources")
    if not isinstance(raw_sources, list):
        raise ValueError("sources.yaml: 'sources' must be a list")

    sources: list[Source] = []
    seen: set[str] = set()
    seen_names: set[str] = set()
    for index, item in enumerate(raw_sources):
        if not isinstance(item, dict):
            raise ValueError(f"sources.yaml: source #{index + 1} is not an object")
        # A misspelled `required`/`enabled` would otherwise be ignored and
        # silently turn a health gate off.
        _reject_unknown_keys(item, SOURCE_ITEM_KEYS, f"sources.yaml: source #{index + 1}")
        name = _strict_str(item.get("name", ""), f"sources.yaml: source #{index + 1}.name")
        url = _strict_str(item.get("url", ""), f"sources.yaml: source #{index + 1}.url", strip=False)
        category = _strict_str(
            item.get("category", "uncategorized"),
            f"sources.yaml: source #{index + 1}.category",
        )
        if not name or not valid_url(url):
            raise ValueError(f"sources.yaml: invalid source #{index + 1}: {name or url}")
        url = canonical_url(url)
        if url in seen:
            raise ValueError(f"sources.yaml: duplicate canonical URL: {url}")
        name_key = name.casefold()
        if name_key in seen_names:
            raise ValueError(f"sources.yaml: duplicate source name: {name}")
        seen_names.add(name_key)
        seen.add(url)
        enabled = _strict_bool(item.get("enabled", True), f"sources.yaml: source #{index + 1}.enabled")
        priority = _strict_int(item.get("priority", 999999), f"sources.yaml: source #{index + 1}.priority")
        required = _strict_bool(item.get("required", False), f"sources.yaml: source #{index + 1}.required")
        trusted = _strict_bool(
            item.get("trusted_abp_features", False),
            f"sources.yaml: source #{index + 1}.trusted_abp_features",
        )
        if required and not enabled:
            raise ValueError(f"sources.yaml: source #{index + 1} cannot be required and disabled")
        sources.append(Source(
            name=name,
            url=url,
            category=category or "uncategorized",
            enabled=enabled,
            priority=priority,
            required=required,
            trusted_abp_features=trusted,
        ))

    sources = [s for s in sources if s.enabled]
    sources.sort(key=lambda s: (s.priority, s.name.casefold(), s.name, s.url))

    health = policy.get("source_health", {})
    if not isinstance(health, dict):
        raise ValueError("policies.yaml: source_health must be an object")
    _reject_unknown_keys(health, POLICY_SECTION_KEYS["source_health"], "policies.yaml: source_health")
    ratio = _strict_float(health.get("minimum_success_ratio", DEFAULT_MINIMUM_SUCCESS_RATIO), "policies.yaml: minimum_success_ratio")
    if not 0 <= ratio <= 1:
        raise ValueError("policies.yaml: minimum_success_ratio must be between 0 and 1")

    max_rule_length, max_include_depth, max_download_bytes, max_total_download_bytes, max_total_sources, total_timeout = _policy_limits(policy)
    history = policy.get("history", {})
    if not isinstance(history, dict):
        raise ValueError("policies.yaml: history must be an object")
    _reject_unknown_keys(history, POLICY_SECTION_KEYS["history"], "policies.yaml: history")
    history_retention = _positive_int(history.get("retention", DEFAULT_HISTORY_RETENTION), "policies.yaml: history.retention")

    anomaly = policy.get("anomaly_detection", {})
    if not isinstance(anomaly, dict):
        raise ValueError("policies.yaml: anomaly_detection must be an object")
    _reject_unknown_keys(anomaly, POLICY_SECTION_KEYS["anomaly_detection"], "policies.yaml: anomaly_detection")
    anomaly_enabled = _strict_bool(anomaly.get("enabled", True), "policies.yaml: anomaly_detection.enabled")
    byte_change = _strict_float(anomaly.get("max_bytes_change_ratio", DEFAULT_ANOMALY_MAX_BYTES_CHANGE_RATIO), "policies.yaml: max_bytes_change_ratio")
    rule_change = _strict_float(anomaly.get("max_rule_count_change_ratio", DEFAULT_ANOMALY_MAX_RULE_COUNT_CHANGE_RATIO), "policies.yaml: max_rule_count_change_ratio")
    rejection_change = _strict_float(anomaly.get("max_rejection_rate_change", DEFAULT_ANOMALY_MAX_REJECTION_RATE_CHANGE), "policies.yaml: max_rejection_rate_change")
    if not 0 <= byte_change <= 10 or not 0 <= rule_change <= 10 or not 0 <= rejection_change <= 1:
        raise ValueError("policies.yaml: invalid anomaly thresholds")
    anomaly_config = {
        "enabled": anomaly_enabled,
        "max_bytes_change_ratio": byte_change,
        "max_rule_count_change_ratio": rule_change,
        "max_rejection_rate_change": rejection_change,
        "min_lines": _positive_int(anomaly.get("min_lines", DEFAULT_ANOMALY_MIN_LINES), "policies.yaml: anomaly_detection.min_lines"),
        "fail_on_warning": _strict_bool(anomaly.get("fail_on_warning", False), "policies.yaml: anomaly_detection.fail_on_warning"),
    }
    quality = policy.get("source_quality", {})
    if not isinstance(quality, dict):
        raise ValueError("policies.yaml: source_quality must be an object")
    _reject_unknown_keys(quality, POLICY_SECTION_KEYS["source_quality"], "policies.yaml: source_quality")
    warn_rate = _strict_float(quality.get("warn_rejection_rate", DEFAULT_SOURCE_QUALITY["warn_rejection_rate"]), "policies.yaml: source_quality.warn_rejection_rate")
    critical_rate = _strict_float(quality.get("critical_rejection_rate", DEFAULT_SOURCE_QUALITY["critical_rejection_rate"]), "policies.yaml: source_quality.critical_rejection_rate")
    if not 0 <= warn_rate <= critical_rate <= 1:
        raise ValueError("policies.yaml: source_quality requires 0 <= warn_rejection_rate <= critical_rejection_rate <= 1")
    quality_config = {
        "enabled": _strict_bool(quality.get("enabled", True), "policies.yaml: source_quality.enabled"),
        "min_lines": _positive_int(quality.get("min_lines", DEFAULT_SOURCE_QUALITY["min_lines"]), "policies.yaml: source_quality.min_lines"),
        "warn_rejection_rate": warn_rate,
        "critical_rejection_rate": critical_rate,
        "fail_on_critical": _strict_bool(quality.get("fail_on_critical", False), "policies.yaml: source_quality.fail_on_critical"),
    }
    return BuildConfig(
        tuple(sources),
        ratio,
        _strict_bool(health.get("fail_if_zero_sources", True), "policies.yaml: source_health.fail_if_zero_sources"),
        max_rule_length,
        max_include_depth,
        max_download_bytes,
        max_total_download_bytes,
        max_total_sources,
        total_timeout,
        anomaly_config,
        history_retention,
        quality_config,
    )


def remove_temporary_file(path: str | Path) -> None:
    """Best-effort removal of a temporary file. Never raises, so it cannot mask an error."""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def sha256_file(path: Path) -> str:
    """Stream-hash a file. Single shared implementation for fetch/merge/report."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_source_manifest(digest, config: BuildConfig) -> None:
    """Feed the ordered source manifest into `digest`.

    Includes `trusted_abp_features`: the flag changes which rules are
    accepted, so the Build-ID must change when it flips.
    """
    for source in config.sources:
        digest.update(
            f"{source.name}\0{source.url}\0{source.category}\0{source.priority}"
            f"\0{source.required}\0{source.trusted_abp_features}\n".encode()
        )


def source_manifest_sha256(config: BuildConfig) -> str:
    """Hash the ordered source manifest.

    Shared by the builder (to publish the manifest hash) and the validator
    (to confirm a generated list matches its declared sources.yaml).
    """
    h = hashlib.sha256()
    _hash_source_manifest(h, config)
    return h.hexdigest()


def build_identity(fingerprint: str, sorted_rules) -> str:
    """Build-ID: SHA-256 of the configuration fingerprint and the sorted rules.

    Shared by merge.py (which writes the identity) and validate.py (which
    recomputes it), so the formula cannot drift between the two. `sorted_rules`
    must already be in merge's deterministic output order.
    """
    return hashlib.sha256((fingerprint + "\n" + "\n".join(sorted_rules)).encode()).hexdigest()


def config_fingerprint(config: BuildConfig) -> str:
    """Hash the source manifest plus policy/custom-rules content for the Build-ID."""
    h = hashlib.sha256()
    _hash_source_manifest(h, config)
    for path in (POLICY_FILE, CUSTOM_RULES):
        if path.exists():
            h.update(path.read_bytes())
    return h.hexdigest()
