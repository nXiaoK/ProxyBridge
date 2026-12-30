#!/usr/bin/env python3
"""原生 CDP Computer Use 控制引擎测试：URL 护栏、按键解析、图片尺寸解析与 Mock WebSocket CDP 交互。"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import sys
import threading
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import browser_cdp_controller as cdp  # noqa: E402
import browser_fingerprint as bf  # noqa: E402


# 1x1 像素的最小合法 PNG
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x05\x00\x00\x00\x03\x20\x08\x02\x00\x00\x00\x00\x00\x00\x00"
)


def _server_ws_frame(payload: bytes) -> bytes:
    header = bytearray([0x81])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack(">H", length))
    else:
        header.append(127)
        header.extend(struct.pack(">Q", length))
    return bytes(header) + payload


class MockCdpServer:
    """支持 flatten 多路复用与主动推送事件的内存 WebSocket CDP 服务器。"""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.ws_path = "/devtools/browser/12345678-abcd"
        self.calls: list[dict[str, Any]] = []
        self.trigger_dialog_on_click = False
        self._stop = threading.Event()
        self._conn: socket.socket | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self._conn = conn
            try:
                self._handle(conn)
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _send(self, conn: socket.socket, obj: dict[str, Any]) -> None:
        conn.sendall(_server_ws_frame(json.dumps(obj).encode("utf-8")))

    def _handle(self, conn: socket.socket) -> None:
        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            chunk = conn.recv(4096)
            if not chunk:
                return
            raw.extend(chunk)
        headers = {}
        for line in bytes(raw).split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")[1:]:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
        accept = base64.b64encode(
            hashlib.sha1((headers["sec-websocket-key"] + bf._WEBSOCKET_GUID).encode("ascii")).digest()
        ).decode("ascii")
        conn.sendall(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
        )

        while not self._stop.is_set():
            msg_bytes = bf._read_message(conn)
            if msg_bytes is None:
                return
            req = json.loads(msg_bytes.decode("utf-8"))
            self.calls.append(req)
            req_id = req["id"]
            method = req["method"]
            params = req.get("params") or {}
            sid = req.get("sessionId")

            if method == "Target.getTargets":
                self._send(
                    conn,
                    {
                        "id": req_id,
                        "result": {
                            "targetInfos": [
                                {"targetId": "T1", "type": "page", "title": "Example", "url": "https://example.com/"},
                                {"targetId": "EXT", "type": "page", "title": "Ext", "url": "chrome-extension://abc/bg.html"},
                            ]
                        },
                    },
                )
            elif method == "Target.attachToTarget":
                self._send(conn, {"id": req_id, "result": {"sessionId": f"S-{params['targetId']}"}})
            elif method == "Page.getFrameTree":
                self._send(conn, {"id": req_id, "result": {"frameTree": {"frame": {"id": "F1"}}}})
            elif method == "Page.createIsolatedWorld":
                self._send(conn, {"id": req_id, "result": {"executionContextId": 42}})
            elif method == "Page.getLayoutMetrics":
                self._send(
                    conn,
                    {
                        "id": req_id,
                        "result": {
                            "cssVisualViewport": {"clientWidth": 1280, "clientHeight": 800, "pageX": 0, "pageY": 0},
                            "cssContentSize": {"width": 1280, "height": 2400},
                        },
                    },
                )
            elif method == "Page.navigate":
                self._send(conn, {"id": req_id, "result": {"frameId": "F1"}})
                self._send(conn, {"method": "Page.loadEventFired", "params": {"timestamp": 1}, "sessionId": sid})
            elif method == "Page.captureScreenshot":
                self._send(conn, {"id": req_id, "result": {"data": base64.b64encode(TINY_PNG).decode("ascii")}})
            elif method == "Runtime.evaluate":
                expr = str(params.get("expression") or "")
                if "__pbMcpRefMap" in expr and "MAX_ELEMENTS" in expr:
                    val: Any = {
                        "url": "https://example.com/",
                        "title": "Example",
                        "generation": 1,
                        "viewport": {"width": 1280, "height": 800, "dpr": 2},
                        "scroll": {"x": 0, "y": 0, "width": 1280, "height": 2400},
                        "element_count": 1,
                        "elements": [{"ref": "e1", "tag": "button", "role": "button", "name": "Submit", "in_viewport": True, "bbox": [100, 200, 80, 32], "center": [140, 216]}],
                        "text": "Hello Example",
                    }
                elif "__pbMcpRefMap" in expr and "scrollIntoView" in expr:
                    val = {"ok": True, "x": 140, "y": 216, "bbox": [100, 200, 80, 32], "tag": "button"}
                elif "window.location.href" in expr:
                    val = {"url": "https://example.com/", "title": "Example"}
                elif "devicePixelRatio" in expr:
                    val = 2
                else:
                    val = 42
                self._send(conn, {"id": req_id, "result": {"result": {"value": val}}})
            elif method == "Input.dispatchMouseEvent":
                self._send(conn, {"id": req_id, "result": {}})
                if self.trigger_dialog_on_click and params.get("type") == "mouseReleased":
                    self.trigger_dialog_on_click = False
                    self._send(
                        conn,
                        {
                            "method": "Page.javascriptDialogOpening",
                            "sessionId": sid,
                            "params": {"type": "confirm", "message": "Confirm submit?", "url": "https://example.com/"},
                        },
                    )
            elif method == "Page.handleJavaScriptDialog":
                self._send(conn, {"id": req_id, "result": {}})
                self._send(
                    conn,
                    {"method": "Page.javascriptDialogClosed", "sessionId": sid, "params": {"result": True}},
                )
            else:
                self._send(conn, {"id": req_id, "result": {}})


class CdpPureHelperTests(unittest.TestCase):
    def test_url_guardrail_blocks_internal_schemes_and_console_port(self) -> None:
        self.assertEqual(
            cdp.validate_automation_url("https://example.com/path?a=1", blocked_console_port=8787),
            "https://example.com/path?a=1",
        )
        self.assertEqual(
            cdp.validate_automation_url("http://127.0.0.1:3000/app", blocked_console_port=8787),
            "http://127.0.0.1:3000/app",
        )
        for bad in (
            "file:///etc/passwd",
            "chrome://settings",
            "chrome-extension://abcdef/popup.html",
            "javascript:alert(1)",
            "http://127.0.0.1:8787/",
            "http://localhost:8787/#token=secret",
            "http://[::1]:8787/api/status",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    cdp.validate_automation_url(bad, blocked_console_port=8787)

    def test_parse_image_dimensions_and_key_chords(self) -> None:
        self.assertEqual(cdp.parse_image_dimensions(TINY_PNG, "png"), (1280, 800))

        mods, main, mask, cmds = cdp.parse_key_chord("Meta+a")
        self.assertEqual(len(mods), 1)
        self.assertEqual(main[0], "a")
        self.assertEqual(mask, 4)
        self.assertEqual(cmds, ["selectAll"])

        mods2, main2, mask2, cmds2 = cdp.parse_key_chord("Enter")
        self.assertEqual(mods2, [])
        self.assertEqual(main2[0], "Enter")
        self.assertEqual(mask2, 0)
        self.assertEqual(cmds2, [])

        with self.assertRaises(ValueError):
            cdp.parse_key_chord("UnknownMod+a")


class CdpClientControllerTests(unittest.TestCase):
    def test_full_computer_use_flow_with_mock_cdp_server(self) -> None:
        server = MockCdpServer()
        self.addCleanup(server.close)
        manager = cdp.BrowserCdpManager(console_port_provider=lambda: 8787)
        self.addCleanup(manager.close_all)

        client = manager.get_client("inst1", (server.port, server.ws_path))
        tabs = client.list_tabs()
        self.assertEqual([t["target_id"] for t in tabs], ["T1"])

        # 导航
        nav = client.navigate(action="goto", url="https://example.com/")
        self.assertEqual(nav["target_id"], "T1")
        with self.assertRaises(ValueError):
            client.navigate(action="goto", url="http://127.0.0.1:8787/")

        # 快照 + HiDPI 1:1 截图（dpr=2 -> clip.scale=0.5）
        snap = client.snapshot()
        self.assertEqual(snap["element_count"], 1)
        self.assertEqual(snap["elements"][0]["ref"], "e1")

        shot = client.screenshot(fmt="png")
        self.assertEqual(shot["viewport_width"], 1280)
        self.assertEqual(shot["image_width"], 1280)
        self.assertEqual(shot["dpr"], 2.0)
        shot_calls = [c for c in server.calls if c["method"] == "Page.captureScreenshot"]
        self.assertEqual(shot_calls[-1]["params"]["clip"]["scale"], 0.5)
        # 默认不调用 Runtime.enable，避免触发 CDP Runtime 检测；且 DPR 读取必须在隔离上下文内完成。
        self.assertFalse(any(c["method"] == "Runtime.enable" for c in server.calls))
        dpr_evals = [
            c for c in server.calls
            if c["method"] == "Runtime.evaluate" and "devicePixelRatio" in str((c.get("params") or {}).get("expression") or "")
        ]
        self.assertTrue(dpr_evals)
        self.assertTrue(all(int((c.get("params") or {}).get("contextId") or 0) > 0 for c in dpr_evals))

        # ref 点击、滚轮、输入、快捷键与弹窗防死锁
        server.trigger_dialog_on_click = True
        clicked = client.click(ref="e1", hold_ms=0)
        self.assertEqual(clicked["resolved_by"], "ref")
        self.assertEqual((clicked["x"], clicked["y"]), (140.0, 216.0))

        # 给 Reader 线程片刻处理 dialogOpening 事件，随后操作应立即提示弹窗而非挂死
        import time

        time.sleep(0.05)
        with self.assertRaises(cdp.CdpError) as ctx:
            client.scroll(direction="down", amount=300)
        self.assertIn("browser_dialog", str(ctx.exception))

        # 处理弹窗后恢复正常交互
        dlg = client.handle_dialog(action="accept")
        self.assertEqual(dlg["action"], "accept")
        scrolled = client.scroll(direction="down", amount=300)
        self.assertEqual(scrolled["delta_y"], 300.0)
        typed = client.type_text("你好 ProxyBridge", press_enter=True)
        self.assertEqual(typed["typed_chars"], len("你好 ProxyBridge"))
        eval_res = client.evaluate("1 + 41")
        self.assertEqual(eval_res["value"], 42)
        # 显式请求 enable_runtime=True 时才开启 Runtime.enable。
        client.ensure_page_session("T1", enable_runtime=True)
        self.assertTrue(any(c["method"] == "Runtime.enable" for c in server.calls))


if __name__ == "__main__":
    unittest.main()
