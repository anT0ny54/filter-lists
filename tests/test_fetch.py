import functools
import gzip
import http.server
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fetch
from config import canonical_url
from fetch import collect_sources, include_urls, validate_download


from _helpers import curl_stream_limits_available


class FetchSecurityTests(unittest.TestCase):
    def test_private_literal_is_blocked_before_curl(self):
        address, reason = fetch._public_address_for_url("http://127.0.0.1:8080/list.txt")
        self.assertIsNone(address)
        self.assertEqual(reason, "blocked-non-public-address")

    def test_localhost_resolution_is_blocked(self):
        address, reason = fetch._public_address_for_url("http://localhost:8080/list.txt")
        self.assertIsNone(address)
        self.assertEqual(reason, "blocked-non-public-address")

    def test_multicast_and_ipv6_translation_literals_are_blocked(self):
        urls = (
            "http://224.0.0.1/list.txt",
            "http://[ff0e::1]/list.txt",
            "http://[64:ff9b::a9fe:a9fe]/list.txt",
            "http://[64:ff9b:1::a9fe:a9fe]/list.txt",
            "http://[2001:20::1]/list.txt",
            "http://[2001:0:a9fe:a9fe::1]/list.txt",
            "http://[2002:a9fe:a9fe::1]/list.txt",
            "http://[::ffff:8.8.8.8]/list.txt",
            # A scope/zone suffix must not turn an unusual scoped endpoint
            # into an accepted public-unicast literal.
            "http://[2606:4700:4700::1111%25lo]/list.txt",
        )
        for url in urls:
            with self.subTest(url=url):
                address, reason = fetch._public_address_for_url(url)
                self.assertIsNone(address)
                self.assertEqual(reason, "blocked-non-public-address")

    def test_dns_multicast_and_ipv6_translation_answers_are_blocked(self):
        cases = (
            ("multicast-v4.test", fetch.socket.AF_INET, ("224.0.0.1", 80)),
            ("multicast-v6.test", fetch.socket.AF_INET6, ("ff0e::1", 80, 0, 0)),
            ("nat64.test", fetch.socket.AF_INET6, ("64:ff9b::a9fe:a9fe", 80, 0, 0)),
            ("orchid-v6.test", fetch.socket.AF_INET6, ("2001:20::1", 80, 0, 0)),
        )
        for host, family, sockaddr in cases:
            with self.subTest(host=host), patch.object(
                fetch.socket, "getaddrinfo",
                return_value=[(family, fetch.socket.SOCK_STREAM, 6, "", sockaddr)],
            ):
                address, reason = fetch._public_address_for_url(f"http://{host}/list.txt")
            self.assertIsNone(address)
            self.assertEqual(reason, "blocked-non-public-address")

    def test_validate_download_detects_html_after_unicode_whitespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unicode-whitespace-error-page.txt"
            path.write_bytes("\u00a0<!doctype html>\n||ads.example^\n".encode("utf-8"))

            ok, reason = validate_download(path, 1024, reject_html_error_pages=True)

        self.assertFalse(ok)
        self.assertEqual(reason, "html-or-error-page")

    def test_validate_download_detects_html_when_unicode_whitespace_crosses_read_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "split-unicode-whitespace-error-page.txt"
            boundary = 65_536 + 1024 * 1024
            preamble = b"!" + (b"x" * (boundary - 3)) + b"\n"
            self.assertEqual(len(preamble), boundary - 1)
            # Split the two-byte UTF-8 encoding of NO-BREAK SPACE across reads.
            path.write_bytes(preamble + b"\xc2\xa0<!doctype html>\n||ads.example^\n")

            ok, reason = validate_download(path, 3 * 1024 * 1024, reject_html_error_pages=True)

        self.assertFalse(ok)
        self.assertEqual(reason, "html-or-error-page")

    def test_validate_download_rejects_unicode_whitespace_and_bom_only_files(self):
        cases = {
            "non-breaking-space": "\u00a0".encode("utf-8") * 12,
            "em-space": "\u2003".encode("utf-8") * 8,
            "bom-only": b"\xef\xbb\xbf" * 8,
            "mixed-whitespace-and-bom": (" \ufeff\u00a0\u2003".encode("utf-8") * 3),
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, content in cases.items():
                with self.subTest(name=name):
                    path = Path(tmp) / f"{name}.txt"
                    path.write_bytes(content)
                    for reject_html in (True, False):
                        with self.subTest(reject_html=reject_html):
                            self.assertEqual(
                                validate_download(
                                    path, 1024, reject_html_error_pages=reject_html
                                ),
                                (False, "empty"),
                            )

    def test_validate_download_tracks_split_unicode_whitespace_when_checking_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "split-unicode-whitespace-only.txt"
            # End the 64 KiB sample with the first byte of NO-BREAK SPACE;
            # complete the code point in the first 1 MiB streaming read.
            sample = (b" " * (65_536 - 1)) + b"\xc2"
            self.assertEqual(len(sample), 65_536)
            path.write_bytes(sample + b"\xa0" + (b" " * (1024 * 1024 + 32)))

            ok, reason = validate_download(path, 2 * 1024 * 1024)

        self.assertFalse(ok)
        self.assertEqual(reason, "empty")

    def test_validate_download_accepts_content_after_split_unicode_whitespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "content-after-split-unicode-whitespace.txt"
            sample = (b" " * (65_536 - 1)) + b"\xc2"
            path.write_bytes(sample + b"\xa0||example.com^\n")

            ok, reason = validate_download(path, 1024 * 1024)

        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_validate_download_detects_html_after_cr_only_comment_preamble(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cr-only-error-page.txt"
            path.write_bytes(
                b"! benign preamble\r"
                + (b"! filler comment\r" * 128)
                + b"<!doctype html>\r<html>\r<body>\r||ads.example^\r"
            )

            ok, reason = validate_download(path, 1024 * 1024, reject_html_error_pages=True)

        self.assertFalse(ok)
        self.assertEqual(reason, "html-or-error-page")

    def test_validate_download_detects_html_after_large_comment_preamble(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "long-error-page.txt"
            path.write_bytes(
                b"! benign preamble\n"
                + (b"! filler comment\n" * 12_000)
                + b"<!doctype html>\n<html>\n<body>\n||ads.example^\n"
            )

            ok, reason = validate_download(path, 3 * 1024 * 1024, reject_html_error_pages=True)

        self.assertFalse(ok)
        self.assertEqual(reason, "html-or-error-page")

    def test_validate_download_resumes_html_scan_after_long_line_crosses_read_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "long-line-error-page.txt"
            path.write_bytes(
                b"! " + (b"x" * (1024 * 1024 + 20_000))
                + b"\n<!doctype html>\n<html>\n||ads.example^\n"
            )

            ok, reason = validate_download(path, 3 * 1024 * 1024, reject_html_error_pages=True)

        self.assertFalse(ok)
        self.assertEqual(reason, "html-or-error-page")

    def test_validate_download_detects_html_marker_split_across_read_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "split-marker-error-page.txt"
            marker_offset = 65_536 + 1024 * 1024 - 4
            preamble = b"!" + (b"x" * (marker_offset - 2)) + b"\n"
            path.write_bytes(preamble + b"<!doctype html>\n<html>\n||ads.example^\n")

            ok, reason = validate_download(path, 3 * 1024 * 1024, reject_html_error_pages=True)

        self.assertFalse(ok)
        self.assertEqual(reason, "html-or-error-page")

    def test_validate_download_streams_large_file_in_bounded_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.txt"
            path.write_bytes(b"||example.com^\n" + (b"x" * (2 * 1024 * 1024)))
            read_sizes = []
            original_open = Path.open

            class TrackingReader:
                def __init__(self, handle):
                    self.handle = handle

                def __enter__(self):
                    return self

                def __exit__(self, *exc_info):
                    self.handle.close()
                    return False

                def read(self, size=-1):
                    read_sizes.append(size)
                    return self.handle.read(size)

            def tracking_open(candidate, *args, **kwargs):
                handle = original_open(candidate, *args, **kwargs)
                return TrackingReader(handle) if candidate == path else handle

            with patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read")), \
                    patch.object(Path, "open", new=tracking_open):
                ok, reason = validate_download(path, 3 * 1024 * 1024)

        self.assertTrue(ok)
        self.assertEqual(reason, "")
        self.assertGreaterEqual(len(read_sizes), 3)
        self.assertTrue(all(0 < size <= 1024 * 1024 for size in read_sizes), read_sizes)

    def test_mixed_public_private_dns_answer_is_blocked(self):
        with patch.object(fetch.socket, "getaddrinfo", return_value=[
            (fetch.socket.AF_INET, fetch.socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
            (fetch.socket.AF_INET, fetch.socket.SOCK_STREAM, 6, "", ("10.0.0.1", 80)),
        ]):
            address, reason = fetch._public_address_for_url("http://example.test/list.txt")
        self.assertIsNone(address)
        self.assertEqual(reason, "blocked-non-public-address")

    def test_curl_stream_size_limit_version_gate(self):
        version_cases = [
            ("curl 8.3.0 (x86_64-pc-linux-gnu)", False),
            ("curl 8.4.0 (x86_64-pc-linux-gnu)", True),
            ("curl unknown-version", False),
        ]
        for output, expected_supported in version_cases:
            with self.subTest(output=output):
                supported, _ = fetch._curl_size_limit_status_from_output(output)
                self.assertEqual(supported, expected_supported)

    def test_non_success_http_statuses_are_rejected(self):
        body = b"||example.com^\n! response body that must not be accepted\n"
        cases = [
            (206, "HTTP/1.1 206 Partial Content\r\n", "partial-content-response"),
            (300, "HTTP/1.1 300 Multiple Choices\r\n", "unexpected-http-status: 300"),
            (304, "HTTP/1.1 304 Not Modified\r\n", "unexpected-http-status: 304"),
        ]

        for status, header, expected_reason in cases:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "source.txt"
                headers = output.with_suffix(output.suffix + ".headers")
                response = type(
                    "Proc",
                    (),
                    {"returncode": 0, "stdout": str(status), "stderr": ""},
                )()

                def fake_run(_command, **_kwargs):
                    output.write_bytes(body)
                    headers.write_text(header + "\r\n", encoding="iso-8859-1")
                    return response

                with patch.object(fetch, "_curl_stream_size_limit_status", return_value=(True, "")), \
                     patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                     patch.object(fetch.subprocess, "run", side_effect=fake_run):
                    ok, reason, transferred = fetch.download(
                        "http://example.test/list.txt", output, 10, 1024
                    )

                self.assertFalse(ok)
                self.assertEqual(reason, expected_reason)
                self.assertEqual(transferred, len(body))
                self.assertFalse(output.exists())

    def test_idn_download_uses_the_same_ascii_host_for_dns_pin_and_curl(self):
        body = b"||example.com^\n! enough padding for validation\n"
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")
            observed = {}

            def resolve(url):
                observed["resolved_url"] = url
                return "93.184.216.34", ""

            def fake_run(command, **_kwargs):
                observed["command"] = command
                output.write_bytes(body)
                headers.write_text("HTTP/1.1 200 OK\r\n\r\n", encoding="iso-8859-1")
                return type("Proc", (), {"returncode": 0, "stdout": f"200 {len(body)}", "stderr": ""})()

            with patch.object(fetch, "_curl_stream_size_limit_status", return_value=(True, "")), \
                    patch.object(fetch, "_public_address_for_url", side_effect=resolve), \
                    patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, transferred = fetch.download(
                    "https://bücher.example/lists/main.txt", output, 10, 1024
                )

        self.assertTrue(ok, reason)
        self.assertEqual(transferred, len(body))
        self.assertEqual(
            observed["resolved_url"],
            "https://xn--bcher-kva.example/lists/main.txt",
        )
        command = observed["command"]
        self.assertEqual(command[:2], ["curl", "--disable"])
        self.assertIn("--globoff", command)
        self.assertIn(
            "xn--bcher-kva.example:443:93.184.216.34",
            command[command.index("--resolve") + 1],
        )
        self.assertEqual(command[-1], observed["resolved_url"])

    def test_nontransitional_idn_mapping_is_used_for_dns_and_curl(self):
        body = b"||example.com^\n! enough padding for validation\n"
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")
            observed = {}

            def resolve(host, port, *, type):
                observed["dns_host"] = host
                observed["dns_port"] = port
                return [(
                    fetch.socket.AF_INET,
                    type,
                    fetch.socket.IPPROTO_TCP,
                    "",
                    ("93.184.216.34", port),
                )]

            def fake_run(command, **_kwargs):
                observed["command"] = command
                output.write_bytes(body)
                headers.write_text("HTTP/1.1 200 OK\r\n\r\n", encoding="iso-8859-1")
                return type("Proc", (), {"returncode": 0, "stdout": f"200 {len(body)}", "stderr": ""})()

            with patch.object(fetch, "_curl_stream_size_limit_status", return_value=(True, "")), \
                    patch.object(fetch.socket, "getaddrinfo", side_effect=resolve) as resolver, \
                    patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, transferred = fetch.download(
                    "https://faß.de/list.txt", output, 10, 1024
                )

        self.assertTrue(ok, reason)
        self.assertEqual(transferred, len(body))
        resolver.assert_called_once_with("xn--fa-hia.de", 443, type=fetch.socket.SOCK_STREAM)
        self.assertEqual(observed["dns_host"], "xn--fa-hia.de")
        self.assertEqual(observed["dns_port"], 443)
        command = observed["command"]
        self.assertIn(
            "xn--fa-hia.de:443:93.184.216.34",
            command[command.index("--resolve") + 1],
        )
        self.assertEqual(command[-1], "https://xn--fa-hia.de/list.txt")

    def test_invalid_idn_fails_before_dns_or_curl_and_cleans_stale_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")
            output.write_text("stale body", encoding="utf-8")
            headers.write_text("stale headers", encoding="utf-8")
            with patch.object(fetch.socket, "getaddrinfo") as resolver, \
                    patch.object(fetch.subprocess, "run") as run:
                ok, reason, transferred = fetch.download(
                    "https://a\u200db.example/list.txt", output, 10, 1024
                )

        self.assertFalse(ok)
        self.assertTrue(reason.startswith("invalid-fetch-url"), reason)
        self.assertEqual(transferred, 0)
        resolver.assert_not_called()
        run.assert_not_called()
        self.assertFalse(output.exists())
        self.assertFalse(headers.exists())

    def test_download_fails_closed_when_curl_cannot_enforce_stream_size_limits(self):
        reason = "curl-version-too-old: 8.3.0; curl >= 8.4.0 is required for safe download-size limits"
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")
            output.write_bytes(b"stale body")
            headers.write_text("stale headers", encoding="utf-8")
            with patch.object(fetch, "_curl_stream_size_limit_status", return_value=(False, reason)), \
                 patch.object(fetch, "_public_address_for_url") as resolve, \
                 patch.object(fetch.subprocess, "run") as run:
                ok, actual_reason, transferred = fetch.download(
                    "http://example.test/list.txt", output, 10, 1024
                )
        self.assertFalse(ok)
        self.assertEqual(actual_reason, reason)
        self.assertEqual(transferred, 0)
        resolve.assert_not_called()
        run.assert_not_called()
        self.assertFalse(output.exists())
        self.assertFalse(headers.exists())

    def test_dns_resolution_preserves_an_explicit_zero_port(self):
        with patch.object(fetch.socket, "getaddrinfo", return_value=[
            (fetch.socket.AF_INET, fetch.socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
        ]) as resolver:
            address, reason = fetch._public_address_for_url("http://example.test:0/list.txt")
        self.assertEqual((address, reason), ("93.184.216.34", ""))
        resolver.assert_called_once_with("example.test", 0, type=fetch.socket.SOCK_STREAM)

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_download_preserves_an_explicit_zero_port_in_dns_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")
            response = type("Proc", (), {"returncode": 0, "stdout": "200", "stderr": ""})()

            def fake_run(command, **kwargs):
                output.write_text("||example.com^\n! enough padding for validation\n", encoding="utf-8")
                headers.write_text("HTTP/1.1 200 OK\r\n\r\n", encoding="iso-8859-1")
                self.assertIn("example.test:0:93.184.216.34", command)
                return response

            with patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                 patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, _ = fetch.download("http://example.test:0/list.txt", output, 10, 1024)

        self.assertTrue(ok, reason)

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_encoded_response_is_not_decompressed_past_download_budget(self):
        expanded = b"||example.com^\n" + (b"x" * (2 * 1024 * 1024))
        encoded = gzip.compress(expanded)
        observed_accept_encoding = []

        class GzipHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                observed_accept_encoding.append(self.headers.get("Accept-Encoding"))
                self.send_response(200)
                # Deliberately ignore the client's identity preference to model
                # a misconfigured or hostile server.
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GzipHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "encoded.txt"
                url = f"http://example.test:{server.server_port}/feed"
                with patch.object(fetch, "_public_address_for_url", return_value=("127.0.0.1", "")):
                    ok, reason, transferred = fetch.download(url, output, 10, 16 * 1024)
                self.assertFalse(ok)
                self.assertEqual(reason, "unsupported-content-encoding")
                self.assertEqual(observed_accept_encoding, ["identity"])
                self.assertEqual(transferred, len(encoded))
                self.assertLess(transferred, 16 * 1024)
                self.assertFalse(output.exists())
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_chunked_response_is_stopped_at_download_budget(self):
        payload = b"x" * (256 * 1024)

        class ChunkedHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for offset in range(0, len(payload), 1024):
                    chunk = payload[offset:offset + 1024]
                    try:
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        break

            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ChunkedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "chunked.txt"
                url = f"http://example.test:{server.server_port}/feed"
                with patch.object(fetch, "_public_address_for_url", return_value=("127.0.0.1", "")):
                    ok, reason, transferred = fetch.download(url, output, 10, 16 * 1024)
                self.assertFalse(ok, reason)
                self.assertIn("size", reason.lower())
                self.assertNotIn("curl-version-too-old", reason)
                self.assertLessEqual(transferred, 16 * 1024)
                self.assertFalse(output.exists())
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_download_exposes_effective_url_without_changing_tuple_contract(self):
        body = b"||example.com^\n! enough padding for validation\n"
        requested_url = "https://cdn.example/redirect/list.txt"
        final_url = "https://origin.example/lists/v2/main.txt"
        calls = []

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")

            def fake_run(command, **_kwargs):
                calls.append(command)
                if len(calls) == 1:
                    headers.write_text(
                        "HTTP/1.1 302 Found\r\n"
                        f"Location: {final_url}\r\n\r\n",
                        encoding="iso-8859-1",
                    )
                    return type("Proc", (), {"returncode": 0, "stdout": "302 0", "stderr": ""})()
                output.write_bytes(body)
                headers.write_text("HTTP/1.1 200 OK\r\n\r\n", encoding="iso-8859-1")
                return type(
                    "Proc", (),
                    {"returncode": 0, "stdout": f"200 {len(body)}", "stderr": ""},
                )()

            with patch.object(fetch, "_curl_stream_size_limit_status", return_value=(True, "")), \
                 patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                 patch.object(fetch.subprocess, "run", side_effect=fake_run):
                result = fetch.download(requested_url, output, 10, 1024)

        ok, reason, transferred = result
        self.assertTrue(ok, reason)
        self.assertEqual(transferred, len(body))
        self.assertEqual(len(result), 3)
        self.assertEqual(result, (True, "", len(body)))
        self.assertEqual(result.effective_url, final_url)
        self.assertEqual(len(calls), 2)

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_redirect_to_private_address_is_rejected_before_second_request(self):
        calls = []
        response = type("Proc", (), {"returncode": 0, "stdout": "302", "stderr": ""})()

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")

            def fake_run(command, **kwargs):
                calls.append(command)
                headers.write_text(
                    "HTTP/1.1 302 Found\r\n"
                    "Location: http://127.0.0.1/private\r\n"
                    "\r\n",
                    encoding="iso-8859-1",
                )
                return response

            with patch.object(
                fetch,
                "_public_address_for_url",
                side_effect=[("93.184.216.34", ""), (None, "blocked-non-public-address")],
            ), patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, transferred = fetch.download("http://example.test/start", output, 10, 1024)

        self.assertFalse(ok)
        self.assertEqual(reason, "redirect-blocked-non-public-address")
        self.assertEqual(transferred, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("--resolve", calls[0])
        self.assertIn("--noproxy", calls[0])
        self.assertNotIn("--location", calls[0])

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_failed_transfer_reports_bytes_from_deleted_partial_output(self):
        body = b"||example.com^\npartial transfer body"
        response = type(
            "Proc",
            (),
            {"returncode": 18, "stdout": "", "stderr": "curl: (18) partial file"},
        )()

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"

            def fake_run(command, **kwargs):
                output.write_bytes(body)
                return response

            with patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                 patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, transferred = fetch.download("http://example.test/list", output, 10, 1024)

        self.assertFalse(ok)
        self.assertEqual(reason, "curl: (18) partial file")
        self.assertEqual(transferred, len(body))
        self.assertFalse(output.exists())

    def test_retry_attempt_bytes_are_charged_before_the_next_request(self):
        """A retry must not erase the byte cost of the failed attempt."""
        attempts = []
        partial = b"A" * 20
        unavailable = b"B" * 12
        final_body = b"||example.com^\n! enough padding for validation\n"
        responses = [
            (28, f"200 {len(partial)}", "curl: (28) timed out", partial,
             "HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n"),
            (22, f"503 {len(unavailable)}", "curl: (22) server error", unavailable,
             "HTTP/1.1 503 Service Unavailable\r\nRetry-After: 0\r\n\r\n"),
            (0, f"200 {len(final_body)}", "", final_body,
             "HTTP/1.1 200 OK\r\n\r\n"),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")

            def fake_run(command, **_kwargs):
                attempts.append(command)
                code, stdout, stderr, body, response_headers = responses.pop(0)
                output.write_bytes(body)
                headers.write_text(response_headers, encoding="iso-8859-1")
                return type("Proc", (), {
                    "returncode": code, "stdout": stdout, "stderr": stderr,
                })()

            with patch.object(fetch, "_curl_stream_size_limit_status", return_value=(True, "")), \
                 patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                 patch.object(fetch.subprocess, "run", side_effect=fake_run), \
                 patch.object(fetch.time, "sleep") as sleep:
                ok, reason, transferred = fetch.download(
                    "http://example.test/list.txt", output, 30, 100
                )
            self.assertEqual(output.read_bytes(), final_body)

        self.assertTrue(ok, reason)
        self.assertEqual(transferred, len(partial) + len(unavailable) + len(final_body))
        self.assertEqual(
            [command[command.index("--max-filesize") + 1] for command in attempts],
            ["100", str(100 - len(partial)), str(100 - len(partial) - len(unavailable))],
        )
        self.assertTrue(all("--retry" not in command for command in attempts))
        sleep.assert_called_once_with(1.0)

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_redirect_bodies_share_the_per_source_byte_budget(self):
        calls = []
        redirect_body = b"r" * 40
        final_body = b"||example.com^\n!! enough padding for validation\n"
        responses = [
            type("Proc", (), {"returncode": 0, "stdout": "302", "stderr": ""})(),
            type("Proc", (), {"returncode": 0, "stdout": "200", "stderr": ""})(),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")

            def fake_run(command, **kwargs):
                calls.append(command)
                proc = responses.pop(0)
                if proc.stdout == "302":
                    output.write_bytes(redirect_body)
                    headers.write_text(
                        "HTTP/1.1 302 Found\r\n"
                        "Location: https://example.org/final\r\n\r\n",
                        encoding="iso-8859-1",
                    )
                else:
                    output.write_bytes(final_body)
                    headers.write_text("HTTP/1.1 200 OK\r\n\r\n", encoding="iso-8859-1")
                return proc

            with patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                 patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, transferred = fetch.download("http://example.com/start", output, 10, 100)

        self.assertTrue(ok, reason)
        self.assertEqual(transferred, len(redirect_body) + len(final_body))
        self.assertEqual(calls[0][calls[0].index("--max-filesize") + 1], "100")
        self.assertEqual(calls[1][calls[1].index("--max-filesize") + 1], str(100 - len(redirect_body)))

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_redirect_that_consumes_budget_stops_before_next_request(self):
        calls = []
        response = type("Proc", (), {"returncode": 0, "stdout": "302", "stderr": ""})()

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")

            def fake_run(command, **kwargs):
                calls.append(command)
                output.write_bytes(b"x" * 40)
                headers.write_text(
                    "HTTP/1.1 302 Found\r\n"
                    "Location: https://example.org/final\r\n\r\n",
                    encoding="iso-8859-1",
                )
                return response

            with patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                 patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, transferred = fetch.download("http://example.com/start", output, 10, 40)

        self.assertFalse(ok)
        self.assertEqual(reason, "download-size-limit-exceeded")
        self.assertEqual(transferred, 40)
        self.assertEqual(len(calls), 1)
        self.assertFalse(output.exists())

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_public_redirect_is_followed_one_hop_at_a_time(self):
        calls = []
        responses = [
            type("Proc", (), {"returncode": 0, "stdout": "302", "stderr": ""})(),
            type("Proc", (), {"returncode": 0, "stdout": "200", "stderr": ""})(),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            headers = output.with_suffix(output.suffix + ".headers")

            def fake_run(command, **kwargs):
                calls.append(command)
                proc = responses.pop(0)
                if proc.stdout == "302":
                    headers.write_text(
                        "HTTP/1.1 302 Found\r\n"
                        "Location: https://example.org/final\r\n"
                        "\r\n",
                        encoding="iso-8859-1",
                    )
                else:
                    output.write_text("||example.com^\n!! enough padding for validation\n", encoding="utf-8")
                    headers.write_text("HTTP/1.1 200 OK\r\n\r\n", encoding="iso-8859-1")
                return proc

            with patch.object(fetch, "_public_address_for_url", return_value=("93.184.216.34", "")), \
                 patch.object(fetch.subprocess, "run", side_effect=fake_run):
                ok, reason, transferred = fetch.download("http://example.com/start", output, 10, 1024)
                self.assertTrue(ok)
                self.assertEqual(reason, "")
                self.assertEqual(len(calls), 2)
                self.assertTrue(output.exists())
                self.assertNotIn("--location", calls[0])
                self.assertEqual(output.read_text(encoding="utf-8").splitlines()[0], "||example.com^")
                self.assertEqual(transferred, output.stat().st_size)


def _start_fixture_server():
    """Serve a tiny main/child include graph on loopback; returns (root, server, thread, base)."""
    root = Path(tempfile.mkdtemp(prefix="filter-fetch-test-"))
    (root / "main.txt").write_text("! main\n!#include child.txt\n||example.com^\n", encoding="utf-8")
    (root / "child.txt").write_text("||child.example^$script\n", encoding="utf-8")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return root, server, thread, f"http://127.0.0.1:{server.server_port}"


def _stop_fixture_server(root, server, thread):
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()
    shutil.rmtree(root, ignore_errors=True)


def allow_local_fixture_fetch():
    return patch.object(fetch, "_public_address_for_url", return_value=("127.0.0.1", ""))


class FetchTests(unittest.TestCase):
    allow_local_fixture_fetch = staticmethod(allow_local_fixture_fetch)

    @classmethod
    def setUpClass(cls):
        cls.root, cls.server, cls.thread, cls.base = _start_fixture_server()

    @classmethod
    def tearDownClass(cls):
        _stop_fixture_server(cls.root, cls.server, cls.thread)

    def test_canonical_url_drops_fragment(self):
        self.assertEqual(canonical_url("HTTP://Example.COM/a#frag"), "http://example.com/a")

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_download_treats_brackets_and_braces_as_literal_url_characters(self):
        body = b"||example.com^\n! enough padding for validation\n"
        cases = (
            ("literal[1-2].txt", "variant=[1-2]"),
            ("literal{left,right}.txt", "variant={left,right}"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "source.txt"
            for filename, query in cases:
                source = self.root / filename
                source.write_bytes(body)
                try:
                    with self.allow_local_fixture_fetch():
                        ok, reason, transferred = fetch.download(
                            f"{self.base}/{filename}?{query}", output, 10, 1024
                        )
                    self.assertTrue(ok, f"{filename}: {reason}")
                    self.assertEqual(transferred, len(body))
                    self.assertEqual(output.read_bytes(), body)
                finally:
                    source.unlink(missing_ok=True)

    def test_nested_include_is_resolved(self):
        self.assertEqual(include_urls(self.root / "main.txt", self.base + "/main.txt"), [self.base + "/child.txt"])

    def test_relative_include_keeps_legacy_three_item_download_results_compatible(self):
        parent_url = "https://cdn.example/lists/main.txt"
        child_url = "https://cdn.example/lists/child.txt"
        requested = []

        def fake_download(url, output, _timeout, _max_download_bytes):
            requested.append(url)
            if url == parent_url:
                body = (
                    "!#include child.txt\n"
                    "||parent.example^\n"
                    "! enough parent content for source validation\n"
                )
            elif url == child_url:
                body = (
                    "||child.example^\n"
                    "! enough child content for source validation\n"
                )
            else:
                return False, "unexpected-request", 0
            output.write_text(body, encoding="utf-8")
            return True, "", output.stat().st_size

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            fetch, "download", side_effect=fake_download
        ):
            files, stats = collect_sources(
                [parent_url], Path(tmp), time.monotonic(), 1, lambda _message: None,
                total_timeout=10,
                max_include_depth=1,
                max_download_bytes=1024,
                max_total_download_bytes=4096,
                max_total_sources=5,
            )

        self.assertEqual(requested, [parent_url, child_url])
        self.assertEqual(len(files), 2)
        self.assertEqual((stats["successful"], stats["failed"]), (2, 0))
        self.assertEqual(stats["included_successful"], 1)

    def test_relative_include_uses_the_final_url_after_redirect(self):
        requested_url = "https://cdn.example/redirect/list.txt"
        final_url = "https://origin.example/lists/v2/main.txt"
        child_url = "https://origin.example/lists/v2/child.txt"
        requested = []

        def fake_download(url, output, _timeout, _max_download_bytes):
            requested.append(url)
            if url == requested_url:
                body = (
                    "!#include child.txt\n"
                    "||parent.example^\n"
                    "! enough parent content for source validation\n"
                )
                effective_url = final_url
            elif url == child_url:
                body = (
                    "||child.example^\n"
                    "! enough child content for source validation\n"
                )
                effective_url = url
            else:
                return fetch.DownloadResult(False, "unexpected-request", 0, url)
            output.write_text(body, encoding="utf-8")
            return fetch.DownloadResult(True, "", output.stat().st_size, effective_url)

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            fetch, "download", side_effect=fake_download
        ):
            files, stats = collect_sources(
                [requested_url], Path(tmp), time.monotonic(), 1, lambda _message: None,
                total_timeout=10,
                max_include_depth=2,
                max_download_bytes=1024,
                max_total_download_bytes=4096,
                max_total_sources=5,
            )

        self.assertEqual(requested, [requested_url, child_url])
        self.assertEqual(len(files), 2)
        self.assertEqual((stats["successful"], stats["failed"]), (2, 0))
        self.assertEqual(stats["included_successful"], 1)

    def test_malformed_include_url_is_skipped_without_losing_valid_includes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "malformed-include.txt"
            source.write_text(
                "!#include http://[bad/x\n"
                "!#include child.txt\n",
                encoding="utf-8",
            )
            self.assertEqual(
                include_urls(source, "https://example.com/lists/parent.txt"),
                ["https://example.com/lists/child.txt"],
            )

    def test_include_after_whitespace_and_bom_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "bom-includes.txt"
            source.write_bytes(
                b"! header\n"
                b"  \xef\xbb\xbf!#include child-one.txt\n"
                b"\xef\xbb\xbf  !#include child-two.txt\n"
            )
            self.assertEqual(
                include_urls(source, "https://example.com/lists/parent.txt"),
                [
                    "https://example.com/lists/child-one.txt",
                    "https://example.com/lists/child-two.txt",
                ],
            )

    def test_malformed_utf8_source_does_not_follow_partial_includes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "malformed.txt"
            source.write_bytes(
                b"!#include https://example.com/child.txt\n"
                b"||parent.example^\n"
                b"\xff\n"
            )
            self.assertEqual(
                include_urls(source, "https://example.com/parent.txt"),
                [],
            )

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_root_health_is_separate_from_nested_sources(self):
        started = time.monotonic()
        with self.allow_local_fixture_fetch():
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    [self.base + "/main.txt"], Path(tmp), started, 2, lambda _: None,
                    total_timeout=30,
                    max_include_depth=5,
                    max_download_bytes=1024 * 1024,
                    max_total_download_bytes=1024 * 1024,
                    max_total_sources=10,
                )
        self.assertEqual(len(files), 2)
        self.assertEqual(stats["root_requested"], 1)
        self.assertEqual(stats["root_successful"], 1)
        self.assertEqual(stats["included_successful"], 1)
        self.assertEqual(stats["successful"], 2)
        self.assertTrue(all(len(item["sha256"]) == 64 for item in stats["results"]))

    def test_hash_read_failure_is_reported_as_a_source_failure(self):
        body = "||example.com^\n! enough content to pass source validation\n"

        def fake_download(_url, output, _timeout, _max_download_bytes):
            output.write_text(body, encoding="utf-8")
            return True, "", output.stat().st_size

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(fetch, "download", side_effect=fake_download), \
                 patch.object(fetch, "sha256_file", side_effect=OSError("simulated hash read error")):
                files, stats = collect_sources(
                    ["https://example.test/list.txt"],
                    Path(tmp),
                    time.monotonic(),
                    1,
                    lambda _message: None,
                    total_timeout=10,
                    max_include_depth=0,
                    max_download_bytes=1024,
                    max_total_download_bytes=1024,
                    max_total_sources=5,
                )

            result = stats["results"][0]
            self.assertEqual(files, [])
            self.assertEqual(stats["successful"], 0)
            self.assertEqual(stats["root_failed"], 1)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "hash-error: simulated hash read error")
            self.assertEqual(result["bytes"], len(body.encode("utf-8")))
            self.assertFalse(Path(result["path"]).exists())

    def test_timeout_accounts_for_unattempted_queued_sources(self):
        original_download = fetch.download

        def slow_download(url, output, timeout, max_download_bytes):
            time.sleep(0.15)
            output.write_text("||example.com^\n! enough padding for validation\n", encoding="utf-8")
            return True, "", output.stat().st_size

        try:
            fetch.download = slow_download
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    [f"https://example.test/timeout-{i}" for i in range(3)],
                    Path(tmp),
                    time.monotonic(),
                    1,
                    lambda _: None,
                    total_timeout=0.10,
                    max_include_depth=0,
                    max_download_bytes=1024,
                    max_total_download_bytes=4096,
                    max_total_sources=10,
                )
        finally:
            fetch.download = original_download

        self.assertEqual(len(files), 1)
        self.assertEqual(stats["root_requested"], 3)
        self.assertEqual(stats["root_successful"], 1)
        self.assertEqual(stats["root_failed"], 2)
        self.assertTrue(stats["timed_out"])
        self.assertEqual(len(stats["results"]), 3)
        self.assertEqual(
            sum(item.get("reason") == "global-timeout" for item in stats["results"]),
            2,
        )

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_global_source_limit_stops_include_explosion(self):
        started = time.monotonic()
        with self.allow_local_fixture_fetch():
            with tempfile.TemporaryDirectory() as tmp:
                _, stats = collect_sources(
                    [self.base + "/main.txt"], Path(tmp), started, 2, lambda _: None,
                    total_timeout=30,
                    max_include_depth=5,
                    max_download_bytes=1024 * 1024,
                    max_total_download_bytes=1024 * 1024,
                    max_total_sources=1,
                )
        self.assertTrue(stats["source_limit_reached"])

    def test_include_cycle_at_source_limit_does_not_count_as_explosion(self):
        url = "https://example.com/root"

        def fake_download(_url, output, _timeout, _max_download_bytes):
            output.write_text(
                f"!#include {url}\n||root.example^\n! enough padding for validation\n",
                encoding="utf-8",
            )
            return True, "", output.stat().st_size

        with tempfile.TemporaryDirectory() as tmp, patch.object(fetch, "download", side_effect=fake_download):
            files, stats = collect_sources(
                [url], Path(tmp), time.monotonic(), 1, lambda _: None,
                total_timeout=10, max_include_depth=5, max_download_bytes=1024,
                max_total_download_bytes=1024, max_total_sources=1,
            )

        self.assertEqual(len(files), 1)
        self.assertFalse(stats["source_limit_reached"])
        self.assertEqual((stats["successful"], stats["failed"], stats["requested"]), (1, 0, 1))
        self.assertEqual([item["url"] for item in stats["results"]], [url])

    def test_source_limit_marks_only_unvisited_include_after_a_cycle(self):
        root = "https://example.com/root"
        child = "https://example.com/child"

        def fake_download(_url, output, _timeout, _max_download_bytes):
            output.write_text(
                f"!#include {root}\n!#include {child}\n||root.example^\n! enough padding for validation\n",
                encoding="utf-8",
            )
            return True, "", output.stat().st_size

        with tempfile.TemporaryDirectory() as tmp, patch.object(fetch, "download", side_effect=fake_download):
            _, stats = collect_sources(
                [root], Path(tmp), time.monotonic(), 1, lambda _: None,
                total_timeout=10, max_include_depth=5, max_download_bytes=1024,
                max_total_download_bytes=1024, max_total_sources=1,
            )

        results = {item["url"]: item for item in stats["results"]}
        self.assertTrue(stats["source_limit_reached"])
        self.assertEqual(results[root]["status"], "ok")
        self.assertEqual(results[child]["reason"], "source-limit")
        self.assertEqual(stats["failed"], 1)


class FetchSchedulingTests(unittest.TestCase):
    def test_include_order_is_deterministic_under_source_limit(self):
        def run_with_delay(root_a_delay, root_z_delay):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)

                def fake_download(url, output, timeout, max_download_bytes):
                    if url.endswith("/root-a"):
                        time.sleep(root_a_delay)
                        content = "!#include https://example.com/a-child\n||root-a.example^\n"
                    elif url.endswith("/root-z"):
                        time.sleep(root_z_delay)
                        content = "!#include https://example.com/z-child\n||root-z.example^\n"
                    elif url.endswith("/a-child"):
                        content = "||a-child.example^\n! padding for validation\n"
                    else:
                        content = "||z-child.example^\n! padding for validation\n"
                    output.write_text(content, encoding="utf-8")
                    return True, "", output.stat().st_size

                with patch.object(fetch, "download", side_effect=fake_download):
                    files, stats = collect_sources(
                        ["https://example.com/root-z", "https://example.com/root-a"],
                        tmp_path,
                        time.monotonic(),
                        2,
                        lambda _: None,
                        total_timeout=10,
                        max_include_depth=1,
                        max_download_bytes=1024,
                        max_total_download_bytes=4096,
                        max_total_sources=3,
                    )

                results = {item["url"]: item for item in stats["results"]}
                return files, results, stats

        _, first, first_stats = run_with_delay(0.03, 0.001)
        _, second, second_stats = run_with_delay(0.001, 0.03)

        self.assertEqual(set(first), set(second))
        self.assertEqual(first["https://example.com/a-child"]["status"], "ok")
        self.assertEqual(first["https://example.com/z-child"]["reason"], "source-limit")
        self.assertEqual(second["https://example.com/a-child"]["status"], "ok")
        self.assertEqual(second["https://example.com/z-child"]["reason"], "source-limit")
        self.assertEqual(first_stats["visited"], second_stats["visited"])

    def test_unattempted_duplicate_include_is_reported_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            def fake_download(url, output, timeout, max_download_bytes):
                output.write_text("!#include https://example.com/shared-child\n||root.example^\n", encoding="utf-8")
                return True, "", output.stat().st_size

            with patch.object(fetch, "download", side_effect=fake_download):
                _, stats = collect_sources(
                    ["https://example.com/root-a", "https://example.com/root-b"],
                    tmp_path,
                    time.monotonic(),
                    2,
                    lambda _: None,
                    total_timeout=10,
                    max_include_depth=1,
                    max_download_bytes=1024,
                    max_total_download_bytes=4096,
                    max_total_sources=2,
                )

        child_results = [x for x in stats["results"] if x["url"] == "https://example.com/shared-child"]
        self.assertEqual(len(child_results), 1)
        self.assertEqual(child_results[0]["reason"], "source-limit")



class FetchBudgetWaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root, cls.server, cls.thread, cls.base = _start_fixture_server()

    @classmethod
    def tearDownClass(cls):
        _stop_fixture_server(cls.root, cls.server, cls.thread)

    allow_local_fixture_fetch = staticmethod(allow_local_fixture_fetch)

    @unittest.skipUnless(curl_stream_limits_available(), "curl >= 8.4.0 required for transfer-limit integration tests")
    def test_global_budget_queues_sources_instead_of_marking_them_failed(self):
        # Unique paths that all resolve to the same fixture. The 256-byte global
        # budget only admits a few 64-byte reservations at once, so the rest
        # must queue rather than fail.
        urls = [self.base + f"/child.txt?source={i}" for i in range(5)]
        started = time.monotonic()
        with self.allow_local_fixture_fetch():
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    urls, Path(tmp), started, 8, lambda _: None,
                    total_timeout=30,
                    max_include_depth=0,
                    max_download_bytes=64,
                    max_total_download_bytes=256,
                    max_total_sources=20,
                )
        self.assertEqual(stats["root_requested"], 5)
        self.assertEqual(stats["root_successful"], 5)
        self.assertEqual(stats["root_failed"], 0)
        self.assertEqual(len(files), 5)
        self.assertLessEqual(stats["total_download_bytes"], 256)

    def test_budget_cutoff_records_unattempted_sources_as_failures(self):
        original_download = fetch.download

        def fixed_size_download(url, output, timeout, max_download_bytes):
            output.write_text("||example.com^\n!! padding for budget cutoff\n", encoding="utf-8")
            return True, "", output.stat().st_size

        try:
            fetch.download = fixed_size_download
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    [f"https://example.test/budget-{i}" for i in range(3)],
                    Path(tmp),
                    time.monotonic(),
                    1,
                    lambda _: None,
                    total_timeout=10,
                    max_include_depth=0,
                    max_download_bytes=50,
                    max_total_download_bytes=88,
                    max_total_sources=10,
                )
        finally:
            fetch.download = original_download

        self.assertEqual(len(files), 2)
        self.assertEqual(stats["root_successful"], 2)
        self.assertEqual(stats["root_failed"], 1)
        self.assertTrue(stats["budget_exhausted"])
        self.assertEqual(
            sum(item.get("reason") == "global-download-budget-exhausted" for item in stats["results"]),
            1,
        )

    def test_rejected_responses_consume_global_download_budget(self):
        """Invalid but fully transferred responses must still burn budget.

        Regression: only accepted files incremented
        `stats["total_download_bytes"]`, so several large invalid responses
        (e.g. HTML error pages) could transfer far more than
        `max_total_download_bytes` before fetching stopped.
        """
        original_download = fetch.download
        body = b"<!doctype html><html><head><title>404</title></head><body>" + b"x" * 1024
        budget = (2 * len(body)) + len(body) // 2  # 2.5 bodies

        def invalid_download(url, output, timeout, max_download_bytes):
            output.write_bytes(body)
            return True, "", len(body)

        try:
            fetch.download = invalid_download
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    [f"https://example.test/invalid-{i}" for i in range(4)],
                    Path(tmp),
                    time.monotonic(),
                    4,
                    lambda _: None,
                    total_timeout=30,
                    max_include_depth=0,
                    max_download_bytes=50 * 1024,
                    max_total_download_bytes=budget,
                    max_total_sources=10,
                )
        finally:
            fetch.download = original_download

        self.assertEqual(files, [])
        self.assertTrue(stats["budget_exhausted"])
        # Two bodies fit, the third transfer trips the budget, and the fourth
        # source is never attempted. Every transferred byte is accounted for,
        # including the two responses that failed validation.
        self.assertEqual(stats["total_download_bytes"], 3 * len(body))
        self.assertEqual(
            sum(item.get("reason") == "global-download-budget-exhausted" for item in stats["results"]),
            1,
        )

    def test_concurrent_requests_near_budget_boundary_get_reserved_limits(self):
        original_download = fetch.download
        child_barrier = threading.Barrier(2)
        limits: dict[str, int] = {}

        def body_of_size(prefix: bytes, size: int) -> bytes:
            if len(prefix) > size:
                raise AssertionError("test fixture body exceeds requested size")
            return prefix + (b"#" * (size - len(prefix)))

        def fake_download(url, output, timeout, max_download_bytes):
            if url == "https://example.test/root":
                body = body_of_size(
                    b"!#include child-a\n!#include child-b\n",
                    50,
                )
            else:
                # Barrier.wait() returns an integer barrier state, not a success flag.
                child_barrier.wait(timeout=5)
                body = body_of_size(b"||example.com^\n", max_download_bytes)
            output.write_bytes(body)
            limits[url] = max_download_bytes
            return True, "", len(body)

        try:
            fetch.download = fake_download
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    ["https://example.test/root"],
                    Path(tmp),
                    time.monotonic(),
                    2,
                    lambda _: None,
                    total_timeout=30,
                    max_include_depth=1,
                    max_download_bytes=60,
                    max_total_download_bytes=130,
                    max_total_sources=10,
                )
        finally:
            fetch.download = original_download

        self.assertEqual(limits["https://example.test/child-a"], 60)
        self.assertEqual(limits["https://example.test/child-b"], 20)
        self.assertEqual(stats["total_download_bytes"], 130)
        self.assertEqual(stats["successful"], 3)
        self.assertFalse(stats["budget_exhausted"])
        self.assertEqual(len(files), 3)

    def test_unused_concurrent_reservations_are_released_before_budget_cutoff(self):
        """Unspent request caps must remain available to queued sources."""
        include_body = (
            b"!#include a\n"
            b"!#include b\n"
            b"!#include c\n"
            b"!#include d\n"
        )
        child_body = b"||example.com^\n#####"  # exactly 20 bytes
        self.assertEqual(len(include_body), 48)
        self.assertEqual(len(child_body), 20)
        calls: dict[str, int] = {}

        def fake_download(url, output, timeout, max_download_bytes):
            calls[url] = max_download_bytes
            body = include_body if url.endswith("/root") else child_body
            self.assertLessEqual(len(body), max_download_bytes)
            output.write_bytes(body)
            return True, "", len(body)

        with patch.object(fetch, "download", side_effect=fake_download):
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    ["https://example.test/root"],
                    Path(tmp),
                    time.monotonic(),
                    2,
                    lambda _: None,
                    total_timeout=30,
                    max_include_depth=1,
                    max_download_bytes=60,
                    max_total_download_bytes=130,
                    max_total_sources=10,
                )

        self.assertEqual(len(calls), 5)
        self.assertEqual(stats["successful"], 5)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(stats["total_download_bytes"], 128)
        self.assertFalse(stats["budget_exhausted"])
        self.assertEqual(len(files), 5)

    def test_exact_budget_with_only_a_visited_include_cycle_is_not_exhausted(self):
        body = b"!#include root\n||example.com^\n"

        def fake_download(url, output, timeout, max_download_bytes):
            output.write_bytes(body)
            return True, "", len(body)

        with patch.object(fetch, "download", side_effect=fake_download):
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    ["https://example.test/root"],
                    Path(tmp),
                    time.monotonic(),
                    2,
                    lambda _: None,
                    total_timeout=30,
                    max_include_depth=1,
                    max_download_bytes=64,
                    max_total_download_bytes=len(body),
                    max_total_sources=10,
                )

        self.assertEqual(len(files), 1)
        self.assertEqual(stats["successful"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(stats["total_download_bytes"], len(body))
        self.assertFalse(stats["budget_exhausted"])

    def test_exact_budget_with_source_limit_pending_is_not_budget_exhaustion(self):
        root_url = "https://example.test/root"
        body = (
            b"!#include root\n"
            b"!#include child\n"
            b"||example.com^\n"
        )

        def fake_download(url, output, timeout, max_download_bytes):
            output.write_bytes(body)
            return True, "", len(body)

        with patch.object(fetch, "download", side_effect=fake_download):
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    [root_url],
                    Path(tmp),
                    time.monotonic(),
                    2,
                    lambda _: None,
                    total_timeout=30,
                    max_include_depth=1,
                    max_download_bytes=128,
                    max_total_download_bytes=len(body),
                    max_total_sources=1,
                )

        self.assertEqual(len(files), 1)
        self.assertTrue(stats["source_limit_reached"])
        self.assertFalse(stats["budget_exhausted"])
        child_result = next(item for item in stats["results"] if item["url"].endswith("/child"))
        self.assertEqual(child_result["reason"], "source-limit")

    def test_simultaneous_budget_and_source_limit_keep_distinct_failure_reasons(self):
        root_one = "https://example.test/root-one"
        root_two = "https://example.test/root-two"
        first_body = b"!#include child\n" + (b"x" * 34)  # exactly 50 bytes
        second_body = b"||second.example^\n##"  # exactly 20 bytes
        self.assertEqual(len(first_body), 50)
        self.assertEqual(len(second_body), 20)

        def fake_download(url, output, timeout, max_download_bytes):
            body = first_body if url == root_one else second_body
            output.write_bytes(body)
            return True, "", len(body)

        with patch.object(fetch, "download", side_effect=fake_download):
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    [root_one, root_two],
                    Path(tmp),
                    time.monotonic(),
                    2,
                    lambda _: None,
                    total_timeout=30,
                    max_include_depth=1,
                    max_download_bytes=50,
                    max_total_download_bytes=50,
                    max_total_sources=2,
                )

        results = {item["url"]: item for item in stats["results"]}
        self.assertEqual(len(files), 1)
        self.assertTrue(stats["budget_exhausted"])
        self.assertTrue(stats["source_limit_reached"])
        self.assertEqual(results[root_two]["reason"], "global-download-budget-exhausted")
        self.assertEqual(results["https://example.test/child"]["reason"], "source-limit")

    def test_failed_download_still_contributes_transferred_bytes(self):
        original_download = fetch.download
        partial_size = 47

        def failing_download(url, output, timeout, max_download_bytes):
            return False, "connection reset", partial_size

        try:
            fetch.download = failing_download
            with tempfile.TemporaryDirectory() as tmp:
                files, stats = collect_sources(
                    ["https://example.test/partial-failure"],
                    Path(tmp),
                    time.monotonic(),
                    2,
                    lambda _: None,
                    total_timeout=30,
                    max_include_depth=0,
                    max_download_bytes=1024,
                    max_total_download_bytes=100,
                    max_total_sources=10,
                )
        finally:
            fetch.download = original_download

        result = stats["results"][0]
        self.assertEqual(files, [])
        self.assertEqual(stats["total_download_bytes"], partial_size)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "connection reset")
        self.assertEqual(result["bytes"], partial_size)

    def test_budget_parallelism_is_bounded_by_global_budget(self):
        started = time.monotonic()
        with self.allow_local_fixture_fetch():
            with tempfile.TemporaryDirectory() as tmp:
                _, stats = collect_sources(
                    [self.base + "/child.txt"], Path(tmp), started, 32, lambda _: None,
                    total_timeout=30,
                    max_include_depth=0,
                    max_download_bytes=50,
                    max_total_download_bytes=500,
                    max_total_sources=10,
                )
        self.assertEqual(stats["max_parallel_by_budget"], 10)
        self.assertEqual(stats["parallelism"], 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
