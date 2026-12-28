#!/usr/bin/env python3
"""MCP 协议引擎、安全鉴权、权限分级、Streamable HTTP/SSE 端点与管理 API 测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import mcp_protocol  # noqa: E402


class McpSettingsAndPolicyTests(unittest.TestCase):
    def test_defaults_are_fail_closed_for_service_and_high_risk_permissions(self) -> None:
        cfg = mcp_protocol.default_mcp_settings()
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["token"], "")
        self.assertFalse(cfg["allow_lan"])
        self.assertTrue(cfg["permissions"]["read"])
        self.assertTrue(cfg["permissions"]["browser_lifecycle"])
        self.assertTrue(cfg["permissions"]["browser_interact"])
        self.assertFalse(cfg["permissions"]["browser_delete"])
        self.assertFalse(cfg["permissions"]["browser_cookies"])
        self.assertFalse(cfg["permissions"]["browser_eval"])

    def test_validate_patch_generates_token_when_enabling_and_rejects_bad_inputs(self) -> None:
        current = mcp_protocol.default_mcp_settings()
        updated = mcp_protocol.validate_mcp_settings_patch(
            {"enabled": True, "permissions": {"browser_delete": True}, "max_sessions": 4},
            current,
        )
        self.assertTrue(updated["enabled"])
        self.assertTrue(mcp_protocol.MCP_TOKEN_PATTERN.fullmatch(updated["token"]))
        self.assertTrue(updated["permissions"]["browser_delete"])
        self.assertEqual(updated["max_sessions"], 4)

        with self.assertRaises(ValueError):
            mcp_protocol.validate_mcp_settings_patch({"permissions": {"unknown": True}}, current)
        with self.assertRaises(ValueError):
            mcp_protocol.validate_mcp_settings_patch({"max_sessions": 0}, current)
        with self.assertRaises(ValueError):
            mcp_protocol.validate_mcp_settings_patch({"allowed_cidrs": ["not-a-cidr"]}, current)

    def test_client_ip_allowlist_rules(self) -> None:
        cfg = mcp_protocol.default_mcp_settings()
        self.assertTrue(mcp_protocol.client_ip_allowed_for_mcp("127.0.0.1", cfg))
        self.assertTrue(mcp_protocol.client_ip_allowed_for_mcp("::1", cfg))
        self.assertTrue(mcp_protocol.client_ip_allowed_for_mcp("::ffff:127.0.0.1", cfg))
        self.assertFalse(mcp_protocol.client_ip_allowed_for_mcp("192.168.1.50", cfg))

        lan_cfg = {**cfg, "allow_lan": True, "allowed_cidrs": ["192.168.1.0/24"]}
        self.assertTrue(mcp_protocol.client_ip_allowed_for_mcp("192.168.1.50", lan_cfg))
        self.assertFalse(mcp_protocol.client_ip_allowed_for_mcp("10.0.0.5", lan_cfg))

    def test_env_overrides(self) -> None:
        cfg = mcp_protocol.default_mcp_settings()
        env_token = "a" * 32
        effective, overrides = mcp_protocol.apply_mcp_env_overrides(
            cfg,
            {"PROXY_BRIDGE_MCP_ENABLED": "1", "PROXY_BRIDGE_MCP_TOKEN": env_token},
        )
        self.assertTrue(effective["enabled"])
        self.assertEqual(effective["token"], env_token)
        self.assertTrue(overrides["enabled_by_env"])
        self.assertTrue(overrides["token_by_env"])

        with self.assertRaises(ValueError):
            mcp_protocol.apply_mcp_env_overrides(cfg, {"PROXY_BRIDGE_MCP_TOKEN": "short"})


class McpProtocolEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = mcp_protocol.McpServer(server_name="TestBridge", server_version="1.0.0")
        self.server.register_tool(
            mcp_protocol.McpToolSpec(
                name="demo_read",
                description="read tool",
                input_schema={"type": "object", "properties": {}},
                permission="read",
                handler=lambda args, ctx: {"ok": True, "echo": args},
            )
        )
        self.server.register_tool(
            mcp_protocol.McpToolSpec(
                name="demo_delete",
                description="delete tool",
                input_schema={"type": "object", "properties": {"password": {"type": "string"}}},
                permission="browser_delete",
                handler=lambda args, ctx: {"deleted": True},
            )
        )
        self.server.register_resource(
            mcp_protocol.McpResourceSpec(
                uri="proxybridge://demo",
                name="Demo",
                description="Demo resource",
                mime_type="application/json",
                handler=lambda ctx: '{"ok":true}',
            )
        )

    def test_session_lifecycle_permissions_and_audit_redaction(self) -> None:
        settings = mcp_protocol.default_mcp_settings()
        settings["enabled"] = True
        settings["max_sessions"] = 1

        resp, sid, status = self.server.handle_payload(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "UnitAgent", "version": "0.1"}},
            },
            settings=settings,
        )
        self.assertEqual(status, 200)
        self.assertTrue(sid)
        self.assertEqual(resp["result"]["protocolVersion"], "2025-03-26")

        # 超过 max_sessions=1 时拒绝第二个会话
        resp2, sid2, status2 = self.server.handle_payload(
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
            settings=settings,
        )
        self.assertEqual(status2, 503)
        self.assertEqual(sid2, "")
        self.assertIn("error", resp2)

        # notifications/initialized 返回 None + 202
        note_resp, _, note_status = self.server.handle_payload(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            session_id=sid,
            settings=settings,
        )
        self.assertIsNone(note_resp)
        self.assertEqual(note_status, 202)

        # tools/list 只返回当前权限允许的工具（browser_delete 默认关闭）
        list_resp, _, _ = self.server.handle_payload(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            session_id=sid,
            settings=settings,
        )
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(tool_names, ["demo_read"])

        # 直接强行调用被禁用的高危工具会被拦截且敏感参数打码
        denied_resp, _, _ = self.server.handle_payload(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "demo_delete", "arguments": {"password": "super-secret-password"}},
            },
            session_id=sid,
            settings=settings,
        )
        self.assertTrue(denied_resp["result"]["isError"])
        audit = self.server.recent_audit(5)
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["tool"], "demo_delete")
        self.assertNotIn("super-secret-password", json.dumps(audit[0]))
        self.assertIn("<redacted:", audit[0]["arguments"]["password"])

        # 读取资源
        res_resp, _, _ = self.server.handle_payload(
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "proxybridge://demo"}},
            session_id=sid,
            settings=settings,
        )
        self.assertEqual(res_resp["result"]["contents"][0]["text"], '{"ok":true}')

        # 断开会话后旧 session_id 返回 404
        self.assertTrue(self.server.disconnect_session(sid))
        stale_resp, _, stale_status = self.server.handle_payload(
            {"jsonrpc": "2.0", "id": 6, "method": "ping"},
            session_id=sid,
            settings=settings,
        )
        self.assertEqual(stale_status, 404)
        self.assertIn("error", stale_resp)


class McpHttpIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.prev_work_root = app.WORK_ROOT
        self.prev_runtime_root = app.RUNTIME_ROOT
        self.prev_state_path = app.STATE_PATH
        self.prev_mcp_server = app.MCP_SERVER
        self.prev_env_enabled = os.environ.pop("PROXY_BRIDGE_MCP_ENABLED", None)
        self.prev_env_token = os.environ.pop("PROXY_BRIDGE_MCP_TOKEN", None)
        self.prev_env_port = os.environ.get("PROXY_BRIDGE_PORT")

        app.configure_work_root(Path(self.tempdir.name) / "work")
        app.ensure_dirs()
        app.MCP_SERVER = None
        app.save_state(app.empty_state())
        self._lan_patch = mock.patch.object(app, "lan_ipv4_addresses", return_value=[])
        self._lan_patch.start()
        self.addCleanup(self._lan_patch.stop)

        self.server = app.ProxyBridgeHTTPServer(("127.0.0.1", 0), app.AppHandler)
        self.port = self.server.server_address[1]
        os.environ["PROXY_BRIDGE_PORT"] = str(self.port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.mgmt_token = app.management_api_token()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)
        if app.MCP_SERVER is not None:
            app.MCP_SERVER.disconnect_all_sessions()
        app.MCP_SERVER = self.prev_mcp_server
        app.WORK_ROOT = self.prev_work_root
        app.RUNTIME_ROOT = self.prev_runtime_root
        app.STATE_PATH = self.prev_state_path
        if self.prev_env_enabled is not None:
            os.environ["PROXY_BRIDGE_MCP_ENABLED"] = self.prev_env_enabled
        if self.prev_env_token is not None:
            os.environ["PROXY_BRIDGE_MCP_TOKEN"] = self.prev_env_token
        if self.prev_env_port is not None:
            os.environ["PROXY_BRIDGE_PORT"] = self.prev_env_port
        else:
            os.environ.pop("PROXY_BRIDGE_PORT", None)

    def _request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_headers = dict(headers or {})
        if data is not None and "Content-Type" not in req_headers:
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=req_headers, method=method)
        try:
            with self.opener.open(req, timeout=5.0) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read()

    def test_mcp_disabled_by_default_then_enabled_with_auth_and_security_guards(self) -> None:
        # 默认关闭：/mcp 返回 404
        code, _, _ = self._request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(code, 404)

        # 通过管理 API 开启 MCP
        mgmt_headers = {app.BACKEND_INSTANCE_HEADER: self.mgmt_token}
        code, _, body = self._request("POST", "/api/mcp/settings", {"enabled": True}, headers=mgmt_headers)
        self.assertEqual(code, 200)
        mcp_data = json.loads(body)["mcp"]
        token = mcp_data["token"]
        self.assertTrue(mcp_data["enabled"])
        self.assertTrue(token)

        # /api/status 不泄露明文 MCP token
        code, _, status_body = self._request("GET", "/api/status", headers=mgmt_headers)
        self.assertEqual(code, 200)
        self.assertNotIn(token, status_body.decode("utf-8"))
        self.assertNotIn("token", json.loads(status_body)["mcp"])

        # 无 Bearer Token -> 401
        code, hdrs, _ = self._request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(code, 401)
        self.assertIn("Bearer", hdrs.get("WWW-Authenticate", ""))

        # 恶意 Origin -> 403
        code, _, _ = self._request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
        )
        self.assertEqual(code, 403)

        # 正常 initialize -> tools/list -> tools/call (proxybridge_status) -> DELETE
        auth_headers = {"Authorization": f"Bearer {token}"}
        code, hdrs, body = self._request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "HttpTestAgent"}},
            },
            headers=auth_headers,
        )
        self.assertEqual(code, 200)
        sid = hdrs.get(mcp_protocol.MCP_SESSION_HEADER) or hdrs.get(mcp_protocol.MCP_SESSION_HEADER.lower())
        self.assertTrue(sid)

        session_headers = {**auth_headers, mcp_protocol.MCP_SESSION_HEADER: sid}
        code, _, _ = self._request(
            "POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=session_headers
        )
        self.assertEqual(code, 202)

        code, _, body = self._request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "proxybridge_status", "arguments": {}}},
            headers=session_headers,
        )
        self.assertEqual(code, 200)
        call_res = json.loads(body)["result"]
        self.assertFalse(call_res["isError"])
        self.assertIn("counts", call_res["structuredContent"])

        # 轮换令牌后旧 Token 立即 401，且旧会话被清空
        code, _, rot_body = self._request("POST", "/api/mcp/token/rotate", {}, headers=mgmt_headers)
        self.assertEqual(code, 200)
        rot_data = json.loads(rot_body)
        self.assertEqual(rot_data["disconnected"], 1)
        new_token = rot_data["mcp"]["token"]
        self.assertNotEqual(new_token, token)

        code, _, _ = self._request(
            "POST", "/mcp", {"jsonrpc": "2.0", "id": 3, "method": "ping"}, headers=session_headers
        )
        self.assertEqual(code, 401)

        # 用新令牌重新建会话并支持 DELETE /mcp 主动释放
        code, hdrs, _ = self._request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": {}},
            headers={"Authorization": f"Bearer {new_token}"},
        )
        self.assertEqual(code, 200)
        new_sid = hdrs.get(mcp_protocol.MCP_SESSION_HEADER) or hdrs.get(mcp_protocol.MCP_SESSION_HEADER.lower())
        code, _, _ = self._request(
            "DELETE",
            "/mcp",
            headers={"Authorization": f"Bearer {new_token}", mcp_protocol.MCP_SESSION_HEADER: new_sid},
        )
        self.assertEqual(code, 204)

    def test_mcp_sse_stream_and_stdio_bridge(self) -> None:
        import io
        from unittest import mock

        mgmt_headers = {app.BACKEND_INSTANCE_HEADER: self.mgmt_token}
        code, _, body = self._request("POST", "/api/mcp/settings", {"enabled": True}, headers=mgmt_headers)
        self.assertEqual(code, 200)
        token = json.loads(body)["mcp"]["token"]

        # 1. Streamable HTTP SSE progress streaming for tools/call with _meta.progressToken
        code, hdrs, raw_sse = self._request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "proxybridge_status", "arguments": {}, "_meta": {"progressToken": "p1"}},
            },
            headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
        )
        self.assertEqual(code, 200)
        self.assertIn("text/event-stream", hdrs.get("Content-Type", "").lower())
        self.assertIn(b"event: message", raw_sse)
        self.assertIn(b'"id":10', raw_sse)

        # 2. Stdio bridge forwarding stdin JSON-RPC -> HTTP /mcp -> stdout
        stdin_lines = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "StdioTest"}}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            ]
        ) + "\n"
        out_buf = io.StringIO()
        rc = mcp_protocol.run_mcp_stdio_bridge(
            endpoint_url=f"http://127.0.0.1:{self.port}/mcp",
            state_path=app.STATE_PATH,
            stdin=io.StringIO(stdin_lines),
            stdout=out_buf,
        )
        self.assertEqual(rc, 0)
        out_lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(out_lines), 2)
        self.assertEqual(out_lines[0]["id"], 1)
        self.assertEqual(out_lines[1]["id"], 2)
        tool_names = [item["name"] for item in out_lines[1]["result"]["tools"]]
        self.assertIn("browser_launch", tool_names)
        self.assertIn("browser_screenshot", tool_names)
        self.assertNotIn("browser_delete", tool_names)


if __name__ == "__main__":
    unittest.main()
