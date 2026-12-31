#!/usr/bin/env python3
"""Network fetching and !#include resolution for Filter-Lists."""
from __future__ import annotations

import concurrent.futures
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
import ipaddress
import re
import socket
import subprocess
import time
from pathlib import Path
from threading import Lock
from urllib.parse import urljoin, urlsplit

from config import BUILDER_VERSION, canonical_url, load_rule_policy, sha256_file, valid_url
from parser import clean_line

DOWNLOAD_TIMEOUT = 90
INCLUDE_TIMEOUT = 60
CURL_RETRIES = 5
MAX_REDIRECTS = 5
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
RETRYABLE_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}
INCLUDE_RE = re.compile(r"^\s*!#include\s+(.+?)\s*$", re.I)


class _AddressPinCache:
    """Thread-safe DNS pin cache with one resolver per host/port at a time."""

    def __init__(self):
        self._entries: dict[tuple[str, int], tuple[str | None, str]] = {}
        self._guard = Lock()
        self._key_locks: dict[tuple[str, int], Lock] = {}
        # Includes both the active resolver and callers already queued on its
        # lock. Keeping the count under _guard lets the final participant
        # discard the lock safely, even when every resolver attempt raises.
        self._key_lock_users: dict[tuple[str, int], int] = {}

    def get_or_resolve(
        self,
        key: tuple[str, int],
        resolver: Callable[[], tuple[str | None, str]],
    ) -> tuple[str | None, str]:
        with self._guard:
            cached = self._entries.get(key)
            if cached is not None:
                return cached
            key_lock = self._key_locks.get(key)
            if key_lock is None:
                key_lock = Lock()
                self._key_locks[key] = key_lock
            self._key_lock_users[key] = self._key_lock_users.get(key, 0) + 1

        # Different hosts may resolve in parallel; concurrent requests to the
        # same host share one result, including a cached resolution failure.
        # Count queued callers before acquiring the lock so an unexpected
        # resolver exception cannot remove a lock still referenced by waiters.
        try:
            with key_lock:
                with self._guard:
                    cached = self._entries.get(key)
                    if cached is not None:
                        return cached
                result = resolver()
                with self._guard:
                    self._entries[key] = result
                return result
        finally:
            with self._guard:
                remaining = self._key_lock_users[key] - 1
                if remaining:
                    self._key_lock_users[key] = remaining
                else:
                    self._key_lock_users.pop(key, None)
                    if self._key_locks.get(key) is key_lock:
                        self._key_locks.pop(key, None)


_ACTIVE_ADDRESS_PIN_CACHE: ContextVar[_AddressPinCache | None] = ContextVar(
    "active_address_pin_cache", default=None
)
# Reject IPv6 transition/translation formats even on Python versions whose
# ipaddress tables classify some of them as globally reachable. These ranges
# can carry an embedded IPv4 destination and are not ordinary public unicast
# endpoints for this fetcher's SSRF policy.
_NON_PUBLIC_IPV6_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),  # well-known NAT64 prefix
    ipaddress.ip_network("64:ff9b:1::/48"),  # local-use NAT64 prefix
    ipaddress.ip_network("2001::/32"),  # Teredo
    ipaddress.ip_network("2001:20::/28"),  # ORCHIDv2 identifiers are not routable endpoints
    ipaddress.ip_network("2002::/16"),  # 6to4
)


def _curl_size_limit_status_from_output(version_output: str) -> tuple[bool, str]:
    """Check whether curl enforces --max-filesize on unknown-size streams."""
    lines = version_output.splitlines()
    first_line = lines[0] if lines else ""
    match = re.match(r"^curl\s+(\d+)\.(\d+)\.(\d+)(?:\s|$)", first_line)
    if not match:
        return False, "curl-version-unrecognized"
    version = tuple(int(part) for part in match.groups())
    if version < (8, 4, 0):
        rendered = ".".join(str(part) for part in version)
        return False, f"curl-version-too-old: {rendered}; curl >= 8.4.0 is required for safe download-size limits"
    return True, ""


