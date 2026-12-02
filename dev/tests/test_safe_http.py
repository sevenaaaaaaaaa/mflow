#!/usr/bin/env python3
"""SSRF protection unit tests for dev/scripts/library/safe_http.py & console.py integration (offline)."""
import http.server
import os
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dev" / "scripts" / "library"))
import safe_http  # noqa: E402


def _fake_gai(ips):
    def _fn(host, port, *args, **kwargs):
        out = []
        for ip in ips:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sa = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
            out.append((fam, socket.SOCK_STREAM, 6, "", sa))
        return out
    return _fn


class TestValidateUrl(unittest.TestCase):
    def test_rejects_bad_schemes_and_syntax(self):
        bad = [
            "",
            "   ",
            "file:///etc/passwd",
            "ftp://example.com/a",
            "gopher://127.0.0.1:6379/_INFO",
            "http://user:pass@93.184.216.34/",
            "https://93.184.216.34/a\r\nX-Injected: 1",
            "http:///no-host",
        ]
        for u in bad:
            with self.subTest(url=u):
                with self.assertRaises(safe_http.SSRFBlockedError):
                    safe_http.validate_url(u)

    def test_rejects_non_public_ip_literals(self):
        bad = [
            "http://127.0.0.1:8088/api/status",
            "http://127.0.0.2/",
            "http://[::1]:8088/",
            "http://[::ffff:127.0.0.1]/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[fe80::1]/",
            "http://10.0.0.1/",
            "http://172.16.0.1/",
            "http://192.168.1.1/",
            "http://100.64.0.1/",
            "http://0.0.0.0/",
        ]
        for u in bad:
            with self.subTest(url=u):
                with self.assertRaises(safe_http.SSRFBlockedError):
                    safe_http.validate_url(u)

    def test_allows_public_ip_and_public_dns(self):
        _, ips = safe_http.validate_url("https://93.184.216.34/page")
        self.assertEqual(ips, ["93.184.216.34"])

        with mock.patch("socket.getaddrinfo", side_effect=_fake_gai(["93.184.216.34"])):
            _, ips = safe_http.validate_url("https://example.com/page")
            self.assertEqual(ips, ["93.184.216.34"])

    def test_rejects_dns_resolving_to_mixed_or_private_ip(self):
        with mock.patch("socket.getaddrinfo", side_effect=_fake_gai(["93.184.216.34", "127.0.0.1"])):
            with self.assertRaises(safe_http.SSRFBlockedError):
                safe_http.validate_url("https://rebind.example.com/")

        with mock.patch("socket.getaddrinfo", side_effect=_fake_gai(["169.254.169.254"])):
            with self.assertRaises(safe_http.SSRFBlockedError):
                safe_http.validate_url("https://meta.example.com/")

        with mock.patch("socket.getaddrinfo", side_effect=_fake_gai(["::ffff:10.0.0.5"])):
            with self.assertRaises(safe_http.SSRFBlockedError):
                safe_http.validate_url("https://v6map.example.com/")

    def test_allow_loopback_permits_loopback_only(self):
        _, ips = safe_http.validate_url("http://127.0.0.1:8088/ingest", allow_loopback=True)
        self.assertEqual(ips, ["127.0.0.1"])

        for u in ("http://169.254.169.254/latest/meta-data/", "http://10.0.0.1/", "file:///etc/passwd"):
            with self.subTest(url=u):
                with self.assertRaises(safe_http.SSRFBlockedError):
                    safe_http.validate_url(u, allow_loopback=True)

    def test_env_opt_in_internal_hosts_still_blocks_metadata(self):
        with mock.patch.dict(os.environ, {"MFLOW_ALLOW_INTERNAL_HOSTS": "ollama.local,169.254.169.254"}):
            with mock.patch("socket.getaddrinfo", side_effect=_fake_gai(["192.168.1.50"])):
                _, ips = safe_http.validate_url("http://ollama.local:11434/v1/chat/completions")
                self.assertEqual(ips, ["192.168.1.50"])
            # Cloud metadata (link-local) must stay blocked even if listed in env
            with self.assertRaises(safe_http.SSRFBlockedError):
                safe_http.validate_url("http://169.254.169.254/latest/meta-data/")

    def test_allowed_hosts_exact_and_suffix(self):
        with mock.patch("socket.getaddrinfo", side_effect=_fake_gai(["34.117.95.95"])):
            safe_http.validate_url(
                "https://o11tm2qe.api.sanity.io/v2024-01-01/data/query/production",
                allowed_schemes=("https",),
                allowed_hosts=(".api.sanity.io",),
            )
            with self.assertRaises(safe_http.SSRFBlockedError):
                safe_http.validate_url(
                    "https://evil-api.sanity.io/v2024-01-01/data/query/production",
                    allowed_schemes=("https",),
                    allowed_hosts=(".api.sanity.io",),
                )
            with self.assertRaises(safe_http.SSRFBlockedError):
                safe_http.validate_url(
                    "http://o11tm2qe.api.sanity.io/v2024-01-01/data/query/production",
                    allowed_schemes=("https",),
                    allowed_hosts=(".api.sanity.io",),
                )


class _RedirectTestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/ok":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"hello-safe")
        elif self.path == "/redir-meta":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
        elif self.path == "/redir-ok":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
        elif self.path == "/redir-loop":
            self.send_response(302)
            self.send_header("Location", "/redir-loop")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


class TestSafeUrlopenRuntime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectTestHandler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_direct_loopback_blocked_by_default(self):
        with self.assertRaises(safe_http.SSRFBlockedError):
            safe_http.safe_urlopen(self.base + "/ok", timeout=5)

    def test_direct_ok_with_allow_loopback(self):
        with safe_http.safe_urlopen(self.base + "/ok", timeout=5, allow_loopback=True) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.read(), b"hello-safe")

    def test_redirect_disabled_blocks_302(self):
        with self.assertRaises(safe_http.SSRFBlockedError):
            safe_http.safe_urlopen(
                self.base + "/redir-ok", timeout=5, allow_loopback=True, allow_redirects=False
            )

    def test_redirect_to_metadata_is_blocked(self):
        with self.assertRaises(safe_http.SSRFBlockedError):
            safe_http.safe_urlopen(
                self.base + "/redir-meta", timeout=5, allow_loopback=True, max_redirects=3
            )

    def test_redirect_to_allowed_target_succeeds_and_loop_caps(self):
        with safe_http.safe_urlopen(
            self.base + "/redir-ok", timeout=5, allow_loopback=True, max_redirects=3
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.read(), b"hello-safe")

        with self.assertRaises(safe_http.SSRFBlockedError):
            safe_http.safe_urlopen(
                self.base + "/redir-loop", timeout=5, allow_loopback=True, max_redirects=2
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
