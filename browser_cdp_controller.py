"""ProxyBridge 原生 CDP 浏览器自动化与 Computer Use 控制引擎（纯 Python 标准库）。

基于 browser_fingerprint.py 的 WebSocket 帧编解码，提供：
- 持久多路复用 CDP 长连接（后台事件读取线程 + flatten 模式多标签页路由）；
- 独立隔离执行环境（Page.createIsolatedWorld）实现零 DOM 污染的元素快照与 ref 定位；
- HiDPI / Retina 1:1 逻辑像素截图（无需第三方图片库、不篡改指纹屏幕参数）及可选 Set-of-Mark 标注；
- 真实 CDP 硬件级输入事件（点击、悬停、拖拽、滚轮、Unicode/拟人输入、组合快捷键）；
- 原生弹窗（alert/confirm/prompt）防死锁监控与响应；
- 导航 URL 安全护栏（拦截 file://、chrome://、javascript: 及 ProxyBridge 控制台回环端口）。
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import random
import re
import socket
import struct
import sys
import threading
import time
import urllib.parse
from collections import deque
from typing import Any, Callable

import browser_fingerprint

CdpError = browser_fingerprint.CdpError

# ---------------------------------------------------------------------------
# 常量与按键映射表
# ---------------------------------------------------------------------------

CDP_CALL_TIMEOUT_DEFAULT = 15.0
CDP_NAVIGATE_TIMEOUT_MAX_MS = 60_000
CDP_WAIT_TIMEOUT_MAX_MS = 30_000
CDP_EVAL_RESULT_MAX_BYTES = 64 * 1024
CDP_CONSOLE_BUFFER_LIMIT = 100
CDP_FULL_PAGE_MAX_HEIGHT = 12_000
CDP_ISOLATED_WORLD_NAME = "proxybridge_mcp_automation"

MODIFIER_FLAGS: dict[str, int] = {
    "alt": 1,
    "option": 1,
    "control": 2,
    "ctrl": 2,
    "meta": 4,
    "command": 4,
    "cmd": 4,
    "super": 4,
    "shift": 8,
}

# 标准按键 -> (CDP key, CDP code, windowsVirtualKeyCode, text)
SPECIAL_KEYS: dict[str, tuple[str, str, int, str]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "space": (" ", "Space", 32, " "),
    " ": (" ", "Space", 32, " "),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
    "insert": ("Insert", "Insert", 45, ""),
    "control": ("Control", "ControlLeft", 17, ""),
    "ctrl": ("Control", "ControlLeft", 17, ""),
    "shift": ("Shift", "ShiftLeft", 16, ""),
    "alt": ("Alt", "AltLeft", 18, ""),
    "option": ("Alt", "AltLeft", 18, ""),
    "meta": ("Meta", "MetaLeft", 91, ""),
    "command": ("Meta", "MetaLeft", 91, ""),
    "cmd": ("Meta", "MetaLeft", 91, ""),
    **{f"f{i}": (f"F{i}", f"F{i}", 111 + i, "") for i in range(1, 13)},
}

# macOS Chromium 上 Meta/Ctrl 组合编辑命令映射，确保输入框全选/复制/粘贴生效。
EDITING_COMMANDS: dict[str, str] = {
    "a": "selectAll",
    "c": "copy",
    "v": "paste",
    "x": "cut",
    "z": "undo",
    "y": "redo",
}


# ---------------------------------------------------------------------------
# URL 安全校验与图片尺寸解析工具
# ---------------------------------------------------------------------------


def validate_automation_url(
    url: str,
    *,
    blocked_console_port: int | None = None,
    allow_about_blank: bool = True,
) -> str:
    """校验通过 MCP 导航或打开的目标网址，防止 SSRF 到本机控制台或危险内部协议。"""
    text = str(url or "").strip()
    if not text:
        raise ValueError("目标网址不能为空")
    if len(text) > 4096:
        raise ValueError("目标网址过长")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("目标网址包含非法控制字符")
    if allow_about_blank and text == "about:blank":
        return text
    parsed = urllib.parse.urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("仅允许访问 http:// 或 https:// 网址，已拦截内部协议")
    hostname = parsed.hostname.strip().lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    is_loopback = hostname in {"localhost", "localhost.localdomain"}
    if not is_loopback:
        try:
            addr = ipaddress.ip_address(hostname)
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            is_loopback = addr.is_loopback or addr.is_unspecified
        except ValueError:
            pass
    if blocked_console_port and is_loopback and port == int(blocked_console_port):
        raise ValueError(
            f"安全限制：禁止通过 MCP 操控浏览器访问 ProxyBridge 控制台地址（端口 {blocked_console_port}）"
        )
    return text


def parse_image_dimensions(data: bytes, fmt: str) -> tuple[int, int]:
    """纯标准库解析 PNG / JPEG 字节头中的真实像素宽高，用于验证截图坐标一致性。"""
    if fmt == "png" and len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    if fmt == "jpeg" and len(data) >= 4 and data[:2] == b"\xff\xd8":
        idx = 2
        length = len(data)
        while idx + 4 <= length:
            while idx < length and data[idx] == 0xFF:
                idx += 1
            if idx >= length:
                break
            marker = data[idx]
            idx += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if idx + 2 > length:
                break
            seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
            if seg_len < 2 or idx + seg_len > length:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if idx + 7 <= length:
                    h, w = struct.unpack(">HH", data[idx + 3 : idx + 7])
                    return int(w), int(h)
                break
            idx += seg_len
    return 0, 0


def parse_key_chord(key_spec: str) -> tuple[list[tuple[str, str, int, str]], tuple[str, str, int, str], int, list[str]]:
    """解析按键表达式（如 'Enter'、'Control+a'、'Meta+Shift+Tab'）。

    返回 (修饰键列表, 主键四元组, CDP modifiers 位掩码, 可选编辑命令列表)。
    """
    raw = str(key_spec or "").strip()
    if not raw:
        raise ValueError("按键参数 key 不能为空")
    parts = [part.strip() for part in raw.split("+") if part.strip()] if raw != "+" else ["+"]
    if not parts:
        raise ValueError("按键参数 key 格式无效")
    modifiers: list[tuple[str, str, int, str]] = []
    modifier_mask = 0
    for token in parts[:-1]:
        lowered = token.lower()
        if lowered not in MODIFIER_FLAGS:
            raise ValueError(f"不支持的修饰键：{token}")
        modifier_mask |= MODIFIER_FLAGS[lowered]
        modifiers.append(SPECIAL_KEYS[lowered])

    main_raw = parts[-1]
    lowered_main = main_raw.lower()
    if lowered_main in SPECIAL_KEYS:
        main_key = SPECIAL_KEYS[lowered_main]
    elif len(main_raw) == 1:
        ch = main_raw
        upper = ch.upper()
        if "A" <= upper <= "Z":
            code = f"Key{upper}"
            vk = ord(upper)
            if ch.isupper():
                modifier_mask |= 8
        elif "0" <= ch <= "9":
            code = f"Digit{ch}"
            vk = ord(ch)
        else:
            code = ""
            vk = ord(upper) if ord(upper) < 128 else 0
        text = "" if (modifier_mask & (1 | 2 | 4)) else ch
        main_key = (ch, code, vk, text)
    else:
        raise ValueError(f"不支持的按键名称：{main_raw}")

    commands: list[str] = []
    if (modifier_mask & (2 | 4)) and lowered_main in EDITING_COMMANDS:
        commands.append(EDITING_COMMANDS[lowered_main])
    return modifiers, main_key, modifier_mask, commands


# ---------------------------------------------------------------------------
# 隔离世界内执行的页面快照 / 元素定位 / 视觉标注脚本（纯只读，无全局变量污染）
# ---------------------------------------------------------------------------

_SNAPSHOT_SCRIPT_TEMPLATE = r"""
(() => {
  const MAX_ELEMENTS = __MAX_ELEMENTS__;
  const MAX_TEXT = __MAX_TEXT__;
  const INCLUDE_TEXT = __INCLUDE_TEXT__;
  const ANNOTATE = __ANNOTATE__;

  const OVERLAY_ID = "__proxybridge_mcp_som_overlay__";
  const oldOverlay = document.getElementById(OVERLAY_ID);
  if (oldOverlay) oldOverlay.remove();

  const vw = window.innerWidth || document.documentElement.clientWidth || 0;
  const vh = window.innerHeight || document.documentElement.clientHeight || 0;
  const scrollX = window.scrollX || document.documentElement.scrollLeft || 0;
  const scrollY = window.scrollY || document.documentElement.scrollTop || 0;
  const scrollWidth = document.documentElement.scrollWidth || vw;
  const scrollHeight = document.documentElement.scrollHeight || vh;

  const INTERACTIVE_TAGS = new Set([
    "A", "BUTTON", "INPUT", "TEXTAREA", "SELECT", "OPTION", "SUMMARY", "DETAILS"
  ]);
  const INTERACTIVE_ROLES = new Set([
    "button", "link", "textbox", "searchbox", "checkbox", "radio", "switch",
    "combobox", "listbox", "option", "menuitem", "menuitemcheckbox",
    "menuitemradio", "tab", "slider", "spinbutton", "treeitem"
  ]);

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (!style) return false;
    if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") <= 0.01) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    return true;
  }

  function isInteractive(el) {
    if (INTERACTIVE_TAGS.has(el.tagName)) {
      if (el.tagName === "INPUT" && (el.type || "").toLowerCase() === "hidden") return false;
      return true;
    }
    const role = (el.getAttribute("role") || "").trim().toLowerCase();
    if (role && INTERACTIVE_ROLES.has(role)) return true;
    if (el.isContentEditable) return true;
    const tabIndex = el.getAttribute("tabindex");
    if (tabIndex !== null && tabIndex !== "" && Number(tabIndex) >= 0) return true;
    if (typeof el.onclick === "function" || el.hasAttribute("onclick")) return true;
    return false;
  }

  function accessibleName(el) {
    const aria = (el.getAttribute("aria-label") || "").trim();
    if (aria) return aria;
    const labelledBy = (el.getAttribute("aria-labelledby") || "").trim();
    if (labelledBy) {
      const text = labelledBy.split(/\s+/).map(id => {
        const node = document.getElementById(id);
        return node ? (node.innerText || node.textContent || "").trim() : "";
      }).filter(Boolean).join(" ");
      if (text) return text;
    }
    if (el.id) {
      try {
        const label = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (label) {
          const t = (label.innerText || label.textContent || "").trim();
          if (t) return t;
        }
      } catch (e) {}
    }
    const placeholder = (el.getAttribute("placeholder") || "").trim();
    if (placeholder) return placeholder;
    const title = (el.getAttribute("title") || "").trim();
    if (title) return title;
    const alt = (el.getAttribute("alt") || "").trim();
    if (alt) return alt;
    const raw = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
    return raw.slice(0, 120);
  }

  function collectElements(root, out) {
    if (!root || out.length >= MAX_ELEMENTS) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
    let node = walker.currentNode;
    while (node && out.length < MAX_ELEMENTS) {
      if (node.nodeType === 1) {
        if (node.id === OVERLAY_ID) {
          node = walker.nextNode();
          continue;
        }
        if (isInteractive(node) && isVisible(node)) {
          out.push(node);
        }
        if (node.shadowRoot) {
          collectElements(node.shadowRoot, out);
        }
      }
      node = walker.nextNode();
    }
  }

  const found = [];
  collectElements(document.body || document.documentElement, found);

  // 仅保存在当前隔离世界的全局对象中，页面主世界完全不可见，也不修改页面 DOM。
  const refMap = new Map();
  globalThis.__pbMcpRefMap = refMap;
  globalThis.__pbMcpRefGen = (globalThis.__pbMcpRefGen || 0) + 1;

  const elements = [];
  let overlayHost = null;
  let overlayShadow = null;
  if (ANNOTATE) {
    overlayHost = document.createElement("div");
    overlayHost.id = OVERLAY_ID;
    overlayHost.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:2147483647;";
    overlayShadow = overlayHost.attachShadow({ mode: "closed" });
  }

  for (let i = 0; i < found.length; i++) {
    const el = found[i];
    const ref = `e${i + 1}`;
    refMap.set(ref, el);
    const rect = el.getBoundingClientRect();
    const inViewport = rect.bottom > 0 && rect.right > 0 && rect.top < vh && rect.left < vw;
    const tag = el.tagName.toLowerCase();
    const role = (el.getAttribute("role") || "").trim().toLowerCase() || (
      tag === "a" ? "link" :
      tag === "button" ? "button" :
      tag === "select" ? "combobox" :
      tag === "textarea" ? "textbox" :
      tag === "input" ? ((el.type || "text").toLowerCase()) : tag
    );
    const item = {
      ref,
      tag,
      role,
      name: accessibleName(el).slice(0, 120),
      in_viewport: inViewport,
      bbox: [Math.round(rect.left), Math.round(rect.top), Math.round(rect.width), Math.round(rect.height)],
      center: [Math.round(rect.left + rect.width / 2), Math.round(rect.top + rect.height / 2)],
    };
    if (tag === "input" || tag === "textarea" || tag === "select") {
      const inputType = (el.type || "").toLowerCase();
      if (inputType === "password") {
        item.value = el.value ? "••••••••" : "";
      } else if (tag === "select") {
        const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
        item.value = opt ? (opt.text || opt.value || "").slice(0, 120) : "";
      } else {
        item.value = String(el.value || "").slice(0, 120);
      }
      if (inputType === "checkbox" || inputType === "radio") {
        item.checked = Boolean(el.checked);
      }
    }
    if (tag === "a" && el.href) {
      item.href = String(el.href).slice(0, 200);
    }
    if (el.disabled) item.disabled = true;
    if (document.activeElement === el) item.focused = true;
    elements.push(item);

    if (ANNOTATE && overlayShadow && inViewport) {
      const box = document.createElement("div");
      const left = Math.max(0, Math.min(vw - 24, rect.left));
      const top = Math.max(0, Math.min(vh - 16, rect.top));
      box.style.cssText =
        `position:fixed;left:${Math.round(rect.left)}px;top:${Math.round(rect.top)}px;` +
        `width:${Math.round(rect.width)}px;height:${Math.round(rect.height)}px;` +
        `border:1.5px solid #ff3b30;box-sizing:border-box;pointer-events:none;`;
      const badge = document.createElement("span");
      badge.textContent = ref;
      badge.style.cssText =
        `position:fixed;left:${Math.round(left)}px;top:${Math.round(top)}px;` +
        `background:#ff3b30;color:#fff;font:700 11px/1.2 monospace;padding:1px 4px;` +
        `border-radius:3px;box-shadow:0 1px 2px rgba(0,0,0,0.4);pointer-events:none;`;
      overlayShadow.appendChild(box);
      overlayShadow.appendChild(badge);
    }
  }

  if (ANNOTATE && overlayHost) {
    (document.documentElement || document.body).appendChild(overlayHost);
  }

  let text = "";
  if (INCLUDE_TEXT && document.body) {
    text = (document.body.innerText || "").replace(/\n{3,}/g, "\n\n").trim();
    if (text.length > MAX_TEXT) {
      text = text.slice(0, MAX_TEXT) + "\n...[已截断]";
    }
  }

  return {
    url: window.location.href,
    title: document.title || "",
    generation: globalThis.__pbMcpRefGen,
    viewport: { width: vw, height: vh, dpr: window.devicePixelRatio || 1 },
    scroll: { x: Math.round(scrollX), y: Math.round(scrollY), width: Math.round(scrollWidth), height: Math.round(scrollHeight) },
    element_count: elements.length,
    elements,
    text,
  };
})()
"""

_CLEANUP_OVERLAY_SCRIPT = r"""
(() => {
  const el = document.getElementById("__proxybridge_mcp_som_overlay__");
  if (el) el.remove();
  return true;
})()
"""

_RESOLVE_TARGET_SCRIPT_TEMPLATE = r"""
(() => {
  const ref = __REF__;
  const selector = __SELECTOR__;
  let el = null;
  if (ref) {
    const map = globalThis.__pbMcpRefMap;
    if (!map || !map.has(ref)) {
      return { ok: false, reason: "ref_stale", message: `元素引用 ${ref} 已过期或不存在，请先重新调用 browser_snapshot` };
    }
    el = map.get(ref);
    if (!el || !el.isConnected) {
      return { ok: false, reason: "ref_stale", message: `元素引用 ${ref} 已从页面移除，请先重新调用 browser_snapshot` };
    }
  } else if (selector) {
    try {
      el = document.querySelector(selector);
    } catch (e) {
      return { ok: false, reason: "invalid_selector", message: `CSS 选择器无效：${e.message}` };
    }
    if (!el) {
      return { ok: false, reason: "not_found", message: `未找到匹配选择器 ${selector} 的元素` };
    }
  } else {
    return { ok: false, reason: "missing_target", message: "缺少定位参数" };
  }
  try {
    el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
  } catch (e) {
    try { el.scrollIntoView(); } catch (e2) {}
  }
  const rect = el.getBoundingClientRect();
  if (rect.width < 1 || rect.height < 1) {
    return { ok: false, reason: "not_visible", message: "目标元素当前不可见或尺寸为 0" };
  }
  return {
    ok: true,
    x: Math.round(rect.left + rect.width / 2),
    y: Math.round(rect.top + rect.height / 2),
    bbox: [Math.round(rect.left), Math.round(rect.top), Math.round(rect.width), Math.round(rect.height)],
    tag: (el.tagName || "").toLowerCase(),
  };
})()
"""


# ---------------------------------------------------------------------------
# 持久多路复用 CDP 浏览器客户端
# ---------------------------------------------------------------------------


class CdpBrowserClient:
    """单个运行中本机浏览器的持久 CDP 会话（仅连接 127.0.0.1）。"""

    def __init__(
        self,
        port: int,
        ws_path: str,
        *,
        connect_timeout: float = 10.0,
        console_port_provider: Callable[[], int | None] | None = None,
    ) -> None:
        if not 1024 <= int(port) <= 65535 or re.fullmatch(r"/devtools/browser/[A-Za-z0-9-]{8,64}", ws_path) is None:
            raise CdpError("CDP 端点无效")
        self.port = int(port)
        self.ws_path = ws_path
        self.connect_timeout = connect_timeout
        self._console_port_provider = console_port_provider

        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._next_id = 1
        self._closed = False
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._reader_thread: threading.Thread | None = None

        # targetId -> sessionId（flatten 模式）
        self._target_sessions: dict[str, str] = {}
        # sessionId -> isolated world contextId
        self._isolated_worlds: dict[str, int] = {}
        # sessionId -> 当前阻塞中的原生弹窗信息
        self._pending_dialogs: dict[str, dict[str, Any]] = {}
        # sessionId -> 最近页面 loadEvent 时间戳
        self._load_events: dict[str, float] = {}
        self._dom_ready_events: dict[str, float] = {}
        self._event_cond = threading.Condition(self._state_lock)
        # sessionId -> Console / Exception 环形缓存（仅在显式开启 Runtime 域后采集）
        self._console_logs: dict[str, deque[dict[str, Any]]] = {}
        # 已显式启用 Runtime.enable 的 sessionId 集合；默认关闭以规避 CDP Runtime 检测。
        self._runtime_enabled_sessions: set[str] = set()
        self._active_target_id: str = ""
        self._last_mouse_pos: tuple[float, float] = (0.0, 0.0)

    def _blocked_console_port(self) -> int | None:
        if self._console_port_provider is None:
            return None
        try:
            return self._console_port_provider()
        except Exception:
            return None

    @property
    def is_closed(self) -> bool:
        with self._state_lock:
            return self._closed or self._sock is None

    def connect(self) -> None:
        try:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=self.connect_timeout)
        except OSError as exc:
            raise CdpError(f"无法连接浏览器 CDP 端口 127.0.0.1:{self.port}：{exc}") from exc
        try:
            self._handshake(sock)
            sock.settimeout(None)
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
        with self._state_lock:
            self._sock = sock
            self._closed = False
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(sock,),
            name=f"cdp-reader-{self.port}",
            daemon=True,
        )
        self._reader_thread.start()

    def _handshake(self, sock: socket.socket) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {self.ws_path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            sock.sendall(request.encode("ascii"))
            response = bytearray()
            while b"\r\n\r\n" not in response:
                chunk = sock.recv(4096)
                if not chunk:
                    raise CdpError("CDP WebSocket 握手失败")
                response.extend(chunk)
                if len(response) > 16384:
                    raise CdpError("CDP 握手响应过大")
        except OSError as exc:
            raise CdpError(f"CDP 握手失败：{exc}") from exc
        head, _, _rest = bytes(response).partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        if not lines or " 101 " not in f"{lines[0]} ":
            raise CdpError(f"CDP 握手被拒绝：{lines[0] if lines else ''}")
        headers = {
            name.strip().lower(): value.strip()
            for name, _, value in (line.partition(":") for line in lines[1:])
        }
        expected = base64.b64encode(
            hashlib.sha1((key + browser_fingerprint._WEBSOCKET_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise CdpError("CDP 握手签名校验失败")

    def _reader_loop(self, sock: socket.socket) -> None:
        try:
            while True:
                raw = browser_fingerprint._read_message(sock)
                if raw is None:
                    break
                try:
                    message = json.loads(raw.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                msg_id = message.get("id")
                if isinstance(msg_id, int):
                    with self._state_lock:
                        waiter = self._pending.pop(msg_id, None)
                    if waiter is not None:
                        event, slot = waiter
                        slot["message"] = message
                        event.set()
                else:
                    self._dispatch_event(message)
        except Exception:
            pass
        finally:
            self._mark_closed("CDP 连接已关闭")

    def _dispatch_event(self, message: dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        sid = str(message.get("sessionId") or "")
        now = time.monotonic()
        with self._state_lock:
            if method == "Page.javascriptDialogOpening" and sid:
                self._pending_dialogs[sid] = {
                    "type": str(params.get("type") or "alert"),
                    "message": str(params.get("message") or "")[:1000],
                    "default_prompt": str(params.get("defaultPrompt") or "")[:500],
                    "url": str(params.get("url") or "")[:500],
                }
                self._event_cond.notify_all()
            elif method == "Page.javascriptDialogClosed" and sid:
                self._pending_dialogs.pop(sid, None)
                self._event_cond.notify_all()
            elif method == "Page.loadEventFired" and sid:
                self._load_events[sid] = now
                self._event_cond.notify_all()
            elif method == "Page.domContentEventFired" and sid:
                self._dom_ready_events[sid] = now
                self._event_cond.notify_all()
            elif method in {"Page.frameNavigated", "Runtime.executionContextsCleared"} and sid:
                # 导航后旧隔离世界失效，下次按需重新创建
                frame = params.get("frame")
                if method == "Runtime.executionContextsCleared" or (
                    isinstance(frame, dict) and not frame.get("parentId")
                ):
                    self._isolated_worlds.pop(sid, None)
                    self._event_cond.notify_all()
            elif method == "Target.detachedFromTarget":
                detached_sid = str(params.get("sessionId") or "")
                for tid, existing_sid in list(self._target_sessions.items()):
                    if existing_sid == detached_sid:
                        self._target_sessions.pop(tid, None)
                        if self._active_target_id == tid:
                            self._active_target_id = ""
                self._isolated_worlds.pop(detached_sid, None)
                self._pending_dialogs.pop(detached_sid, None)
                self._console_logs.pop(detached_sid, None)
                self._runtime_enabled_sessions.discard(detached_sid)
            elif method == "Target.targetDestroyed":
                tid = str(params.get("targetId") or "")
                removed_sid = self._target_sessions.pop(tid, "")
                if removed_sid:
                    self._isolated_worlds.pop(removed_sid, None)
                    self._pending_dialogs.pop(removed_sid, None)
                    self._console_logs.pop(removed_sid, None)
                    self._runtime_enabled_sessions.discard(removed_sid)
                if self._active_target_id == tid:
                    self._active_target_id = ""
            elif method == "Runtime.consoleAPICalled" and sid:
                buf = self._console_logs.setdefault(sid, deque(maxlen=CDP_CONSOLE_BUFFER_LIMIT))
                args = params.get("args") if isinstance(params.get("args"), list) else []
                parts = []
                for arg in args[:6]:
                    if isinstance(arg, dict):
                        val = arg.get("value")
                        if val is None:
                            val = arg.get("description") or arg.get("type") or ""
                        parts.append(str(val)[:200])
                buf.append(
                    {
                        "type": str(params.get("type") or "log"),
                        "text": " ".join(parts)[:500],
                        "ts": int(time.time()),
                    }
                )
            elif method == "Runtime.exceptionThrown" and sid:
                buf = self._console_logs.setdefault(sid, deque(maxlen=CDP_CONSOLE_BUFFER_LIMIT))
                details = params.get("exceptionDetails") if isinstance(params.get("exceptionDetails"), dict) else {}
                exc_obj = details.get("exception") if isinstance(details.get("exception"), dict) else {}
                text = str(exc_obj.get("description") or details.get("text") or "Uncaught exception")[:500]
                buf.append({"type": "exception", "text": text, "ts": int(time.time())})

    def _mark_closed(self, reason: str) -> None:
        with self._state_lock:
            self._closed = True
            sock = self._sock
            self._sock = None
            pending = list(self._pending.values())
            self._pending.clear()
            self._target_sessions.clear()
            self._isolated_worlds.clear()
            self._pending_dialogs.clear()
            self._runtime_enabled_sessions.clear()
            self._event_cond.notify_all()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        for event, slot in pending:
            slot["error"] = reason
            event.set()

    def close(self) -> None:
        with self._state_lock:
            sock = self._sock
        if sock is not None:
            try:
                with self._send_lock:
                    sock.sendall(browser_fingerprint.encode_websocket_frame(b"", opcode=0x8))
            except OSError:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._mark_closed("CDP 会话已关闭")

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = CDP_CALL_TIMEOUT_DEFAULT,
    ) -> dict[str, Any]:
        with self._state_lock:
            if self._closed or self._sock is None:
                raise CdpError("CDP 连接未建立或已关闭")
            sock = self._sock
            req_id = self._next_id
            self._next_id += 1
            event = threading.Event()
            slot: dict[str, Any] = {}
            self._pending[req_id] = (event, slot)

        payload: dict[str, Any] = {"id": req_id, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        frame = browser_fingerprint.encode_websocket_frame(
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )
        try:
            with self._send_lock:
                sock.sendall(frame)
        except OSError as exc:
            with self._state_lock:
                self._pending.pop(req_id, None)
            self._mark_closed(f"CDP 发送失败：{exc}")
            raise CdpError(f"CDP 通信失败：{exc}") from exc

        if not event.wait(timeout=max(0.5, float(timeout))):
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise CdpError(f"CDP 调用超时（{method}）")

        if "error" in slot:
            raise CdpError(str(slot["error"]))
        message = slot.get("message") or {}
        if isinstance(message.get("error"), dict):
            raise CdpError(str(message["error"].get("message") or f"CDP 调用失败：{method}")[:300])
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    # -----------------------------------------------------------------------
    # 标签页与隔离执行环境管理
    # -----------------------------------------------------------------------

    def list_tabs(self) -> list[dict[str, Any]]:
        result = self.call("Target.getTargets")
        targets = result.get("targetInfos") if isinstance(result.get("targetInfos"), list) else []
        pages: list[dict[str, Any]] = []
        with self._state_lock:
            active_id = self._active_target_id
        for item in targets:
            if not isinstance(item, dict) or item.get("type") != "page":
                continue
            url = str(item.get("url") or "")
            if url.startswith(("devtools://", "chrome-extension://")):
                continue
            tid = str(item.get("targetId") or "")
            if not tid:
                continue
            pages.append(
                {
                    "target_id": tid,
                    "title": str(item.get("title") or ""),
                    "url": url,
                    "active": tid == active_id,
                }
            )
        if pages and not any(item["active"] for item in pages):
            pages[0]["active"] = True
        return pages

    def ensure_page_session(
        self,
        target_id: str | None = None,
        *,
        enable_runtime: bool = False,
    ) -> tuple[str, str]:
        """确保已附着到指定（或当前活动）页面标签页，返回 (target_id, session_id)。

        默认仅启用 Page 与 DOM 事件域，不主动调用 Runtime.enable，避免触发反爬站点对
        CDP Runtime 域（如 Error.stack / console 序列化侧信道）的检测；调用方若确实需要
        捕获控制台日志，可显式传入 enable_runtime=True。
        """
        tabs = self.list_tabs()
        chosen_id = str(target_id or "").strip()
        if chosen_id:
            if not any(tab["target_id"] == chosen_id for tab in tabs):
                raise ValueError(f"未找到标签页 target_id={chosen_id}")
        else:
            with self._state_lock:
                current_active = self._active_target_id
            if current_active and any(tab["target_id"] == current_active for tab in tabs):
                chosen_id = current_active
            elif tabs:
                chosen_id = tabs[0]["target_id"]
            else:
                created = self.call("Target.createTarget", {"url": "about:blank"})
                chosen_id = str(created.get("targetId") or "")
                if not chosen_id:
                    raise CdpError("无法创建浏览器标签页")

        with self._state_lock:
            existing_sid = self._target_sessions.get(chosen_id, "")
            self._active_target_id = chosen_id
        if existing_sid:
            if enable_runtime:
                self.enable_runtime_logging(existing_sid)
            return chosen_id, existing_sid

        attached = self.call("Target.attachToTarget", {"targetId": chosen_id, "flatten": True})
        sid = str(attached.get("sessionId") or "")
        if not sid:
            raise CdpError("无法附着到目标标签页")
        with self._state_lock:
            self._target_sessions[chosen_id] = sid
            self._active_target_id = chosen_id
        # 仅启用弹窗/导航所需的 Page 域与 DOM 域；隔离世界失效由 Page.frameNavigated 驱动，无需 Runtime.enable。
        for domain in ("Page.enable", "DOM.enable"):
            try:
                self.call(domain, {}, session_id=sid, timeout=5.0)
            except CdpError:
                pass
        if enable_runtime:
            self.enable_runtime_logging(sid)
        return chosen_id, sid

    def enable_runtime_logging(self, session_id: str) -> None:
        """按需开启 Runtime 事件域以捕获 Console/Exception 日志。"""
        with self._state_lock:
            if session_id in self._runtime_enabled_sessions:
                return
        try:
            self.call("Runtime.enable", {}, session_id=session_id, timeout=5.0)
        except CdpError:
            return
        with self._state_lock:
            self._runtime_enabled_sessions.add(session_id)

    def _require_no_blocking_dialog(self, session_id: str) -> None:
        with self._state_lock:
            dialog = self._pending_dialogs.get(session_id)
        if dialog:
            raise CdpError(
                f"页面存在未处理的原生弹窗（{dialog['type']}）：「{dialog['message']}」。"
                "请先调用 browser_dialog 选择 accept 或 dismiss 处理该弹窗后再继续操作。"
            )

    def _ensure_isolated_world(self, session_id: str) -> int:
        with self._state_lock:
            cached = self._isolated_worlds.get(session_id)
        if cached is not None:
            return cached
        frame_tree = self.call("Page.getFrameTree", {}, session_id=session_id, timeout=10.0)
        frame_id = str(((frame_tree.get("frameTree") or {}).get("frame") or {}).get("id") or "")
        if not frame_id:
            raise CdpError("无法获取页面主 Frame ID")
        created = self.call(
            "Page.createIsolatedWorld",
            {
                "frameId": frame_id,
                "worldName": CDP_ISOLATED_WORLD_NAME,
                "grantUniveralAccess": False,
            },
            session_id=session_id,
            timeout=10.0,
        )
        ctx_id = int(created.get("executionContextId") or 0)
        if ctx_id <= 0:
            raise CdpError("无法创建隔离执行上下文")
        with self._state_lock:
            self._isolated_worlds[session_id] = ctx_id
        return ctx_id

    def _eval_isolated(self, session_id: str, expression: str, *, timeout: float = 15.0) -> Any:
        self._require_no_blocking_dialog(session_id)
        for attempt in range(2):
            ctx_id = self._ensure_isolated_world(session_id)
            try:
                result = self.call(
                    "Runtime.evaluate",
                    {
                        "expression": expression,
                        "contextId": ctx_id,
                        "returnByValue": True,
                        "awaitPromise": True,
                    },
                    session_id=session_id,
                    timeout=timeout,
                )
            except CdpError:
                with self._state_lock:
                    self._isolated_worlds.pop(session_id, None)
                if attempt == 0:
                    continue
                raise
            if result.get("exceptionDetails"):
                desc = str(
                    ((result["exceptionDetails"].get("exception") or {}).get("description"))
                    or result["exceptionDetails"].get("text")
                    or "页面脚本执行异常"
                )
                if attempt == 0 and "Cannot find context" in desc:
                    with self._state_lock:
                        self._isolated_worlds.pop(session_id, None)
                    continue
                raise CdpError(desc[:400])
            return (result.get("result") or {}).get("value")
        raise CdpError("隔离上下文执行失败")

    # -----------------------------------------------------------------------
    # Computer Use 核心能力
    # -----------------------------------------------------------------------

    def manage_tabs(
        self,
        *,
        action: str = "list",
        target_id: str = "",
        url: str = "",
    ) -> dict[str, Any]:
        op = str(action or "list").strip().lower()
        if op not in {"list", "new", "select", "close"}:
            raise ValueError("action 只能是 list、new、select 或 close")
        if op == "list":
            return {"action": "list", "tabs": self.list_tabs()}
        if op == "new":
            safe_url = validate_automation_url(
                url or "about:blank",
                blocked_console_port=self._blocked_console_port(),
                allow_about_blank=True,
            )
            created = self.call("Target.createTarget", {"url": safe_url})
            new_tid = str(created.get("targetId") or "")
            if not new_tid:
                raise CdpError("新建标签页失败")
            try:
                self.call("Target.activateTarget", {"targetId": new_tid})
            except CdpError:
                pass
            self.ensure_page_session(new_tid)
            return {"action": "new", "target_id": new_tid, "url": safe_url, "tabs": self.list_tabs()}
        if op == "select":
            if not target_id:
                raise ValueError("切换标签页需要提供 target_id")
            tid, _sid = self.ensure_page_session(target_id)
            try:
                self.call("Target.activateTarget", {"targetId": tid})
            except CdpError:
                pass
            return {"action": "select", "target_id": tid, "tabs": self.list_tabs()}
        # close
        if not target_id:
            raise ValueError("关闭标签页需要提供 target_id")
        self.call("Target.closeTarget", {"targetId": target_id})
        with self._state_lock:
            removed_sid = self._target_sessions.pop(target_id, "")
            if removed_sid:
                self._isolated_worlds.pop(removed_sid, None)
                self._pending_dialogs.pop(removed_sid, None)
            if self._active_target_id == target_id:
                self._active_target_id = ""
        return {"action": "close", "closed_target_id": target_id, "tabs": self.list_tabs()}

    def get_viewport_metrics(self, session_id: str) -> dict[str, Any]:
        self._require_no_blocking_dialog(session_id)
        metrics = self.call("Page.getLayoutMetrics", {}, session_id=session_id, timeout=10.0)
        css_vp = metrics.get("cssVisualViewport") or metrics.get("visualViewport") or {}
        css_content = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
        width = int(round(float(css_vp.get("clientWidth") or 1280)))
        height = int(round(float(css_vp.get("clientHeight") or 800)))
        content_width = int(round(float(css_content.get("width") or width)))
        content_height = int(round(float(css_content.get("height") or height)))
        try:
            # 在隔离世界中读取 devicePixelRatio，避免在页面主世界直接调用 Runtime.evaluate。
            dpr_val = self._eval_isolated(session_id, "Number(window.devicePixelRatio) || 1", timeout=5.0)
            dpr = float(dpr_val or 1.0)
        except Exception:
            dpr = 1.0
        if not (0.25 <= dpr <= 8.0):
            dpr = 1.0
        return {
            "viewport_width": max(1, width),
            "viewport_height": max(1, height),
            "content_width": max(1, content_width),
            "content_height": max(1, content_height),
            "scroll_x": int(round(float(css_vp.get("pageX") or 0))),
            "scroll_y": int(round(float(css_vp.get("pageY") or 0))),
            "dpr": round(dpr, 3),
        }

    def get_page_summary(self, session_id: str) -> dict[str, Any]:
        with self._state_lock:
            dialog = dict(self._pending_dialogs[session_id]) if session_id in self._pending_dialogs else None
        if dialog:
            return {"url": dialog.get("url", ""), "title": "", "pending_dialog": dialog}
        try:
            val = self._eval_isolated(
                session_id,
                "({url: window.location.href, title: document.title || ''})",
                timeout=5.0,
            )
            if isinstance(val, dict):
                return {"url": str(val.get("url") or ""), "title": str(val.get("title") or "")}
        except Exception:
            pass
        return {"url": "", "title": ""}

    def navigate(
        self,
        *,
        action: str = "goto",
        url: str = "",
        target_id: str | None = None,
        wait_until: str = "load",
        timeout_ms: int = 25_000,
    ) -> dict[str, Any]:
        op = str(action or "goto").strip().lower()
        if op not in {"goto", "back", "forward", "reload"}:
            raise ValueError("action 只能是 goto、back、forward 或 reload")
        wait_mode = str(wait_until or "load").strip().lower()
        if wait_mode not in {"load", "domcontentloaded", "none"}:
            raise ValueError("wait_until 只能是 load、domcontentloaded 或 none")
        timeout_sec = max(1.0, min(float(timeout_ms) / 1000.0, CDP_NAVIGATE_TIMEOUT_MAX_MS / 1000.0))

        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        start_mark = time.monotonic()

        if op == "goto":
            safe_url = validate_automation_url(
                url,
                blocked_console_port=self._blocked_console_port(),
                allow_about_blank=True,
            )
            nav_res = self.call("Page.navigate", {"url": safe_url}, session_id=sid, timeout=timeout_sec)
            if nav_res.get("errorText"):
                raise CdpError(f"页面导航失败：{nav_res['errorText']}")
        elif op == "reload":
            self.call("Page.reload", {"ignoreCache": False}, session_id=sid, timeout=timeout_sec)
        else:
            history = self.call("Page.getNavigationHistory", {}, session_id=sid, timeout=10.0)
            current_index = int(history.get("currentIndex") or 0)
            entries = history.get("entries") if isinstance(history.get("entries"), list) else []
            delta = -1 if op == "back" else 1
            next_index = current_index + delta
            if not (0 <= next_index < len(entries)):
                raise ValueError("无法继续前进或后退：已到达历史记录边界")
            entry_id = int(entries[next_index]["id"])
            self.call("Page.navigateToHistoryEntry", {"entryId": entry_id}, session_id=sid, timeout=timeout_sec)

        if wait_mode != "none":
            self._wait_for_navigation_event(sid, start_mark, wait_mode, timeout_sec)

        summary = self.get_page_summary(sid)
        return {
            "target_id": tid,
            "action": op,
            "url": summary.get("url", ""),
            "title": summary.get("title", ""),
            **({"pending_dialog": summary["pending_dialog"]} if summary.get("pending_dialog") else {}),
        }

    def _wait_for_navigation_event(
        self,
        session_id: str,
        since: float,
        wait_mode: str,
        timeout_sec: float,
    ) -> None:
        deadline = time.monotonic() + timeout_sec
        event_map = self._load_events if wait_mode == "load" else self._dom_ready_events
        with self._state_lock:
            while not self._closed:
                if session_id in self._pending_dialogs:
                    return
                if event_map.get(session_id, 0.0) >= since:
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._event_cond.wait(timeout=min(remaining, 0.25))

    def screenshot(
        self,
        *,
        target_id: str | None = None,
        full_page: bool = False,
        fmt: str = "jpeg",
        quality: int = 80,
        annotate_elements: bool = False,
    ) -> dict[str, Any]:
        image_fmt = str(fmt or "jpeg").strip().lower()
        if image_fmt not in {"jpeg", "png"}:
            raise ValueError("format 只能是 jpeg 或 png")
        quality_val = min(max(int(quality), 10), 100)
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)

        annotated_elements: list[dict[str, Any]] | None = None
        if annotate_elements:
            snap = self.snapshot(target_id=tid, include_text=False, annotate=True)
            annotated_elements = snap.get("elements") or []

        try:
            metrics = self.get_viewport_metrics(sid)
            dpr = float(metrics["dpr"])
            scale = round(1.0 / dpr, 4) if dpr > 0 else 1.0
            if full_page:
                capture_width = metrics["content_width"]
                capture_height = min(metrics["content_height"], CDP_FULL_PAGE_MAX_HEIGHT)
                clip = {
                    "x": 0,
                    "y": 0,
                    "width": capture_width,
                    "height": capture_height,
                    "scale": scale,
                }
            else:
                clip = {
                    "x": metrics["scroll_x"],
                    "y": metrics["scroll_y"],
                    "width": metrics["viewport_width"],
                    "height": metrics["viewport_height"],
                    "scale": scale,
                }
            params: dict[str, Any] = {
                "format": image_fmt,
                "fromSurface": True,
                "clip": clip,
            }
            if image_fmt == "jpeg":
                params["quality"] = quality_val
            if full_page:
                params["captureBeyondViewport"] = True
            result = self.call("Page.captureScreenshot", params, session_id=sid, timeout=20.0)
        finally:
            if annotate_elements:
                try:
                    self._eval_isolated(sid, _CLEANUP_OVERLAY_SCRIPT, timeout=5.0)
                except Exception:
                    pass

        b64_data = str(result.get("data") or "")
        if not b64_data:
            raise CdpError("浏览器未返回截图数据")
        raw_bytes = base64.b64decode(b64_data)
        img_w, img_h = parse_image_dimensions(raw_bytes, image_fmt)
        summary = self.get_page_summary(sid)
        payload: dict[str, Any] = {
            "target_id": tid,
            "url": summary.get("url", ""),
            "title": summary.get("title", ""),
            "mime_type": f"image/{image_fmt}",
            "data_base64": b64_data,
            "bytes": len(raw_bytes),
            "coord_space": "css_viewport",
            "viewport_width": metrics["viewport_width"],
            "viewport_height": metrics["viewport_height"],
            "image_width": img_w or metrics["viewport_width"],
            "image_height": img_h or metrics["viewport_height"],
            "dpr": metrics["dpr"],
            "full_page": bool(full_page),
        }
        if annotated_elements is not None:
            payload["elements"] = annotated_elements
        return payload

    def snapshot(
        self,
        *,
        target_id: str | None = None,
        include_text: bool = True,
        max_elements: int = 150,
        max_text_chars: int = 12_000,
        annotate: bool = False,
    ) -> dict[str, Any]:
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        limit_el = min(max(int(max_elements), 10), 400)
        limit_text = min(max(int(max_text_chars), 500), 60_000)
        script = (
            _SNAPSHOT_SCRIPT_TEMPLATE.replace("__MAX_ELEMENTS__", str(limit_el))
            .replace("__MAX_TEXT__", str(limit_text))
            .replace("__INCLUDE_TEXT__", "true" if include_text else "false")
            .replace("__ANNOTATE__", "true" if annotate else "false")
        )
        data = self._eval_isolated(sid, script, timeout=15.0)
        if not isinstance(data, dict):
            raise CdpError("页面快照返回格式异常")
        with self._state_lock:
            logs = list(self._console_logs.get(sid, []))[-10:]
        data["target_id"] = tid
        if logs:
            data["recent_console"] = logs
        return data

    def _resolve_coordinates(
        self,
        session_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        ref: str = "",
        selector: str = "",
    ) -> tuple[float, float, dict[str, Any]]:
        if ref or selector:
            script = _RESOLVE_TARGET_SCRIPT_TEMPLATE.replace(
                "__REF__", json.dumps(str(ref or ""))
            ).replace("__SELECTOR__", json.dumps(str(selector or "")))
            resolved = self._eval_isolated(session_id, script, timeout=10.0)
            if not isinstance(resolved, dict) or resolved.get("ok") is not True:
                msg = str((resolved or {}).get("message") or "无法定位目标元素")
                raise ValueError(msg)
            return float(resolved["x"]), float(resolved["y"]), {
                "resolved_by": "ref" if ref else "selector",
                "bbox": resolved.get("bbox"),
                "tag": resolved.get("tag"),
            }
        if x is None or y is None:
            raise ValueError("必须提供坐标 (x, y)、元素引用 ref 或 CSS 选择器 selector")
        fx, fy = float(x), float(y)
        if not (-10000 <= fx <= 30000 and -10000 <= fy <= 30000):
            raise ValueError("坐标超出合理范围")
        return fx, fy, {"resolved_by": "coordinates"}

    def _parse_modifier_list(self, modifiers: list[str] | None) -> int:
        mask = 0
        for item in modifiers or []:
            key = str(item or "").strip().lower()
            if key not in MODIFIER_FLAGS:
                raise ValueError(f"不支持的修饰键：{item}")
            mask |= MODIFIER_FLAGS[key]
        return mask

    def click(
        self,
        *,
        target_id: str | None = None,
        x: float | None = None,
        y: float | None = None,
        ref: str = "",
        selector: str = "",
        button: str = "left",
        click_count: int = 1,
        modifiers: list[str] | None = None,
        hold_ms: int | None = None,
    ) -> dict[str, Any]:
        btn = str(button or "left").strip().lower()
        if btn not in {"left", "right", "middle"}:
            raise ValueError("button 只能是 left、right 或 middle")
        clicks = min(max(int(click_count), 1), 3)
        mod_mask = self._parse_modifier_list(modifiers)
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        cx, cy, meta = self._resolve_coordinates(sid, x=x, y=y, ref=ref, selector=selector)
        self.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": cx, "y": cy, "modifiers": mod_mask},
            session_id=sid,
        )
        for index in range(1, clicks + 1):
            self.call(
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": cx,
                    "y": cy,
                    "button": btn,
                    "clickCount": index,
                    "modifiers": mod_mask,
                },
                session_id=sid,
            )
            # 模拟真实鼠标按下到抬起的短暂按压时长，避免 0ms 瞬发点击触发交互行为风控。
            pause_ms = random.randint(25, 65) if hold_ms is None else max(0, min(int(hold_ms), 500))
            if pause_ms > 0:
                time.sleep(pause_ms / 1000.0)
            self.call(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseReleased",
                    "x": cx,
                    "y": cy,
                    "button": btn,
                    "clickCount": index,
                    "modifiers": mod_mask,
                },
                session_id=sid,
            )
            if index < clicks and (hold_ms is None or hold_ms > 0):
                time.sleep(random.randint(35, 75) / 1000.0)
        self._last_mouse_pos = (cx, cy)
        summary = self.get_page_summary(sid)
        return {
            "target_id": tid,
            "x": cx,
            "y": cy,
            "button": btn,
            "click_count": clicks,
            **meta,
            **summary,
        }

    def hover(
        self,
        *,
        target_id: str | None = None,
        x: float | None = None,
        y: float | None = None,
        ref: str = "",
        selector: str = "",
    ) -> dict[str, Any]:
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        cx, cy, meta = self._resolve_coordinates(sid, x=x, y=y, ref=ref, selector=selector)
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy}, session_id=sid)
        self._last_mouse_pos = (cx, cy)
        return {"target_id": tid, "x": cx, "y": cy, **meta}

    def drag(
        self,
        *,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        steps: int = 10,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        step_count = min(max(int(steps), 1), 60)
        sx, sy, ex, ey = float(start_x), float(start_y), float(end_x), float(end_y)
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": sx, "y": sy}, session_id=sid)
        self.call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": sx, "y": sy, "button": "left", "clickCount": 1},
            session_id=sid,
        )
        for i in range(1, step_count + 1):
            ratio = i / step_count
            nx = sx + (ex - sx) * ratio
            ny = sy + (ey - sy) * ratio
            self.call(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": nx, "y": ny, "button": "left", "buttons": 1},
                session_id=sid,
            )
            if step_count > 1:
                time.sleep(0.015)
        self.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": ex, "y": ey, "button": "left", "clickCount": 1},
            session_id=sid,
        )
        self._last_mouse_pos = (ex, ey)
        return {"target_id": tid, "start": [sx, sy], "end": [ex, ey], "steps": step_count}

    def scroll(
        self,
        *,
        target_id: str | None = None,
        direction: str = "",
        amount: int = 600,
        delta_x: float | None = None,
        delta_y: float | None = None,
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        dx = float(delta_x) if delta_x is not None else 0.0
        dy = float(delta_y) if delta_y is not None else 0.0
        if direction:
            dir_norm = str(direction).strip().lower()
            dist = min(max(int(amount), 10), 10_000)
            if dir_norm == "down":
                dy = float(dist)
            elif dir_norm == "up":
                dy = float(-dist)
            elif dir_norm == "right":
                dx = float(dist)
            elif dir_norm == "left":
                dx = float(-dist)
            else:
                raise ValueError("direction 只能是 up、down、left 或 right")
        if dx == 0.0 and dy == 0.0:
            dy = 600.0
        if x is None or y is None:
            metrics = self.get_viewport_metrics(sid)
            px = float(metrics["viewport_width"] / 2)
            py = float(metrics["viewport_height"] / 2)
        else:
            px, py = float(x), float(y)
        self.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": px, "y": py, "deltaX": dx, "deltaY": dy},
            session_id=sid,
        )
        return {"target_id": tid, "x": px, "y": py, "delta_x": dx, "delta_y": dy}

    def press_key(self, key: str, *, target_id: str | None = None) -> dict[str, Any]:
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        modifiers, main_key, mask, commands = parse_key_chord(key)
        for mod_key, mod_code, mod_vk, _ in modifiers:
            self.call(
                "Input.dispatchKeyEvent",
                {
                    "type": "rawKeyDown",
                    "key": mod_key,
                    "code": mod_code,
                    "windowsVirtualKeyCode": mod_vk,
                    "modifiers": mask,
                },
                session_id=sid,
            )
        m_key, m_code, m_vk, m_text = main_key
        down_params: dict[str, Any] = {
            "type": "keyDown" if m_text else "rawKeyDown",
            "key": m_key,
            "windowsVirtualKeyCode": m_vk,
            "modifiers": mask,
        }
        if m_code:
            down_params["code"] = m_code
        if m_text:
            down_params["text"] = m_text
            down_params["unmodifiedText"] = m_text
        if commands:
            down_params["commands"] = commands
        self.call("Input.dispatchKeyEvent", down_params, session_id=sid)
        up_params: dict[str, Any] = {
            "type": "keyUp",
            "key": m_key,
            "windowsVirtualKeyCode": m_vk,
            "modifiers": mask,
        }
        if m_code:
            up_params["code"] = m_code
        self.call("Input.dispatchKeyEvent", up_params, session_id=sid)
        for mod_key, mod_code, mod_vk, _ in reversed(modifiers):
            self.call(
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": mod_key,
                    "code": mod_code,
                    "windowsVirtualKeyCode": mod_vk,
                    "modifiers": 0,
                },
                session_id=sid,
            )
        summary = self.get_page_summary(sid)
        return {"target_id": tid, "key": key, **summary}

    def type_text(
        self,
        text: str,
        *,
        target_id: str | None = None,
        x: float | None = None,
        y: float | None = None,
        ref: str = "",
        selector: str = "",
        clear_first: bool = False,
        press_enter: bool = False,
        delay_ms: int = 0,
    ) -> dict[str, Any]:
        content = str(text if text is not None else "")
        if len(content) > 32_768:
            raise ValueError("单次输入文本不能超过 32768 字符")
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        if ref or selector or (x is not None and y is not None):
            self.click(target_id=tid, x=x, y=y, ref=ref, selector=selector)
        if clear_first:
            # 同时兼容 macOS 与 Windows/Linux 的全选清空
            self.press_key("Meta+a" if sys.platform == "darwin" else "Control+a", target_id=tid)
            self.press_key("Backspace", target_id=tid)
        delay = min(max(int(delay_ms), 0), 250)
        if content:
            if delay > 0:
                for ch in content:
                    self.call("Input.insertText", {"text": ch}, session_id=sid)
                    time.sleep(delay / 1000.0)
            else:
                self.call("Input.insertText", {"text": content}, session_id=sid)
        if press_enter:
            self.press_key("Enter", target_id=tid)
        summary = self.get_page_summary(sid)
        return {"target_id": tid, "typed_chars": len(content), "pressed_enter": bool(press_enter), **summary}

    def wait(
        self,
        *,
        target_id: str | None = None,
        ms: int | None = None,
        selector: str = "",
        text: str = "",
        timeout_ms: int = 10_000,
    ) -> dict[str, Any]:
        if ms is not None and not selector and not text:
            clamped = min(max(int(ms), 0), CDP_WAIT_TIMEOUT_MAX_MS)
            time.sleep(clamped / 1000.0)
            return {"waited_ms": clamped}
        tid, sid = self.ensure_page_session(target_id)
        deadline = time.monotonic() + min(max(int(timeout_ms), 200), CDP_WAIT_TIMEOUT_MAX_MS) / 1000.0
        started = time.monotonic()
        while True:
            self._require_no_blocking_dialog(sid)
            matched = False
            if selector:
                expr = f"Boolean(document.querySelector({json.dumps(selector)}))"
                matched = bool(self._eval_isolated(sid, expr, timeout=5.0))
            elif text:
                expr = f"Boolean((document.body && document.body.innerText || '').includes({json.dumps(text)}))"
                matched = bool(self._eval_isolated(sid, expr, timeout=5.0))
            if matched:
                return {
                    "target_id": tid,
                    "matched": True,
                    "waited_ms": int((time.monotonic() - started) * 1000),
                }
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等待超时（{int((time.monotonic() - started) * 1000)}ms）")
            time.sleep(0.2)

    def handle_dialog(
        self,
        *,
        action: str = "accept",
        prompt_text: str | None = None,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        op = str(action or "accept").strip().lower()
        if op not in {"accept", "dismiss"}:
            raise ValueError("action 只能是 accept 或 dismiss")
        tid, sid = self.ensure_page_session(target_id)
        params: dict[str, Any] = {"accept": op == "accept"}
        if prompt_text is not None and op == "accept":
            params["promptText"] = str(prompt_text)
        with self._state_lock:
            dialog_info = dict(self._pending_dialogs.get(sid) or {})
        self.call("Page.handleJavaScriptDialog", params, session_id=sid, timeout=10.0)
        with self._state_lock:
            self._pending_dialogs.pop(sid, None)
        return {"target_id": tid, "action": op, "dialog": dialog_info}

    def evaluate(
        self,
        expression: str,
        *,
        target_id: str | None = None,
        timeout_ms: int = 10_000,
    ) -> dict[str, Any]:
        expr = str(expression or "").strip()
        if not expr:
            raise ValueError("expression 不能为空")
        if len(expr) > 32_768:
            raise ValueError("expression 过长")
        tid, sid = self.ensure_page_session(target_id)
        self._require_no_blocking_dialog(sid)
        timeout_sec = min(max(int(timeout_ms), 500), 30_000) / 1000.0
        res = self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
            session_id=sid,
            timeout=timeout_sec,
        )
        if res.get("exceptionDetails"):
            desc = str(
                ((res["exceptionDetails"].get("exception") or {}).get("description"))
                or res["exceptionDetails"].get("text")
                or "JavaScript 执行出错"
            )
            raise CdpError(desc[:600])
        val = (res.get("result") or {}).get("value")
        encoded = json.dumps(val, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > CDP_EVAL_RESULT_MAX_BYTES:
            raise ValueError(f"JavaScript 返回结果超过 {CDP_EVAL_RESULT_MAX_BYTES // 1024} KiB 上限，请缩小查询范围")
        return {"target_id": tid, "value": val}


# ---------------------------------------------------------------------------
# 全局 CDP 会话池管理器（单实例操作串行锁 + 生命周期回收）
# ---------------------------------------------------------------------------


class BrowserCdpManager:
    """管理所有运行中本机浏览器的持久 CDP 客户端与单实例串行锁。"""

    def __init__(self, *, console_port_provider: Callable[[], int | None] | None = None) -> None:
        self._lock = threading.RLock()
        self._clients: dict[str, tuple[tuple[int, str], CdpBrowserClient]] = {}
        self._instance_locks: dict[str, threading.Lock] = {}
        self._console_port_provider = console_port_provider

    def instance_lock(self, instance_id: str) -> threading.Lock:
        with self._lock:
            lock = self._instance_locks.get(instance_id)
            if lock is None:
                lock = threading.Lock()
                self._instance_locks[instance_id] = lock
            return lock

    def get_client(self, instance_id: str, endpoint: tuple[int, str]) -> CdpBrowserClient:
        port, ws_path = int(endpoint[0]), str(endpoint[1])
        key = (port, ws_path)
        stale_client: CdpBrowserClient | None = None
        with self._lock:
            existing = self._clients.get(instance_id)
            if existing is not None:
                cached_key, cached_client = existing
                if cached_key == key and not cached_client.is_closed:
                    return cached_client
                self._clients.pop(instance_id, None)
                stale_client = cached_client
        if stale_client is not None:
            stale_client.close()

        client = CdpBrowserClient(
            port,
            ws_path,
            console_port_provider=self._console_port_provider,
        )
        client.connect()
        with self._lock:
            previous = self._clients.get(instance_id)
            if previous is not None:
                previous[1].close()
            self._clients[instance_id] = (key, client)
        return client

    def close_instance(self, instance_id: str) -> None:
        with self._lock:
            entry = self._clients.pop(instance_id, None)
        if entry is not None:
            entry[1].close()

    def close_all(self) -> None:
        with self._lock:
            entries = list(self._clients.values())
            self._clients.clear()
        for _key, client in entries:
            try:
                client.close()
            except Exception:
                pass