@lru_cache(maxsize=1)
def _curl_stream_size_limit_status() -> tuple[bool, str]:
    """Require curl 8.4+, which enforces --max-filesize on unknown-size streams."""
    try:
        process = subprocess.run(
            ["curl", "--disable", "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=5,
        )
    except subprocess.TimeoutExpired:
        return False, "curl-version-check-timeout"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"curl-version-check-failed: {exc}"
    if process.returncode:
        return False, "curl-version-check-failed"
    return _curl_size_limit_status_from_output(process.stdout)


# `\b` keeps `<header`/`<htmlfoo` from matching. The status-line branch needs
# `[0-9.]+` so HTTP/1.1 and HTTP/2 error bodies are both recognized. The
# streaming scanner strips horizontal whitespace and a UTF-8 BOM first, so a
# bytes regex avoids decoding every line of a large downloaded list.
HTML_ERROR_PAGE_RE = re.compile(
    rb"^(?:<!doctype\b|<html\b|<head\b|<body\b|HTTP/[0-9.]+\s+[45]\d\d)",
    re.I,
)
HTML_LINE_BREAK_RE = re.compile(rb"[\r\n]")
# UTF-8 encodings of the characters stripped by str.strip()/clean_line(),
# plus the BOM that clean_line removes explicitly. The same sequence table
# builds the matcher and its partials, so split multi-byte prefixes can be
# completed across reads without drifting from the full-match character set.
_CLEAN_LINE_PREFIX_SEQUENCES = (
    b"\xc2\x85", b"\xc2\xa0", b"\xe1\x9a\x80",
    *(b"\xe2\x80" + bytes((value,)) for value in (*range(0x80, 0x8B), 0xA8, 0xA9, 0xAF)),
    b"\xe2\x81\x9f", b"\xe3\x80\x80", b"\xef\xbb\xbf",
)
_CLEAN_LINE_PREFIX_PARTIALS = frozenset(
    sequence[:index]
    for sequence in _CLEAN_LINE_PREFIX_SEQUENCES
    for index in range(1, len(sequence))
)
_CLEAN_LINE_PREFIX_RE = re.compile(
    rb"^(?:[\x09-\x0d\x1c-\x20]|"
    + b"|".join(re.escape(sequence) for sequence in _CLEAN_LINE_PREFIX_SEQUENCES)
    + rb")+"
)


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The parsed address when `host` is an IP literal, else None (a DNS name)."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_public_unicast(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return whether an address is ordinary public unicast.

    `ipaddress.is_global` alone is insufficient: it is true for multicast
    addresses, and its special-range tables can vary across Python releases.
    Explicitly reject reserved/multicast addresses and IPv6 transition,
    translation, or special-purpose formats that are not routable endpoints.
    """
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        # Zone identifiers are for scoped interfaces, not ordinary public
        # unicast endpoints. Some runtimes still classify a global address
        # with a scope suffix as global, so reject the suffix explicitly.
        if address.scope_id is not None or address.ipv4_mapped is not None:
            return False
        if any(address in network for network in _NON_PUBLIC_IPV6_NETWORKS):
            return False
    return True


def _public_address_for_url(url: str) -> tuple[str | None, str]:
    """Resolve a fetch target and reject non-public unicast before curl connects.

    The returned address is also pinned with curl --resolve so a DNS answer
    cannot change between validation and the actual connection. Every resolved
    address must be public unicast; mixed public/unsafe DNS answers are rejected
    rather than choosing a potentially unsafe address.
    """
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None, "invalid-fetch-url"
        port = parsed.port if parsed.port is not None else _default_port(parsed.scheme)
        host = parsed.hostname
    except ValueError as exc:
        return None, f"invalid-fetch-url: {exc}"

    literal = _ip_literal(host)
    if literal is not None:
        if not _is_public_unicast(literal):
            return None, "blocked-non-public-address"
        return literal.compressed, ""

    cache_key = (host, port)

    def resolve() -> tuple[str | None, str]:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, ValueError) as exc:
            # ValueError covers UnicodeError from resolver inputs that cannot
            # be encoded/validated as DNS names (for example `a..example`).
            # Such inputs are failures, not exceptions outside this contract.
            return None, f"dns-resolution-failed: {exc}"

        addresses: list[str] = []
        for info in infos:
            candidate = info[4][0]
            if candidate not in addresses:
                addresses.append(candidate)
        if not addresses:
            return None, "dns-resolution-empty"

        parsed_addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for candidate in addresses:
            try:
                parsed_candidate = ipaddress.ip_address(candidate)
            except ValueError:
                return None, "dns-resolution-invalid-address"
            if not _is_public_unicast(parsed_candidate):
                return None, "blocked-non-public-address"
            parsed_addresses.append(parsed_candidate)

        # Prefer IPv4 when available for broad runner compatibility; otherwise
        # use the first validated address returned by the resolver.
        parsed_addresses.sort(key=lambda addr: (addr.version != 4, addr.compressed))
        return parsed_addresses[0].compressed, ""

    # A helper call outside a download/collection is intentionally uncached:
    # it has no operation lifetime to attach a pin to. `download()` creates a
    # temporary cache when called standalone, while collect_sources() supplies
    # one shared cache to all of its download workers.
    cache = _ACTIVE_ADDRESS_PIN_CACHE.get()
    if cache is None:
        return resolve()
    return cache.get_or_resolve(cache_key, resolve)


def _resolve_arg(host: str, port: int, address: str) -> str:
    if ":" in address:
        address = f"[{address}]"
    return f"{host}:{port}:{address}"


def _header_blocks(headers: Path) -> list[list[str]]:
    """Return the dumped response-header blocks as lists of lines, newest last.

    curl normally writes one block because redirect following is disabled, but
    an interim response such as ``100 Continue`` can add an earlier one, so the
    callers walk the blocks backwards.
    """
    try:
        raw = headers.read_text(encoding="iso-8859-1", errors="replace")
    except OSError:
        return []
    return [block.splitlines() for block in re.split(r"\r?\n\r?\n", raw)]


def _response_content_encodings_from(blocks: list[list[str]]) -> list[str]:
    """Return Content-Encoding values from the final HTTP response block."""
    for lines in reversed(blocks):
        if not lines or not lines[0].upper().startswith("HTTP/"):
            continue
        encodings: list[str] = []
        for line in lines[1:]:
            key, separator, value = line.partition(":")
            if separator and key.strip().lower() == "content-encoding":
                encodings.append(value.strip().lower())
        return encodings
    return []


def _redirect_location_from(blocks: list[list[str]]) -> str | None:
    """Return Location only from the final HTTP response header block.

    An interim response (for example 100 Continue) may carry unrelated
    headers. Falling back to its Location when the final response has none
    would make the redirect target ambiguous and could bypass hop validation.
    """
    for lines in reversed(blocks):
        if not lines or not lines[0].upper().startswith("HTTP/"):
            continue
        for line in reversed(lines[1:]):
            key, separator, value = line.partition(":")
            if separator and key.strip().casefold() == "location":
                return value.strip() or None
        return None
    return None


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _retry_delay(headers: Path, fallback: float) -> float:
    """Honor a final response's Retry-After header, else use exponential backoff."""
    for lines in reversed(_header_blocks(headers)):
        if not lines or not lines[0].upper().startswith("HTTP/"):
            continue
        for line in lines[1:]:
            key, separator, value = line.partition(":")
            if not separator or key.strip().casefold() != "retry-after":
                continue
            value = value.strip()
            if value.isdecimal():
                return float(value)
            try:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return fallback
        break
    return fallback


class DownloadResult(tuple):
    """Three-item download result with the final URL retained as metadata.

    Keep tuple iteration/equality compatible with existing callers that unpack
    ``(ok, reason, transferred_bytes)`` while exposing the effective response
    URL so relative includes are resolved against the resource that supplied
    the content, including after one or more redirects.
    """

    effective_url: str

    def __new__(
        cls,
        ok: bool,
        reason: str,
        transferred_bytes: int,
        effective_url: str,
    ):
        result = super().__new__(cls, (ok, reason, transferred_bytes))
        result.effective_url = effective_url
        return result


def download(url: str, output: Path, timeout: int, max_download_bytes: int) -> DownloadResult:
    """Download one source with byte-accounted retries and SSRF-safe redirects.

    Each curl attempt is a separate process so bytes received before a timeout
    remain charged to the per-source and global budgets even when a later retry
    overwrites the partial output file. Redirects are still handled one hop at
    a time, with every destination validated before the next network request.
    """
    timeout = max(1, int(timeout))
    headers = output.with_suffix(output.suffix + ".headers")
    # An output path can be reused by callers. Remove artifacts from an earlier
    # attempt before URL validation or local curl capability checks, otherwise
    # a stale body could be counted as transferred bytes and an old header
    # sidecar could survive an invalid-URL early return.
    try:
        output.unlink(missing_ok=True)
        headers.unlink(missing_ok=True)
    except OSError as cleanup_error:
        return DownloadResult(False, f"output-cleanup-failed: {cleanup_error}", 0, url)
    try:
        current_url = canonical_url(url)
    except ValueError as exc:
        # Invalid URLs (including malformed internationalized hostnames) are
        # data-level fetch failures, not exceptions that escape the worker.
        return DownloadResult(False, f"invalid-fetch-url: {exc}", 0, url)
    redirects = 0
    transferred_bytes = 0

    def discard_partial() -> None:
        nonlocal transferred_bytes
        transferred_bytes += _file_size(output)
        output.unlink(missing_ok=True)

    def fail(reason: str, *, attempt_counted: bool = False) -> DownloadResult:
        if attempt_counted:
            output.unlink(missing_ok=True)
        else:
            discard_partial()
        return DownloadResult(False, reason, transferred_bytes, current_url)

    # Collection workers arrive with their collection cache already active.
    # A direct download gets a short-lived cache of its own: redirects/retries
    # reuse the validated pin, but a later download must resolve DNS again.
    cache_token = None
    if _ACTIVE_ADDRESS_PIN_CACHE.get() is None:
        cache_token = _ACTIVE_ADDRESS_PIN_CACHE.set(_AddressPinCache())

    try:
        curl_supported, curl_error = _curl_stream_size_limit_status()
        if not curl_supported:
            return fail(curl_error)
        # The local curl capability check is outside the network deadline.
        deadline = time.monotonic() + timeout

        while True:
            try:
                parsed = urlsplit(current_url)
                host = parsed.hostname
                port = parsed.port if parsed.port is not None else _default_port(parsed.scheme)
                if not host or parsed.scheme not in {"http", "https"}:
                    return fail("invalid-fetch-url")
            except ValueError as exc:
                return fail(f"invalid-fetch-url: {exc}")

            address, resolution_error = _public_address_for_url(current_url)
            if resolution_error:
                return fail(resolution_error if redirects == 0 else f"redirect-{resolution_error}")

            retry = 0
            while True:
                remaining = int(deadline - time.monotonic())
                if remaining <= 0:
                    return fail("global-timeout")

                # Every attempt gets only the budget left after all earlier
                # attempts and redirect bodies. Failed partial responses count
                # even though curl's next attempt starts a fresh output file.
                remaining_bytes = max_download_bytes - transferred_bytes
                if remaining_bytes <= 0:
                    return fail("download-size-limit-exceeded")

                connect_timeout = min(20, remaining)
                command = [
                    # Do not let a user's ~/.curlrc or CURL_HOME config alter
                    # the pinned destination, redirect policy, or byte limits.
                    # URL globbing must also be disabled: literal brackets/braces
                    # in a source path or query are data, not multiple transfers.
                    "curl", "--disable", "--globoff", "--fail", "--silent", "--show-error",
                    "--connect-timeout", str(connect_timeout), "--max-time", str(remaining),
                    "--max-filesize", str(remaining_bytes),
                    # `--compressed` makes curl decompress after checking the
                    # encoded Content-Length, so a tiny gzip response can
                    # expand far beyond `--max-filesize`. Request identity
                    # encoding and never auto-decompress: output bytes then
                    # remain bounded, and a server that ignores this request
                    # fails text validation.
                    "--header", "Accept-Encoding: identity",
                    "--noproxy", "*",
                    "--proto", "=http,https",
                    "--max-redirs", "0",
                    "--dump-header", str(headers),
                    "--write-out", "%{http_code} %{size_download}",
                    "--user-agent", f"filter-lists-builder/{BUILDER_VERSION}",
                ]
                if _ip_literal(host) is None:
                    command.extend(["--resolve", _resolve_arg(host, port, address)])
                command.extend(["--output", str(output), current_url])

                # curl's internal --retry loop replaces partial output between
                # attempts, hiding bytes consumed by earlier attempts. Run one
                # transfer per process so %{size_download} can be charged before
                # deciding whether another request fits inside the budget.
                output.unlink(missing_ok=True)
                headers.unlink(missing_ok=True)
                try:
                    proc = subprocess.run(
                        command,
                        text=True,
                        capture_output=True,
                        timeout=remaining + 5,
                    )
                except subprocess.TimeoutExpired:
                    transferred_bytes += _file_size(output)
                    output.unlink(missing_ok=True)
                    return DownloadResult(False, "global-timeout", transferred_bytes, current_url)
                except OSError as exc:
                    return fail(str(exc))

                parts = (proc.stdout or "").strip().split()
                try:
                    status = int(parts[0]) if parts else 0
                except ValueError:
                    status = 0
                try:
                    reported_bytes = int(float(parts[1])) if len(parts) > 1 else 0
                except (ValueError, OverflowError):
                    reported_bytes = 0
                # Mocks and older test fixtures may only provide the HTTP code;
                # the file size is also a safe lower bound on bytes received.
                attempt_bytes = max(reported_bytes, _file_size(output))
                transferred_bytes += attempt_bytes

                retryable = (
                    proc.returncode == 28
                    or proc.returncode == 7  # --retry-connrefused semantics
                    or (proc.returncode == 22 and status in RETRYABLE_HTTP_STATUSES)
                )
                if proc.returncode and retryable and retry < CURL_RETRIES:
                    delay = _retry_delay(headers, float(min(1 << retry, 600)))
                    output.unlink(missing_ok=True)
                    remaining_after_transfer = deadline - time.monotonic()
                    if remaining_after_transfer <= delay:
                        return DownloadResult(False, "global-timeout", transferred_bytes, current_url)
                    if delay > 0:
                        time.sleep(delay)
                    retry += 1
                    continue

                if proc.returncode:
                    return fail(proc.stderr.strip() or f"curl exit {proc.returncode}", attempt_counted=True)

                if not status:
                    return fail("invalid-http-status", attempt_counted=True)

                # Parse the dumped header blocks once per attempt; redirect and
                # content-encoding checks both inspect the final response block.
                blocks = _header_blocks(headers)

                if status in REDIRECT_STATUSES:
                    location = _redirect_location_from(blocks)
                    output.unlink(missing_ok=True)
                    if not location:
                        return fail("redirect-missing-location", attempt_counted=True)
                    redirects += 1
                    if redirects > MAX_REDIRECTS:
                        return fail("too-many-redirects", attempt_counted=True)
                    try:
                        next_url = urljoin(current_url, location)
                    except ValueError:
                        # urljoin rejects some malformed Location values, such
                        # as an unclosed IPv6 bracket. Report a bad redirect.
                        return fail("redirect-invalid-url", attempt_counted=True)
                    if not valid_url(next_url):
                        return fail("redirect-invalid-url", attempt_counted=True)
                    current_url = canonical_url(next_url)
                    break

                # curl's --fail rejects 4xx/5xx, but it accepts other non-2xx
                # statuses such as 300 and 304. Never treat those response
                # bodies as filter-list content. A 206 response is also
                # incomplete unless a byte range was explicitly requested.
                if status == 206:
                    return fail("partial-content-response", attempt_counted=True)
                if not 200 <= status < 300:
                    return fail(f"unexpected-http-status: {status}", attempt_counted=True)

                encodings = _response_content_encodings_from(blocks)
                if any(encoding != "identity" for encoding in encodings):
                    return fail("unsupported-content-encoding", attempt_counted=True)

                return DownloadResult(True, "", transferred_bytes, current_url)
            # A redirect starts a new hop with a fresh retry allowance.
    finally:
        try:
            headers.unlink(missing_ok=True)
        finally:
            if cache_token is not None:
                _ACTIVE_ADDRESS_PIN_CACHE.reset(cache_token)


def validate_download(
    path: Path,
    max_bytes: int,
    *,
    reject_html_error_pages: bool | None = None,
) -> tuple[bool, str]:
    try:
        size = path.stat().st_size
        if size < 20:
            return False, "too-small"
        if size > max_bytes:
            return False, "too-large"
        with path.open("rb") as handle:
            sample = handle.read(65536)
            if b"\x00" in sample:
                return False, "binary-data"
            if reject_html_error_pages is None:
                reject_html_error_pages = load_rule_policy()["reject_html_error_pages"]

            # Match parser.clean_line() when deciding whether a download is
            # semantically empty. bytes.strip() only recognizes ASCII whitespace
            # and would accept files made solely of Unicode spaces or UTF-8 BOMs.
            # Retain at most two trailing bytes while a multi-byte whitespace/BOM
            # sequence straddles a read boundary; once real content is seen no
            # further emptiness work is needed.
            content_prefix = bytearray()
            has_content = False

            def update_has_content(chunk: bytes) -> None:
                nonlocal has_content
                if has_content:
                    return
                candidate_source = bytes(content_prefix) + chunk if content_prefix else chunk
                leading = _CLEAN_LINE_PREFIX_RE.match(candidate_source)
                remainder = candidate_source[leading.end():] if leading else candidate_source
                if not remainder:
                    content_prefix.clear()
                elif remainder in _CLEAN_LINE_PREFIX_PARTIALS:
                    content_prefix[:] = remainder
                else:
                    content_prefix.clear()
                    has_content = True

            update_has_content(sample)

            # HTML/error markers can occur after arbitrarily long comment or
            # whitespace preambles. Keep only a short candidate prefix for the
            # current line, not an arbitrary prefix of the whole download. The
            # scan remains bounded to the existing 1 MiB reads and detects a
            # marker even when its bytes straddle two reads.
            html_line_prefix = bytearray()
            html_line_active = reject_html_error_pages

            def contains_html_error_prefix(chunk: bytes) -> bool:
                nonlocal html_line_active
                start = 0
                while start <= len(chunk):
                    # Text-mode readers elsewhere in the pipeline recognize
                    # LF, CRLF, and legacy CR-only line endings. Match that
                    # behavior here so an HTML marker after a CR-only comment
                    # preamble cannot hide inside what looks like one long line.
                    line_break_match = HTML_LINE_BREAK_RE.search(chunk, start)
                    line_break = line_break_match.start() if line_break_match else -1
                    end = len(chunk) if line_break < 0 else line_break
                    segment = chunk[start:end]
                    if html_line_active:
                        # Keep the raw candidate across reads so a multi-byte
                        # Unicode whitespace character split at the boundary
                        # can be recognized as a whole on the next chunk. The
                        # regex strips only exact UTF-8 whitespace/BOM sequences
                        # (not arbitrary bytes from those sequences), then the
                        # retained prefix stays capped at 128 bytes.
                        candidate_source = (
                            bytes(html_line_prefix) + segment
                            if html_line_prefix else segment
                        )
                        leading = _CLEAN_LINE_PREFIX_RE.match(candidate_source)
                        candidate_start = leading.end() if leading else 0
                        candidate = candidate_source[candidate_start:candidate_start + 128]
                        if HTML_ERROR_PAGE_RE.match(candidate):
                            return True
                        if len(candidate) >= 128:
                            # All recognized markers are line prefixes. Once
                            # 128 non-leading bytes have been seen, this line
                            # cannot become a match and needs no more storage.
                            html_line_prefix.clear()
                            html_line_active = False
                        else:
                            html_line_prefix[:] = candidate
                    if line_break < 0:
                        break
                    html_line_prefix.clear()
                    html_line_active = True
                    start = line_break + 1
                return False

            if html_line_active and contains_html_error_prefix(sample):
                return False, "html-or-error-page"

            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                if b"\x00" in chunk:
                    return False, "binary-data"
                update_has_content(chunk)
                if reject_html_error_pages and contains_html_error_prefix(chunk):
                    return False, "html-or-error-page"
            # A truncated multi-byte whitespace/BOM prefix is invalid UTF-8,
            # not an empty character sequence; leave it for strict source decode
            # to reject as malformed content rather than misclassifying it empty.
            if not has_content and content_prefix:
                has_content = True
            if not has_content:
                return False, "empty"
        return True, ""
    except OSError as exc:
        return False, str(exc)


def include_urls(path: Path, base_url: str) -> list[str]:
    result: list[str] = []
    try:
        # Stream the include scan instead of materializing a potentially
        # 50 MiB source plus all of its split-line objects at once. Use the
        # classifier's shared cleaner so BOMs after leading whitespace (or on
        # later lines) are handled exactly as they are during normalization.
        with path.open(encoding="utf-8-sig", errors="strict") as source:
            for raw in source:
                # Cheap substring gate on the raw line: nearly every line in a
                # 50 MiB list is not an include, so skip cleaning and the regex
                # for all of those. clean_line() only trims whitespace and BOMs
                # at the ends, which can neither create nor remove "!#", so
                # gating before cleaning is equivalent.
                if "!#" not in raw:
                    continue
                match = INCLUDE_RE.match(clean_line(raw))
                if not match:
                    continue
                try:
                    child = urljoin(base_url, match.group(1).strip())
                except ValueError:
                    # urljoin() can reject malformed authorities (for example,
                    # an unmatched IPv6 bracket). A bad include must not abort
                    # discovery of other valid includes in the same source.
                    continue
                if valid_url(child):
                    result.append(canonical_url(child))
    except (OSError, UnicodeError):
        # An unreadable or malformed source is rejected as a whole by the
        # analyzer. Do not traverse includes discovered before a later decode
        # error: those child fetches would come from a partially trusted file.
        return []
    return list(dict.fromkeys(result))


def collect_sources(
    source_urls: list[str],
    tmp: Path,
    started: float,
    workers: int,
    log,
    *,
    total_timeout: int,
    max_include_depth: int,
    max_download_bytes: int,
    max_total_download_bytes: int,
    max_total_sources: int,
) -> tuple[list[Path], dict]:
    # A dedicated cache belongs to this collection, not to the module. The
    # ContextVar is installed in each download worker below, keeping pins shared
    # across this build while isolating concurrent or subsequent collections.
    address_pin_cache = _AddressPinCache()

    def download_with_address_pin_cache(
        url: str,
        output: Path,
        timeout: int,
        request_limit: int,
    ) -> DownloadResult:
        token = _ACTIVE_ADDRESS_PIN_CACHE.set(address_pin_cache)
        try:
            return download(url, output, timeout, request_limit)
        finally:
            _ACTIVE_ADDRESS_PIN_CACHE.reset(token)

    files: list[Path] = []
    visited: set[str] = set()
    current = [(canonical_url(url), 0) for url in source_urls]
    sequence = 0
    deadline = started + total_timeout

    # A source is allowed to consume at most max_download_bytes. Bound the
    # initial worker count by that configured worst case; collect_sources then
    # applies a tighter reservation to every request before it is submitted.
    per_source_limit = min(max_download_bytes, max_total_download_bytes)
    max_parallel_by_budget = max(1, max_total_download_bytes // per_source_limit)
    parallelism = max(1, min(int(workers), max_parallel_by_budget))

    stats = {
        "requested": 0,
        "root_requested": len(source_urls),
        "successful": 0,
        "root_successful": 0,
        "failed": 0,
        "root_failed": 0,
        "included_references": 0,
        "total_download_bytes": 0,
        "max_total_download_bytes": max_total_download_bytes,
        "max_total_sources": max_total_sources,
        "max_parallel_by_budget": max_parallel_by_budget,
        "parallelism": parallelism,
        "failures": [],
        "results": [],
        "timed_out": False,
        "source_limit_reached": False,
        "budget_exhausted": False,
    }

    def record_failure(url: str, depth: int, reason: str, size: int, path: str | None) -> None:
        """Account for one failed source: counters, result record, failure list, log line."""
        stats["failed"] += 1
        if depth == 0:
            stats["root_failed"] += 1
        stats["results"].append({
            "url": url, "depth": depth, "status": "failed",
            "reason": reason, "bytes": size, "path": path,
        })
        if len(stats["failures"]) < 100:
            stats["failures"].append({"url": url, "reason": reason, "depth": depth})
        log(f"   [SKIP] {url[:110]} — {reason}")

    def record_unattempted(entries: list[tuple[str, int]], reason: str) -> None:
        """Record queued-but-never-attempted sources so accounting stays complete."""
        already_reported = {item.get("url") for item in stats["results"] if item.get("url")}
        for url, depth in entries:
            url = canonical_url(url)
            if url in already_reported:
                continue
            already_reported.add(url)
            record_failure(url, depth, reason, 0, None)

    # One executor is reused for every wave of every batch; creating a fresh
    # pool per wave wasted thread-pool setup on multi-wave builds. Wave sizes
    # never exceed `parallelism`, so one pool of that size covers all waves.
    with concurrent.futures.ThreadPoolExecutor(max_workers=parallelism) as pool:
        while current:
            if time.monotonic() >= deadline:
                stats["timed_out"] = True
                record_unattempted(current, "global-timeout")
                current = []
                break

            if len(visited) >= max_total_sources:
                # Includes may point back to an already visited source. Such
                # cycles have been handled; they must not turn a complete
                # traversal into a false source-limit failure.
                unvisited = []
                seen_current: set[str] = set()
                for url, depth in current:
                    key = canonical_url(url)
                    if key not in visited and key not in seen_current and valid_url(key):
                        seen_current.add(key)
                        unvisited.append((key, depth))
                if unvisited:
                    stats["source_limit_reached"] = True
                    record_unattempted(unvisited, "source-limit")
                current = []
                break

            batch: list[tuple[str, int]] = []
            deferred_by_source_limit: list[tuple[str, int]] = []
            for url, depth in current:
                key = canonical_url(url)
                if key in visited or not valid_url(key):
                    continue
                if len(visited) >= max_total_sources:
                    deferred_by_source_limit.append((key, depth))
                    continue
                visited.add(key)
                batch.append((key, depth))
            if not batch:
                if deferred_by_source_limit:
                    stats["source_limit_reached"] = True
                    record_unattempted(deferred_by_source_limit, "source-limit")
                current = []
                break

            log(f">> Download batch: {len(batch)} URL(s), workers={parallelism}")
            discovered_children: list[tuple[str, int]] = []

            # Schedule by worker capacity and an explicit per-request budget
            # reservation. A request is submitted only while its worst-case
            # allocation still fits in the budget left after both completed
            # transfers and all active reservations. The request itself is
            # capped at that allocation, so the global byte total can never be
            # exceeded by work already in flight.
            wave_start = 0
            reserved_download_bytes = 0
            while wave_start < len(batch):
                if time.monotonic() >= deadline:
                    stats["timed_out"] = True
                    break

                wave_size = min(parallelism, len(batch) - wave_start)
                wave = batch[wave_start:wave_start + wave_size]
                futures = {}
                scheduled_count = 0
                ordered_outcomes: list[
                    tuple[str, int, Path, bool, str, int, str] | None
                ] = [None] * len(wave)

                for submission_index, (url, depth) in enumerate(wave):
                    remaining_budget = (
                        max_total_download_bytes
                        - stats["total_download_bytes"]
                        - reserved_download_bytes
                    )
                    if remaining_budget <= 0:
                        # Active requests may still release part of their
                        # reservations when they finish below their caps. Do
                        # not declare the global budget exhausted until the
                        # completed wave has been accounted for.
                        break

                    # The final request near the boundary receives only what is
                    # still unreserved. curl's --max-filesize is set to this
                    # allocation rather than the larger per-source default.
                    request_limit = min(per_source_limit, remaining_budget)
                    reserved_download_bytes += request_limit
                    target = tmp / f"source-{sequence:06d}.txt"
                    sequence += 1
                    remaining = max(1, int(deadline - time.monotonic()))
                    timeout = min(INCLUDE_TIMEOUT if depth else DOWNLOAD_TIMEOUT, remaining)
                    try:
                        future = pool.submit(download_with_address_pin_cache, url, target, timeout, request_limit)
                    except Exception as exc:
                        # A submit-time failure must not leak its budget
                        # reservation or stall wave accounting.
                        reserved_download_bytes -= request_limit
                        record_failure(url, depth, f"submit-failed: {exc}", 0, str(target))
                        scheduled_count += 1
                        continue
                    futures[future] = (
                        submission_index, url, depth, target, request_limit
                    )
                    scheduled_count += 1

                if not futures:
                    if scheduled_count:
                        # Submissions were attempted but every one failed at
                        # submit time; release-driven bookkeeping already ran,
                        # so keep advancing through the batch instead of
                        # abandoning its remaining entries.
                        wave_start += scheduled_count
                        continue
                    break

                for future in concurrent.futures.as_completed(futures):
                    submission_index, url, depth, target, request_limit = futures[future]
                    effective_url = url
                    try:
                        download_result = future.result()
                        ok, error, transferred_bytes = download_result
                        effective_url = getattr(download_result, "effective_url", None) or url
                    except Exception as exc:
                        ok, error, transferred_bytes = False, str(exc), 0
                    reserved_download_bytes -= request_limit

                    # A failed transfer may already have deleted its partial
                    # output. Trust the byte count returned by download() in
                    # that case instead of reading a now-missing file.
                    size = max(transferred_bytes, _file_size(target))
                    if ok:
                        ok, validation_error = validate_download(target, request_limit)
                        error = validation_error or error
                    ordered_outcomes[submission_index] = (
                        url, depth, target, ok, error, size, effective_url
                    )

                # Network completion order must decide neither report order nor
                # output-file order. Process outcomes in deterministic submission
                # order even when downloads finish in the opposite order.
                for outcome in ordered_outcomes:
                    if outcome is None:
                        # No reservation remained for this entry. It remains
                        # pending and is accounted for below.
                        continue
                    url, depth, target, ok, error, size, effective_url = outcome

                    # Reservations make this check redundant for compliant
                    # transfers, but retain it as a hard backstop for a worker
                    # that reports more bytes than its allocation.
                    #
                    # Transferred bytes count against the budget whether or not
                    # the response was accepted. A downloaded HTML error page is
                    # a failed source, but its bytes still consumed bandwidth;
                    # previously only accepted files were added to
                    # `total_download_bytes`, so a wave of invalid responses
                    # could bypass `max_total_download_bytes` entirely. The
                    # original validation/transfer failure reason is preserved;
                    # only an otherwise-accepted source is relabelled
                    # "global-download-budget-exhausted".
                    if stats["total_download_bytes"] + size > max_total_download_bytes:
                        if ok:
                            error = "global-download-budget-exhausted"
                        ok = False
                        stats["budget_exhausted"] = True
                    stats["total_download_bytes"] += size

                    digest = None
                    if ok:
                        try:
                            digest = sha256_file(target)
                        except OSError as exc:
                            # A source that was downloaded and validated is not
                            # usable if its integrity digest cannot be read.
                            # Convert this into a normal source failure so the
                            # build reports it instead of aborting the pipeline.
                            ok = False
                            error = f"hash-error: {exc}"

                    if ok:
                        files.append(target)
                        stats["successful"] += 1
                        if depth == 0:
                            stats["root_successful"] += 1
                        stats["results"].append({
                            "url": url,
                            "depth": depth,
                            "status": "ok",
                            "bytes": size,
                            "sha256": digest,
                            "path": str(target),
                        })
                        log(f"   [OK] {url[:110]}")
                        if depth < max_include_depth:
                            # Relative !#include references are resolved against
                            # the final URL that served this body, not the original
                            # source URL that may have redirected elsewhere.
                            children = include_urls(target, effective_url)
                            stats["included_references"] += len(children)
                            discovered_children.extend((child, depth + 1) for child in children)
                    else:
                        record_failure(url, depth, error or "invalid response", size, str(target))
                        target.unlink(missing_ok=True)

                wave_start += scheduled_count

            # Network completion order must never decide which includes are visited
            # first. Without this stable ordering, a global source limit can make
            # identical builds choose different children depending on timing.
            discovered: dict[str, int] = {}
            for url, depth in discovered_children:
                key = canonical_url(url)
                if key not in discovered or depth < discovered[key]:
                    discovered[key] = depth
            next_batch = sorted(discovered.items(), key=lambda item: (item[1], item[0]))

            pending: list[tuple[str, int]] = batch[wave_start:]
            pending.extend(deferred_by_source_limit)
            pending.extend(next_batch)

            # Includes may refer back to a source already fetched in this
            # traversal. Such cycles are not pending work and must not turn an
            # exact-budget but otherwise complete build into a false failure.
            unvisited_next: list[tuple[str, int]] = []
            for url, depth in next_batch:
                # `discovered` already canonicalizes keys, as does `visited`.
                if url not in visited and valid_url(url):
                    unvisited_next.append((url, depth))

            # Every future in the batch has now completed, so all temporary
            # reservations have been released. Only actual transferred bytes
            # can now establish that eligible, unattempted work cannot fit.
            # Children already blocked by the source-count ceiling are not a
            # download-budget failure, even when the byte ceiling is also met.
            budget_pending = bool(batch[wave_start:]) or (
                bool(unvisited_next) and len(visited) < max_total_sources
            )
            if budget_pending and stats["total_download_bytes"] >= max_total_download_bytes:
                stats["budget_exhausted"] = True

            if stats["timed_out"]:
                record_unattempted(pending, "global-timeout")
                current = []
                break
            if stats["budget_exhausted"]:
                budget_unattempted = list(batch[wave_start:])
                source_limited = list(deferred_by_source_limit)
                if len(visited) >= max_total_sources:
                    source_limited.extend(unvisited_next)
                else:
                    budget_unattempted.extend(unvisited_next)
                record_unattempted(budget_unattempted, "global-download-budget-exhausted")
                if source_limited:
                    stats["source_limit_reached"] = True
                    record_unattempted(source_limited, "source-limit")
                current = []
                break
            if deferred_by_source_limit or (len(visited) >= max_total_sources and unvisited_next):
                stats["source_limit_reached"] = True
                record_unattempted(pending, "source-limit")
                current = []
                break

            current = unvisited_next

    stats["visited"] = len(visited)
    # `requested` is the complete success+failure accounting, including
    # queued sources that could not be attempted because of a global limit.
    stats["requested"] = stats["successful"] + stats["failed"]
    stats["included_successful"] = stats["successful"] - stats["root_successful"]
    stats["included_failed"] = stats["failed"] - stats["root_failed"]
    return files, stats

