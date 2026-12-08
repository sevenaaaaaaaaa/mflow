"""OpenFlow Platform v3 ForwardAuth + AI Proxy 双向协议测试（MFlow）."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

CONSOLE_DIR = Path(__file__).resolve().parents[1] / "console"
if str(CONSOLE_DIR) not in sys.path:
    sys.path.insert(0, str(CONSOLE_DIR))


class TestMFlowOpenFlowProtocol(unittest.TestCase):
    def test_mflow_forward_auth_and_ai_proxy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mflow-of-proto-") as td:
            with mock.patch.dict(os.environ, {"MFLOW_RUN_DIR": td, "OPENFLOW_BRIDGE_SECRET": "mf_bridge_sec_01"}, clear=False):
                import console  # type: ignore  # noqa: E402
                import openflow_sdk  # type: ignore  # noqa: E402

                # 1) 验证 ForwardAuth 鉴权（无需 MFLOW_CONSOLE_PASSWORD 或 session cookie）
                hdrs = openflow_sdk.sign_actor_headers(
                    "admin", "admin:1", "admin", "mf_bridge_sec_01", email="ops@example.com", tenant="acme"
                )

                class DummyHandler:
                    headers = hdrs
                    _openflow_actor = console.Handler._openflow_actor
                    _authed = console.Handler._authed
                    _me = console.Handler._me
                    _role = console.Handler._role

                    def _sid(self):
                        return ""

                    def _machine(self):
                        return False

                h = DummyHandler()
                self.assertTrue(h._authed())
                self.assertEqual(h._me(), "ops@example.com")
                self.assertEqual(h._role(), "admin")

                # 篡改签名必须被拒绝
                bad_hdrs = dict(hdrs)
                bad_hdrs["X-OpenFlow-Role"] = "superadmin"
                h.headers = bad_hdrs
                self.assertIsNone(h._openflow_actor())

                # 2) 验证 AI Proxy 转发（llm_chat 走 /api/ai-proxy.php 并携带插件/租户头）
                captured: list[dict] = []

                class MockProxy(BaseHTTPRequestHandler):
                    def do_POST(self):
                        length = int(self.headers.get("Content-Length", "0"))
                        raw = self.rfile.read(length).decode("utf-8")
                        captured.append({
                            "path": self.path,
                            "auth": self.headers.get("Authorization"),
                            "plugin": self.headers.get("X-OpenFlow-Plugin-Id"),
                            "tenant": self.headers.get("X-OpenFlow-Tenant"),
                            "body": json.loads(raw),
                        })
                        resp = json.dumps({
                            "id": "chatcmpl-mf",
                            "object": "chat.completion",
                            "model": "gpt-4o-mini",
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "MFlow AI Proxy OK"}}],
                            "usage": {"prompt_tokens": 15, "completion_tokens": 9, "total_tokens": 24},
                        }).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(resp)))
                        self.end_headers()
                        self.wfile.write(resp)

                    def log_message(self, format, *args):
                        return

                srv = HTTPServer(("127.0.0.1", 0), MockProxy)
                port = srv.server_address[1]
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    with mock.patch.dict(
                        os.environ,
                        {
                            "OPENFLOW_AI_PROXY_URL": f"http://127.0.0.1:{port}/api/ai-proxy.php",
                            "OPENFLOW_TENANT": "acme",
                        },
                        clear=False,
                    ):
                        out = console.llm_chat([{"role": "user", "content": "生成 GEO 标题"}], project="acme")
                        self.assertEqual(out, "MFlow AI Proxy OK")
                        self.assertEqual(len(captured), 1)
                        self.assertEqual(captured[0]["path"], "/api/ai-proxy.php")
                        self.assertEqual(captured[0]["auth"], "Bearer mf_bridge_sec_01")
                        self.assertEqual(captured[0]["plugin"], "mflow-geo")
                        self.assertEqual(captured[0]["tenant"], "acme")
                finally:
                    srv.shutdown()
                    srv.server_close()


if __name__ == "__main__":
    unittest.main()
