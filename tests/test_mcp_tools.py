#!/usr/bin/env python3
"""MCP 工具集端到端业务闭环测试：节点发现、浏览器 CRUD/启停、Computer Use 与多模态截图。"""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import browser_cdp_controller  # noqa: E402
import mcp_protocol  # noqa: E402
import mcp_tools  # noqa: E402


class FakeCdpClient:
    def __init__(self) -> None:
        self.actions: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    @property
    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    def ensure_page_session(self, target_id: str | None = None) -> tuple[str, str]:
        return target_id or "T1", "S1"

    def get_viewport_metrics(self, _sid: str) -> dict[str, Any]:
        return {"viewport_width": 1280, "viewport_height": 800, "dpr": 1.0}

    def get_page_summary(self, _sid: str) -> dict[str, Any]:
        return {"url": "https://example.com/", "title": "Example"}

    def list_tabs(self) -> list[dict[str, Any]]:
        return [{"target_id": "T1", "title": "Example", "url": "https://example.com/", "active": True}]

    def manage_tabs(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("tabs", kwargs))
        return {"action": kwargs.get("action"), "tabs": self.list_tabs()}

    def navigate(self, **kwargs: Any) -> dict[str, Any]:
        browser_cdp_controller.validate_automation_url(
            kwargs.get("url") or "about:blank", blocked_console_port=8787
        )
        self.actions.append(("navigate", kwargs))
        return {"target_id": "T1", "action": kwargs.get("action"), "url": kwargs.get("url"), "title": "Navigated"}

    def screenshot(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("screenshot", kwargs))
        return {
            "target_id": "T1",
            "url": "https://example.com/",
            "title": "Example",
            "mime_type": "image/jpeg",
            "data_base64": base64.b64encode(b"\xff\xd8\xff\xd9").decode("ascii"),
            "bytes": 4,
            "coord_space": "css_viewport",
            "viewport_width": 1280,
            "viewport_height": 800,
            "image_width": 1280,
            "image_height": 800,
            "dpr": 1.0,
            "full_page": bool(kwargs.get("full_page")),
        }

    def snapshot(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("snapshot", kwargs))
        return {"target_id": "T1", "url": "https://example.com/", "title": "Example", "element_count": 1, "elements": [{"ref": "e1"}]}

    def click(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("click", kwargs))
        return {"target_id": "T1", "x": kwargs.get("x", 100), "y": kwargs.get("y", 200), "url": "https://example.com/", "title": "Example"}

    def hover(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("hover", kwargs))
        return {"target_id": "T1", "x": 100, "y": 200}

    def drag(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("drag", kwargs))
        return {"target_id": "T1", "start": [0, 0], "end": [10, 10]}

    def scroll(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("scroll", kwargs))
        return {"target_id": "T1", "delta_y": 500}

    def type_text(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("type", kwargs))
        return {"target_id": "T1", "typed_chars": len(kwargs.get("text", ""))}

    def press_key(self, key: str, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("key", {"key": key, **kwargs}))
        return {"target_id": "T1", "key": key}

    def wait(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("wait", kwargs))
        return {"waited_ms": 10}

    def handle_dialog(self, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("dialog", kwargs))
        return {"target_id": "T1", "action": kwargs.get("action")}

    def evaluate(self, expression: str, **kwargs: Any) -> dict[str, Any]:
        self.actions.append(("evaluate", {"expression": expression}))
        return {"target_id": "T1", "value": "ok"}


class FakeCdpManager(browser_cdp_controller.BrowserCdpManager):
    def __init__(self, client: FakeCdpClient) -> None:
        super().__init__(console_port_provider=lambda: 8787)
        self.client = client
        self.closed_instances: list[str] = []

    def get_client(self, instance_id: str, endpoint: tuple[int, str]) -> Any:
        return self.client

    def close_instance(self, instance_id: str) -> None:
        self.closed_instances.append(instance_id)


class McpToolsEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.browsers: dict[str, dict[str, Any]] = {}
        self.bridges: list[dict[str, Any]] = []
        self.nodes = [
            {"id": "n-jp", "name": "Tokyo 01", "region": "日本", "region_code": "JP", "protocol": "vless", "favorite": True},
            {"id": "n-us", "name": "Los Angeles 01", "region": "美国", "region_code": "US", "protocol": "trojan", "favorite": False},
        ]
        self.fake_client = FakeCdpClient()
        self.cdp_manager = FakeCdpManager(self.fake_client)

        def get_status() -> dict[str, Any]:
            return {
                "runtime": {"mode": "headless", "docker": False},
                "platform": {"os": "darwin", "arch": "arm64"},
                "features": {"browser": True, "remote_browser": False, "browser_cdp": True},
                "cores": {"sing-box": "/bin/sing-box"},
                "fingerprint_chromium": "/bin/fp-chromium",
                "subscriptions": [{"id": "s1"}],
                "nodes": list(self.nodes),
                "bridges": list(self.bridges),
                "browser_instances": list(self.browsers.values()),
                "tests": {"n-jp": {"ok": True, "latency_ms": 42}, "n-us": {"ok": True, "latency_ms": 150}},
            }

        def create_browser(payload: dict[str, Any]) -> dict[str, Any]:
            iid = f"inst{len(self.browsers) + 1:012d}"
            rec = {
                "id": iid,
                "name": payload.get("name") or f"浏览器 {len(self.browsers) + 1}",
                "label": payload.get("label") or "",
                "group": payload.get("group") or "",
                "node_id": payload["node_id"],
                "cdp_enabled": bool(payload.get("cdp_enabled")),
                "status": "stopped",
                "fingerprint_seed": 123456,
            }
            self.browsers[iid] = rec
            return {"ok": True, "created": 1, "instances": [dict(rec)]}

        def update_browser(payload: dict[str, Any]) -> dict[str, Any]:
            rec = self.browsers[payload["instance_id"]]
            for k in ("name", "label", "group", "cdp_enabled"):
                if k in payload:
                    rec[k] = payload[k]
            return {"ok": True, "updated": 1, "instance": dict(rec)}

        def launch_browser(payload: dict[str, Any]) -> dict[str, Any]:
            rec = self.browsers[payload["instance_id"]]
            rec["status"] = "running"
            rec["proxy"] = "socks5://127.0.0.1:21080"
            if rec.get("cdp_enabled"):
                rec["cdp_port"] = 55555
                rec["cdp_ws_path"] = "/devtools/browser/12345678-abcd"
            return {
                "ok": True,
                "instance_id": rec["id"],
                "browser_name": rec["name"],
                "node_id": rec["node_id"],
                "node_name": rec["node_id"],
                "proxy": rec["proxy"],
                "region": "日本",
                "timezone": "Asia/Tokyo",
                "language": "ja-JP",
                "cdp_enabled": bool(rec.get("cdp_enabled")),
            }

        def stop_browser(payload: dict[str, Any]) -> dict[str, Any]:
            rec = self.browsers[payload["instance_id"]]
            rec["status"] = "stopped"
            rec.pop("cdp_port", None)
            rec.pop("cdp_ws_path", None)
            return {"ok": True, "instance_id": rec["id"], "killed_browsers": 1}

        def delete_browser(payload: dict[str, Any]) -> dict[str, Any]:
            rec = self.browsers.pop(payload["instance_id"])
            return {"ok": True, "instance_id": rec["id"], "profile_deleted": True}

        def resolve_cdp(iid: str) -> tuple[dict[str, Any], tuple[int, str]]:
            rec = self.browsers[iid]
            if rec.get("status") != "running":
                raise ValueError("浏览器未运行")
            return rec, (55555, "/devtools/browser/12345678-abcd")

        def wait_cdp(iid: str, _timeout: float) -> tuple[int, str] | None:
            rec = self.browsers.get(iid)
            return (55555, "/devtools/browser/12345678-abcd") if rec and rec.get("cdp_enabled") else None

        adapter = mcp_tools.McpBackendAdapter(
            get_status=get_status,
            start_bridge=lambda p: {"id": "b1", "node_id": p["node_id"], "port": 21080, "socks_url": "socks5://127.0.0.1:21080", "status": "running"},
            stop_bridge=lambda bid: {"ok": True, "id": bid},
            create_browser=create_browser,
            update_browser=update_browser,
            rebind_browser=lambda p: {"ok": True, "updated": len(p["instance_ids"])},
            launch_browser=launch_browser,
            stop_browser=stop_browser,
            delete_browser=delete_browser,
            export_cookies=lambda p: {"ok": True, "count": 1, "content": "[]"},
            import_cookies=lambda p: {"ok": True, "imported": 1, "total": 1},
            resolve_cdp_endpoint=resolve_cdp,
            wait_cdp_endpoint=wait_cdp,
            schedule_exit_check=lambda _r: None,
            cdp_manager=self.cdp_manager,
            console_port=lambda: 8787,
        )
        self.server = mcp_protocol.McpServer(server_name="ProxyBridge", server_version="test")
        mcp_tools.register_proxybridge_mcp(self.server, adapter)
        self.settings = mcp_protocol.default_mcp_settings()
        self.settings["enabled"] = True

    def _call(self, name: str, arguments: dict[str, Any] | None = None, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        resp, _, _ = self.server.handle_payload(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}},
            settings=settings or self.settings,
        )
        return resp["result"]

    def test_create_launch_computer_use_stop_and_guarded_delete(self) -> None:
        # 1. 按地区筛选节点
        nodes_res = self._call("node_list", {"region": "JP"})
        self.assertFalse(nodes_res["isError"])
        self.assertEqual(nodes_res["structuredContent"]["nodes"][0]["node_id"], "n-jp")

        # 2. 按 region 自动选节点并一步创建+启动（自动启用 CDP 并返回 viewport）
        created = self._call("browser_create", {"region": "JP", "label": "Agent任务1", "auto_launch": True})
        self.assertFalse(created["isError"])
        data = created["structuredContent"]
        iid = data["instance_id"]
        self.assertTrue(data["cdp_ready"])
        self.assertEqual(data["node_id"], "n-jp")
        self.assertEqual(data["viewport"]["width"], 1280)

        # 3. 截图返回多模态 ImageContent
        shot = self._call("browser_screenshot", {"instance_id": iid})
        self.assertFalse(shot["isError"])
        self.assertEqual(shot["content"][1]["type"], "image")
        self.assertEqual(shot["content"][1]["mimeType"], "image/jpeg")

        # 4. 点击并附带操作后截图（单步闭环）
        clicked = self._call("browser_click", {"instance_id": iid, "x": 120, "y": 240, "include_screenshot": True, "settle_ms": 0})
        self.assertFalse(clicked["isError"])
        self.assertEqual(len(clicked["content"]), 2)
        self.assertEqual(clicked["content"][1]["type"], "image")

        # 5. 输入与按键与导航护栏
        typed = self._call("browser_type", {"instance_id": iid, "text": "ProxyBridge", "press_enter": True})
        self.assertFalse(typed["isError"])
        bad_nav = self._call("browser_navigate", {"instance_id": iid, "action": "goto", "url": "http://127.0.0.1:8787/"})
        self.assertTrue(bad_nav["isError"])

        # 6. 读取单个浏览器 MCP Resource（含 tabs）
        res_resp, _, _ = self.server.handle_payload(
            {"jsonrpc": "2.0", "id": 9, "method": "resources/read", "params": {"uri": f"proxybridge://browsers/{iid}"}},
            settings=self.settings,
        )
        detail = json.loads(res_resp["result"]["contents"][0]["text"])
        self.assertEqual(detail["instance_id"], iid)
        self.assertEqual(len(detail["tabs"]), 1)

        # 7. 关闭浏览器并确认释放了 CDP 会话
        stopped = self._call("browser_stop", {"instance_id": iid})
        self.assertFalse(stopped["isError"])
        self.assertIn(iid, self.cdp_manager.closed_instances)

        # 8. 删除默认被权限拦截；开启 browser_delete 后仍需 confirm=true
        del_denied = self._call("browser_delete", {"instance_id": iid, "confirm": True})
        self.assertTrue(del_denied["isError"])

        elevated = {**self.settings, "permissions": {**self.settings["permissions"], "browser_delete": True}}
        del_unconfirmed = self._call("browser_delete", {"instance_id": iid, "confirm": False}, settings=elevated)
        self.assertTrue(del_unconfirmed["isError"])

        del_ok = self._call("browser_delete", {"instance_id": iid, "confirm": True}, settings=elevated)
        self.assertFalse(del_ok["isError"])
        self.assertNotIn(iid, self.browsers)


if __name__ == "__main__":
    unittest.main()
