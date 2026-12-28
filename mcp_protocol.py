"""ProxyBridge 纯标准库 MCP（Model Context Protocol）协议引擎与 Stdio 桥接器。

本模块不依赖任何第三方包，遵循 MCP Streamable HTTP（2025-03-26 / 2025-06-18）
与 JSON-RPC 2.0 规范，提供：
- MCP 配置规范化与权限模型定义（含中文配置说明）；
- 会话管理、SSE 通知分发与工具调用审计；
- Tools / Resources 注册、JSON-RPC 分发与多模态结果封装；
- 面向仅支持 stdio 客户端的轻量桥接器（转发至本机运行中的 ProxyBridge HTTP /mcp）。
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


# ---------------------------------------------------------------------------
# 协议与限制常量
# ---------------------------------------------------------------------------

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MCP_BODY_LIMIT = 4 * 1024 * 1024
MCP_SESSION_HEADER = "Mcp-Session-Id"
MCP_PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
MCP_SESSION_IDLE_TTL_SECONDS = 2 * 60 * 60
MCP_AUDIT_MAX_ENTRIES = 200
MCP_MAX_SESSIONS_MIN = 1
MCP_MAX_SESSIONS_MAX = 32
MCP_MAX_SESSIONS_DEFAULT = 8
MCP_ALLOWED_CIDR_LIMIT = 32
MCP_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~-]{24,256}")

# JSON-RPC 2.0 标准错误码
JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603
JSONRPC_PERMISSION_DENIED = -32003

# 权限范围定义：键名 -> (默认开关, 中文说明)
# 注意：高危能力（删除浏览器及 Profile、Cookie 读写、执行任意页面 JS）默认关闭，
# 必须由用户在控制台显式勾选后才会开放给外部 Agent。
MCP_PERMISSION_DEFINITIONS: dict[str, tuple[bool, str]] = {
    "read": (True, "只读查询状态、节点、浏览器列表、页面截图与结构化快照"),
    "browser_lifecycle": (True, "创建、修改、启动、停止指纹浏览器及关联节点代理"),
    "browser_interact": (True, "执行 Computer Use 交互（标签页、导航、点击、输入、滚动、按键、等待、弹窗）"),
    "browser_delete": (False, "高危：永久删除浏览器记录及本地 Profile 数据目录"),
    "browser_cookies": (False, "高危：导出或导入浏览器中的登录 Cookie"),
    "browser_eval": (False, "高危：在浏览器页面上下文中执行任意 JavaScript 表达式"),
}

# 审计日志中必须脱敏的参数键名，避免密码、Cookie、Token 或输入正文落入审计记录。
AUDIT_SENSITIVE_KEYS = frozenset(
    {
        "token",
        "password",
        "secret",
        "cookie",
        "cookies",
        "content",
        "authorization",
        "text",
        "prompt_text",
        "expression",
    }
)


# ---------------------------------------------------------------------------
# MCP 本地配置规范化（所有配置项均附中文说明）
# ---------------------------------------------------------------------------


def default_mcp_permissions() -> dict[str, bool]:
    """返回默认 MCP 权限集合：常规控制默认开启，破坏性/敏感操作默认关闭。"""
    return {key: default_enabled for key, (default_enabled, _desc) in MCP_PERMISSION_DEFINITIONS.items()}


def default_mcp_settings() -> dict[str, Any]:
    """返回 MCP 服务默认配置（仅存储在本机 state.json，不参与 WebDAV 同步）。

    字段说明：
    - enabled: 总开关，默认 False；只有显式开启后 /mcp 端点才对外提供服务。
    - token: 独立 Bearer 认证令牌，首次开启时自动生成；支持轮换并即时踢出旧会话。
    - allow_lan: 是否允许局域网设备调用 /mcp，默认 False（仅允许本机回环访问）。
    - allowed_cidrs: allow_lan 开启时的客户端 IP/CIDR 白名单，本机回环地址始终允许。
    - permissions: 细粒度操作权限开关，参见 MCP_PERMISSION_DEFINITIONS。
    - max_sessions: 允许同时保持的最大 MCP 活跃会话数（1..32，默认 8）。
    - default_enable_cdp: 通过 MCP 启动浏览器时是否默认开启本机 CDP（Computer Use 必需）。
    - auto_screenshot_on_action: 交互工具未显式传 include_screenshot 时是否默认附带操作后截图。
    """
    return {
        "enabled": False,
        "token": "",
        "allow_lan": False,
        "allowed_cidrs": ["127.0.0.1/32", "::1/128"],
        "permissions": default_mcp_permissions(),
        "max_sessions": MCP_MAX_SESSIONS_DEFAULT,
        "default_enable_cdp": True,
        "auto_screenshot_on_action": False,
    }


def new_mcp_token() -> str:
    """生成高熵 MCP Bearer Token（URL 安全字符集）。"""
    return secrets.token_urlsafe(32)


def mcp_tokens_equal(provided: str, expected: str) -> bool:
    """使用常量时间比对校验 MCP Bearer Token，防止时序侧信道泄露。"""
    if not provided or not expected:
        return False
    return hmac.compare_digest(str(provided), str(expected))


def normalize_mcp_cidrs(value: Any, *, strict: bool = False) -> list[str]:
    """规范化 MCP 允许访问的 IP / CIDR 白名单。"""
    defaults = ["127.0.0.1/32", "::1/128"]
    if value is None:
        return list(defaults)
    if isinstance(value, str):
        raw_items = [item.strip() for item in re.split(r"[\r\n,;]+", value) if item.strip()]
    elif isinstance(value, (list, tuple)):
        raw_items = [str(item or "").strip() for item in value if str(item or "").strip()]
    else:
        if strict:
            raise ValueError("MCP 白名单 CIDR 格式无效")
        return list(defaults)
    if strict and len(raw_items) > MCP_ALLOWED_CIDR_LIMIT:
        raise ValueError(f"MCP 允许的 IP/CIDR 最多 {MCP_ALLOWED_CIDR_LIMIT} 条")
    normalized: list[str] = []
    for raw in raw_items[:MCP_ALLOWED_CIDR_LIMIT]:
        try:
            network = ipaddress.ip_network(raw, strict=False)
        except ValueError as exc:
            if strict:
                raise ValueError(f"无效的 IP/CIDR：{raw}") from exc
            continue
        text = str(network)
        if text not in normalized:
            normalized.append(text)
    if not normalized:
        if strict:
            raise ValueError("至少需要保留一条有效的 IP/CIDR")
        return list(defaults)
    return normalized


def normalize_mcp_permissions(raw: Any, *, strict: bool = False) -> dict[str, bool]:
    """规范化权限开关字典；宽松模式下忽略未知键并回退默认值。"""
    defaults = default_mcp_permissions()
    if raw is None:
        return defaults
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("MCP permissions 必须是对象")
        return defaults
    if strict:
        unknown = sorted(set(raw) - set(defaults))
        if unknown:
            raise ValueError(f"未知的 MCP 权限项：{unknown[0]}")
    result = dict(defaults)
    for key in defaults:
        if key in raw:
            val = raw[key]
            if strict and not isinstance(val, bool):
                raise ValueError(f"MCP 权限项 {key} 必须是布尔值")
            result[key] = val is True
    return result


def normalize_mcp_settings(raw: Any) -> dict[str, Any]:
    """宽松规范化持久化在 state.json 中的 MCP 配置，确保旧版本状态文件平滑兼容。"""
    source = raw if isinstance(raw, dict) else {}
    token = str(source.get("token") or "").strip()
    if token and MCP_TOKEN_PATTERN.fullmatch(token) is None:
        token = ""
    try:
        max_sessions = int(source.get("max_sessions", MCP_MAX_SESSIONS_DEFAULT))
    except (TypeError, ValueError):
        max_sessions = MCP_MAX_SESSIONS_DEFAULT
    max_sessions = min(max(max_sessions, MCP_MAX_SESSIONS_MIN), MCP_MAX_SESSIONS_MAX)
    return {
        "enabled": source.get("enabled") is True,
        "token": token,
        "allow_lan": source.get("allow_lan") is True,
        "allowed_cidrs": normalize_mcp_cidrs(source.get("allowed_cidrs"), strict=False),
        "permissions": normalize_mcp_permissions(source.get("permissions"), strict=False),
        "max_sessions": max_sessions,
        "default_enable_cdp": source.get("default_enable_cdp") is not False,
        "auto_screenshot_on_action": source.get("auto_screenshot_on_action") is True,
    }


def apply_mcp_env_overrides(
    settings: dict[str, Any],
    environ: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, bool]]:
    """合并环境变量覆盖配置。

    支持的环境变量：
    - PROXY_BRIDGE_MCP_ENABLED: 可选，取 1/true/yes 强制开启 MCP，取 0/false/no 强制关闭。
    - PROXY_BRIDGE_MCP_TOKEN: 可选，预设固定 Bearer Token（24-256 位 URL 安全字符），
      适合 Docker 或自动化流水线部署；未设置时使用 state.json 中的持久化 Token。
    """
    env = os.environ if environ is None else environ
    effective = dict(settings)
    effective["permissions"] = dict(settings.get("permissions") or default_mcp_permissions())
    effective["allowed_cidrs"] = list(settings.get("allowed_cidrs") or ["127.0.0.1/32", "::1/128"])
    overrides = {"enabled_by_env": False, "token_by_env": False}

    raw_enabled = str(env.get("PROXY_BRIDGE_MCP_ENABLED") or "").strip().lower()
    if raw_enabled in {"1", "true", "yes", "on"}:
        effective["enabled"] = True
        overrides["enabled_by_env"] = True
    elif raw_enabled in {"0", "false", "no", "off"}:
        effective["enabled"] = False
        overrides["enabled_by_env"] = True

    raw_token = str(env.get("PROXY_BRIDGE_MCP_TOKEN") or "").strip()
    if raw_token:
        if MCP_TOKEN_PATTERN.fullmatch(raw_token) is None:
            raise ValueError("环境变量 PROXY_BRIDGE_MCP_TOKEN 格式无效（需 24-256 位字母、数字或 ._-~）")
        effective["token"] = raw_token
        overrides["token_by_env"] = True

    return effective, overrides


def validate_mcp_settings_patch(
    payload: Any,
    current: dict[str, Any],
) -> dict[str, Any]:
    """严格校验控制台提交的 MCP 配置更新请求，返回新的完整配置字典。"""
    if not isinstance(payload, dict):
        raise ValueError("MCP 设置请求体必须是对象")
    updated = normalize_mcp_settings(current)
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise ValueError("enabled 必须是布尔值")
        updated["enabled"] = payload["enabled"]
    if "allow_lan" in payload:
        if not isinstance(payload["allow_lan"], bool):
            raise ValueError("allow_lan 必须是布尔值")
        updated["allow_lan"] = payload["allow_lan"]
    if "allowed_cidrs" in payload:
        updated["allowed_cidrs"] = normalize_mcp_cidrs(payload["allowed_cidrs"], strict=True)
    if "permissions" in payload:
        merged_perm = dict(updated["permissions"])
        if not isinstance(payload["permissions"], dict):
            raise ValueError("permissions 必须是对象")
        unknown = sorted(set(payload["permissions"]) - set(MCP_PERMISSION_DEFINITIONS))
        if unknown:
            raise ValueError(f"未知的 MCP 权限项：{unknown[0]}")
        for key, value in payload["permissions"].items():
            if not isinstance(value, bool):
                raise ValueError(f"权限项 {key} 必须是布尔值")
            merged_perm[key] = value
        updated["permissions"] = merged_perm
    if "max_sessions" in payload:
        raw_max = payload["max_sessions"]
        if isinstance(raw_max, bool):
            raise ValueError("max_sessions 必须是整数")
        try:
            max_sessions = int(raw_max)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_sessions 必须是整数") from exc
        if not MCP_MAX_SESSIONS_MIN <= max_sessions <= MCP_MAX_SESSIONS_MAX:
            raise ValueError(f"最大会话数需在 {MCP_MAX_SESSIONS_MIN} 到 {MCP_MAX_SESSIONS_MAX} 之间")
        updated["max_sessions"] = max_sessions
    if "default_enable_cdp" in payload:
        if not isinstance(payload["default_enable_cdp"], bool):
            raise ValueError("default_enable_cdp 必须是布尔值")
        updated["default_enable_cdp"] = payload["default_enable_cdp"]
    if "auto_screenshot_on_action" in payload:
        if not isinstance(payload["auto_screenshot_on_action"], bool):
            raise ValueError("auto_screenshot_on_action 必须是布尔值")
        updated["auto_screenshot_on_action"] = payload["auto_screenshot_on_action"]
    if updated["enabled"] and not updated["token"]:
        updated["token"] = new_mcp_token()
    return updated


def client_ip_allowed_for_mcp(client_ip: str, settings: dict[str, Any]) -> bool:
    """校验调用方 IP 是否满足 MCP 网络访问范围（默认仅本机回环）。"""
    raw = str(client_ip or "").strip()
    if not raw:
        return False
    # 去除 IPv6 作用域后缀（如 fe80::1%en0）
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return True
    if settings.get("allow_lan") is not True:
        return False
    for cidr in settings.get("allowed_cidrs") or []:
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if addr.version == network.version and addr in network:
            return True
    return False


# ---------------------------------------------------------------------------
# 协议数据结构与服务端引擎
# ---------------------------------------------------------------------------


class McpToolError(RuntimeError):
    """MCP 工具执行业务错误，会以结构化 isError=true 形式返回给 Agent。"""

    def __init__(self, message: str, *, code: str = "tool_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class McpCallContext:
    session_id: str
    remote_addr: str
    permissions: dict[str, bool]
    settings: dict[str, Any]
    progress_callback: Callable[[float, float | None, str], None] | None = None

    def report_progress(self, progress: float, total: float | None = None, message: str = "") -> None:
        if self.progress_callback is not None:
            try:
                self.progress_callback(progress, total, message)
            except Exception:
                pass


@dataclass
class McpToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    permission: str
    handler: Callable[[dict[str, Any], McpCallContext], Any]
    annotations: dict[str, Any] = field(default_factory=dict)

    def to_mcp_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.annotations:
            item["annotations"] = dict(self.annotations)
        return item


@dataclass
class McpResourceSpec:
    uri: str
    name: str
    description: str
    mime_type: str
    handler: Callable[[McpCallContext], str]
    permission: str = "read"

    def to_mcp_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }


@dataclass
class McpResourceTemplateSpec:
    uri_template: str
    name: str
    description: str
    mime_type: str
    pattern: re.Pattern[str]
    handler: Callable[[dict[str, str], McpCallContext], str]
    permission: str = "read"

    def to_mcp_dict(self) -> dict[str, Any]:
        return {
            "uriTemplate": self.uri_template,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }


@dataclass
class McpSession:
    session_id: str
    protocol_version: str
    client_info: dict[str, Any]
    remote_addr: str
    created_at: float
    last_seen_at: float
    initialized: bool = False
    sse_queues: list[queue.Queue[dict[str, Any] | None]] = field(default_factory=list)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "protocol_version": self.protocol_version,
            "client_name": str(self.client_info.get("name") or "未知客户端")[:120],
            "client_version": str(self.client_info.get("version") or "")[:64],
            "remote_addr": self.remote_addr,
            "created_at": int(self.created_at),
            "last_seen_at": int(self.last_seen_at),
            "initialized": self.initialized,
            "sse_streams": len(self.sse_queues),
        }


def mcp_content_result(
    content: list[dict[str, Any]],
    *,
    structured: dict[str, Any] | None = None,
    is_error: bool = False,
) -> dict[str, Any]:
    """构造带多模态内容块（文本 / 图片）的 MCP 工具返回值标记字典。"""
    return {
        "_mcp_result": True,
        "content": content,
        "structuredContent": structured,
        "isError": is_error,
    }


def _summarize_audit_arguments(arguments: Any) -> dict[str, Any]:
    """生成脱敏后的参数摘要，用于控制台审计视图与日志。"""
    if not isinstance(arguments, dict):
        return {}
    summary: dict[str, Any] = {}
    for raw_key, value in list(arguments.items())[:16]:
        key = str(raw_key)[:64]
        lowered = key.lower()
        if lowered in AUDIT_SENSITIVE_KEYS or any(term in lowered for term in ("token", "secret", "password", "cookie")):
            if isinstance(value, str):
                summary[key] = f"<redacted:{len(value)} chars>"
            else:
                summary[key] = "<redacted>"
            continue
        if isinstance(value, (bool, int, float)) or value is None:
            summary[key] = value
        elif isinstance(value, str):
            summary[key] = value[:160] + ("…" if len(value) > 160 else "")
        elif isinstance(value, list):
            summary[key] = f"<list:{len(value)}>"
        elif isinstance(value, dict):
            summary[key] = f"<object:{len(value)} keys>"
        else:
            summary[key] = str(value)[:80]
    return summary


def format_sse_message(payload: dict[str, Any], *, event: str = "message") -> bytes:
    """编码单条 MCP Streamable HTTP SSE 事件帧。"""
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {encoded}\n\n".encode("utf-8")


def _jsonrpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _jsonrpc_error(
    request_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": int(code), "message": str(message)[:1000]}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


class McpServer:
    """线程安全的 MCP 协议服务端引擎（纯标准库实现）。"""

    def __init__(
        self,
        *,
        server_name: str = "ProxyBridge",
        server_version: str = "0.0.0",
        instructions: str = "",
        audit_logger: Callable[[str, str], None] | None = None,
        redact_fn: Callable[[str], str] | None = None,
    ) -> None:
        self.server_name = server_name
        self.server_version = server_version
        self.instructions = instructions
        self._audit_logger = audit_logger
        self._redact = redact_fn or (lambda text: text)
        self._lock = threading.RLock()
        self._tools: dict[str, McpToolSpec] = {}
        self._resources: dict[str, McpResourceSpec] = {}
        self._resource_templates: list[McpResourceTemplateSpec] = []
        self._sessions: dict[str, McpSession] = {}
        self._audit: deque[dict[str, Any]] = deque(maxlen=MCP_AUDIT_MAX_ENTRIES)
        self._active_calls: dict[str, dict[str, Any]] = {}

    # -----------------------------------------------------------------------
    # 注册接口
    # -----------------------------------------------------------------------

    def register_tool(self, spec: McpToolSpec) -> None:
        if spec.permission not in MCP_PERMISSION_DEFINITIONS:
            raise ValueError(f"工具 {spec.name} 使用了未知权限项：{spec.permission}")
        with self._lock:
            self._tools[spec.name] = spec

    def register_resource(self, spec: McpResourceSpec) -> None:
        with self._lock:
            self._resources[spec.uri] = spec

    def register_resource_template(self, spec: McpResourceTemplateSpec) -> None:
        with self._lock:
            self._resource_templates.append(spec)

    def tool_names(self) -> list[str]:
        with self._lock:
            return list(self._tools.keys())

    # -----------------------------------------------------------------------
    # 会话与审计管理
    # -----------------------------------------------------------------------

    def _prune_expired_sessions_locked(self, now: float | None = None) -> None:
        current = time.time() if now is None else now
        expired = [
            sid
            for sid, session in self._sessions.items()
            if not session.sse_queues and (current - session.last_seen_at) > MCP_SESSION_IDLE_TTL_SECONDS
        ]
        for sid in expired:
            self._sessions.pop(sid, None)

    def get_session(self, session_id: str) -> McpSession | None:
        if not session_id:
            return None
        with self._lock:
            self._prune_expired_sessions_locked()
            session = self._sessions.get(session_id)
            if session is not None:
                session.last_seen_at = time.time()
            return session

    def attach_sse_queue(self, session_id: str) -> queue.Queue[dict[str, Any] | None] | None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=64)
            session.sse_queues.append(q)
            session.last_seen_at = time.time()
            return q

    def detach_sse_queue(self, session_id: str, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None and q in session.sse_queues:
                session.sse_queues.remove(q)

    def broadcast_notification(self, method: str, params: dict[str, Any] | None = None) -> None:
        """向所有已建立 SSE 流的 MCP 会话广播通知（例如工具或资源列表变更）。"""
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        with self._lock:
            queues = [q for session in self._sessions.values() for q in session.sse_queues]
        for q in queues:
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass

    def disconnect_session(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        for q in list(session.sse_queues):
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
        return True

    def disconnect_all_sessions(self) -> int:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            for q in list(session.sse_queues):
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
        return len(sessions)

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_expired_sessions_locked()
            return [
                session.to_public_dict()
                for session in sorted(self._sessions.values(), key=lambda s: s.last_seen_at, reverse=True)
            ]

    def active_browser_instance_ids(self) -> list[str]:
        """返回当前正在执行 MCP 工具调用的浏览器实例 ID 列表（供前端展示操控中徽章）。"""
        with self._lock:
            ids = {
                str(item.get("instance_id") or "")
                for item in self._active_calls.values()
                if item.get("instance_id")
            }
            return sorted(ids)

    def recent_audit(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            entries = list(self._audit)
        entries.reverse()
        return entries[: max(1, min(int(limit), MCP_AUDIT_MAX_ENTRIES))]

    def _record_audit(
        self,
        *,
        session_id: str,
        remote_addr: str,
        tool: str,
        instance_id: str,
        arguments: Any,
        ok: bool,
        duration_ms: int,
        error: str = "",
    ) -> None:
        entry = {
            "ts": int(time.time()),
            "session_id": session_id[:12] if session_id else "",
            "remote_addr": remote_addr,
            "tool": tool,
            "instance_id": instance_id,
            "arguments": _summarize_audit_arguments(arguments),
            "ok": ok,
            "duration_ms": max(0, int(duration_ms)),
            "error": self._redact(error)[:300] if error else "",
        }
        with self._lock:
            self._audit.append(entry)
        if self._audit_logger is not None:
            level = "info" if ok else "warn"
            target = f" [{instance_id}]" if instance_id else ""
            suffix = f" 失败：{entry['error']}" if not ok and entry["error"] else ""
            try:
                self._audit_logger(
                    f"MCP 调用 {tool}{target} ({entry['duration_ms']}ms){suffix}",
                    level,
                )
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # JSON-RPC 2.0 分发
    # -----------------------------------------------------------------------

    def handle_payload(
        self,
        raw_payload: Any,
        *,
        session_id: str = "",
        remote_addr: str = "127.0.0.1",
        settings: dict[str, Any],
        progress_callback: Callable[[float, float | None, str], None] | None = None,
    ) -> tuple[Any, str, int]:
        """处理单条或批量 JSON-RPC 2.0 消息。

        返回 (response_payload_or_None, active_session_id, http_status)。
        """
        if isinstance(raw_payload, list):
            if not raw_payload:
                return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "JSON-RPC 批处理不能为空"), session_id, 400
            if len(raw_payload) > 32:
                return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "单次批处理消息不能超过 32 条"), session_id, 400
            responses: list[dict[str, Any]] = []
            current_sid = session_id
            for item in raw_payload:
                resp, current_sid, _status = self._handle_single(
                    item,
                    session_id=current_sid,
                    remote_addr=remote_addr,
                    settings=settings,
                    progress_callback=progress_callback,
                )
                if resp is not None:
                    responses.append(resp)
            if not responses:
                return None, current_sid, 202
            return responses, current_sid, 200

        return self._handle_single(
            raw_payload,
            session_id=session_id,
            remote_addr=remote_addr,
            settings=settings,
            progress_callback=progress_callback,
        )

    def _handle_single(
        self,
        message: Any,
        *,
        session_id: str,
        remote_addr: str,
        settings: dict[str, Any],
        progress_callback: Callable[[float, float | None, str], None] | None = None,
    ) -> tuple[dict[str, Any] | None, str, int]:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "无效的 JSON-RPC 2.0 请求"), session_id, 400
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(message.get("id"), JSONRPC_INVALID_REQUEST, "缺少 method 字段"), session_id, 400

        is_notification = "id" not in message
        request_id = message.get("id")
        params = message.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if is_notification:
                return None, session_id, 202
            return _jsonrpc_error(request_id, JSONRPC_INVALID_PARAMS, "params 必须是 JSON 对象"), session_id, 200

        if method == "initialize":
            return self._handle_initialize(request_id, params, remote_addr=remote_addr, settings=settings)

        # 其余方法：如携带了 Mcp-Session-Id，则必须存在；允许无状态单次调用（部分客户端省略 session）
        active_session: McpSession | None = None
        if session_id:
            active_session = self.get_session(session_id)
            if active_session is None:
                return (
                    _jsonrpc_error(request_id, JSONRPC_INVALID_REQUEST, "MCP 会话已过期或已断开，请重新 initialize"),
                    "",
                    404,
                )

        if method == "notifications/initialized":
            if active_session is not None:
                with self._lock:
                    active_session.initialized = True
                    active_session.last_seen_at = time.time()
            return None, session_id, 202

        if method.startswith("notifications/"):
            return None, session_id, 202

        if method == "ping":
            return _jsonrpc_result(request_id, {}), session_id, 200

        if method == "logging/setLevel":
            return _jsonrpc_result(request_id, {}), session_id, 200

        if method == "prompts/list":
            return _jsonrpc_result(request_id, {"prompts": []}), session_id, 200

        permissions = normalize_mcp_permissions(settings.get("permissions"))

        if method == "tools/list":
            with self._lock:
                tools = [
                    spec.to_mcp_dict()
                    for spec in self._tools.values()
                    if permissions.get(spec.permission) is True
                ]
            return _jsonrpc_result(request_id, {"tools": tools}), session_id, 200

        if method == "tools/call":
            result = self._handle_tool_call(
                params,
                session_id=session_id,
                remote_addr=remote_addr,
                permissions=permissions,
                settings=settings,
                progress_callback=progress_callback,
            )
            return _jsonrpc_result(request_id, result), session_id, 200

        if method == "resources/list":
            with self._lock:
                resources = [
                    spec.to_mcp_dict()
                    for spec in self._resources.values()
                    if permissions.get(spec.permission) is True
                ]
            return _jsonrpc_result(request_id, {"resources": resources}), session_id, 200

        if method == "resources/templates/list":
            with self._lock:
                templates = [
                    spec.to_mcp_dict()
                    for spec in self._resource_templates
                    if permissions.get(spec.permission) is True
                ]
            return _jsonrpc_result(request_id, {"resourceTemplates": templates}), session_id, 200

        if method == "resources/read":
            return self._handle_resource_read(
                request_id,
                params,
                session_id=session_id,
                remote_addr=remote_addr,
                permissions=permissions,
                settings=settings,
            ), session_id, 200

        if is_notification:
            return None, session_id, 202
        return _jsonrpc_error(request_id, JSONRPC_METHOD_NOT_FOUND, f"不支持的方法：{method}"), session_id, 200

    def _handle_initialize(
        self,
        request_id: Any,
        params: dict[str, Any],
        *,
        remote_addr: str,
        settings: dict[str, Any],
    ) -> tuple[dict[str, Any], str, int]:
        requested_version = str(params.get("protocolVersion") or "").strip()
        negotiated = (
            requested_version
            if requested_version in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        client_info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        max_sessions = int(settings.get("max_sessions") or MCP_MAX_SESSIONS_DEFAULT)
        now = time.time()
        with self._lock:
            self._prune_expired_sessions_locked(now)
            if len(self._sessions) >= max_sessions:
                return (
                    _jsonrpc_error(
                        request_id,
                        JSONRPC_INTERNAL_ERROR,
                        f"MCP 并发会话数已达到上限（{max_sessions}），请在控制台断开旧会话后重试",
                    ),
                    "",
                    503,
                )
            sid = secrets.token_hex(16)
            self._sessions[sid] = McpSession(
                session_id=sid,
                protocol_version=negotiated,
                client_info=dict(client_info),
                remote_addr=remote_addr,
                created_at=now,
                last_seen_at=now,
            )
        result: dict[str, Any] = {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": True},
                "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": {
                "name": self.server_name,
                "version": self.server_version,
            },
        }
        if self.instructions:
            result["instructions"] = self.instructions
        return _jsonrpc_result(request_id, result), sid, 200

    def _handle_tool_call(
        self,
        params: dict[str, Any],
        *,
        session_id: str,
        remote_addr: str,
        permissions: dict[str, bool],
        settings: dict[str, Any],
        progress_callback: Callable[[float, float | None, str], None] | None,
    ) -> dict[str, Any]:
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return {
                "content": [{"type": "text", "text": "错误：tools/call 的 arguments 必须是 JSON 对象"}],
                "isError": True,
            }

        with self._lock:
            spec = self._tools.get(tool_name)
        if spec is None:
            return {
                "content": [{"type": "text", "text": f"错误：未知工具 {tool_name}"}],
                "isError": True,
            }

        instance_id = str(arguments.get("instance_id") or "")
        started = time.monotonic()
        if permissions.get(spec.permission) is not True:
            _, perm_desc = MCP_PERMISSION_DEFINITIONS[spec.permission]
            msg = f"权限不足：工具 {tool_name} 需要开启 MCP 权限「{spec.permission}」（{perm_desc}），请在 ProxyBridge 控制台「MCP 服务」页面开启后再试。"
            self._record_audit(
                session_id=session_id,
                remote_addr=remote_addr,
                tool=tool_name,
                instance_id=instance_id,
                arguments=arguments,
                ok=False,
                duration_ms=int((time.monotonic() - started) * 1000),
                error=msg,
            )
            return {"content": [{"type": "text", "text": msg}], "isError": True}

        call_token = secrets.token_hex(8)
        with self._lock:
            self._active_calls[call_token] = {
                "tool": tool_name,
                "instance_id": instance_id,
                "session_id": session_id,
                "started_at": time.time(),
            }
        ctx = McpCallContext(
            session_id=session_id,
            remote_addr=remote_addr,
            permissions=permissions,
            settings=settings,
            progress_callback=progress_callback,
        )
        try:
            raw_output = spec.handler(arguments, ctx)
            duration_ms = int((time.monotonic() - started) * 1000)
            formatted = self._format_tool_output(raw_output)
            is_err = bool(formatted.get("isError"))
            self._record_audit(
                session_id=session_id,
                remote_addr=remote_addr,
                tool=tool_name,
                instance_id=instance_id or str((formatted.get("structuredContent") or {}).get("instance_id") or ""),
                arguments=arguments,
                ok=not is_err,
                duration_ms=duration_ms,
                error="" if not is_err else "工具返回错误",
            )
            return formatted
        except (McpToolError, ValueError, RuntimeError) as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            message = self._redact(str(exc))[:1500] or "工具执行失败"
            self._record_audit(
                session_id=session_id,
                remote_addr=remote_addr,
                tool=tool_name,
                instance_id=instance_id,
                arguments=arguments,
                ok=False,
                duration_ms=duration_ms,
                error=message,
            )
            return {
                "content": [{"type": "text", "text": f"错误：{message}"}],
                "isError": True,
            }
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            message = self._redact(str(exc))[:800] or "内部错误"
            self._record_audit(
                session_id=session_id,
                remote_addr=remote_addr,
                tool=tool_name,
                instance_id=instance_id,
                arguments=arguments,
                ok=False,
                duration_ms=duration_ms,
                error=message,
            )
            return {
                "content": [{"type": "text", "text": f"内部错误：{message}"}],
                "isError": True,
            }
        finally:
            with self._lock:
                self._active_calls.pop(call_token, None)

    def _format_tool_output(self, raw_output: Any) -> dict[str, Any]:
        if isinstance(raw_output, dict) and raw_output.get("_mcp_result") is True:
            result: dict[str, Any] = {
                "content": list(raw_output.get("content") or []),
                "isError": bool(raw_output.get("isError")),
            }
            if isinstance(raw_output.get("structuredContent"), dict):
                result["structuredContent"] = raw_output["structuredContent"]
            return result
        if isinstance(raw_output, str):
            return {"content": [{"type": "text", "text": self._redact(raw_output)}], "isError": False}
        text = self._redact(json.dumps(raw_output, ensure_ascii=False, indent=2))
        formatted: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": False}
        if isinstance(raw_output, dict):
            formatted["structuredContent"] = raw_output
        return formatted

    def _handle_resource_read(
        self,
        request_id: Any,
        params: dict[str, Any],
        *,
        session_id: str,
        remote_addr: str,
        permissions: dict[str, bool],
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        uri = str(params.get("uri") or "").strip()
        if not uri:
            return _jsonrpc_error(request_id, JSONRPC_INVALID_PARAMS, "缺少 uri 参数")
        ctx = McpCallContext(
            session_id=session_id,
            remote_addr=remote_addr,
            permissions=permissions,
            settings=settings,
        )
        with self._lock:
            static_spec = self._resources.get(uri)
            templates = list(self._resource_templates)
        try:
            if static_spec is not None:
                if permissions.get(static_spec.permission) is not True:
                    return _jsonrpc_error(request_id, JSONRPC_PERMISSION_DENIED, "缺少读取资源的权限")
                text = static_spec.handler(ctx)
                return _jsonrpc_result(
                    request_id,
                    {"contents": [{"uri": uri, "mimeType": static_spec.mime_type, "text": self._redact(text)}]},
                )
            for tpl in templates:
                match = tpl.pattern.fullmatch(uri)
                if match is not None:
                    if permissions.get(tpl.permission) is not True:
                        return _jsonrpc_error(request_id, JSONRPC_PERMISSION_DENIED, "缺少读取资源的权限")
                    text = tpl.handler(match.groupdict(), ctx)
                    return _jsonrpc_result(
                        request_id,
                        {"contents": [{"uri": uri, "mimeType": tpl.mime_type, "text": self._redact(text)}]},
                    )
        except (McpToolError, ValueError, RuntimeError) as exc:
            return _jsonrpc_error(request_id, JSONRPC_INVALID_PARAMS, self._redact(str(exc)))
        return _jsonrpc_error(request_id, JSONRPC_INVALID_PARAMS, f"未找到资源：{uri}")


# ---------------------------------------------------------------------------
# Stdio 桥接器（兼容仅支持 stdio 的 MCP Client）
# ---------------------------------------------------------------------------


def _read_local_mcp_token(state_path: Path | None) -> str:
    """从本机 state.json 读取持久化 MCP Token（仅用于本机 --mcp-stdio 便捷启动）。"""
    if state_path is None or not state_path.is_file():
        return ""
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        token = str(((data.get("settings") or {}).get("mcp") or {}).get("token") or "").strip()
        return token if MCP_TOKEN_PATTERN.fullmatch(token) else ""
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
        return ""


def run_mcp_stdio_bridge(
    *,
    endpoint_url: str,
    token: str = "",
    state_path: Path | None = None,
    timeout: float = 120.0,
    stdin: Any = None,
    stdout: Any = None,
) -> int:
    """将 stdin/stdout 的 JSON-RPC 2.0 报文桥接到运行中的 ProxyBridge HTTP /mcp 端点。"""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    resolved_token = (
        str(token or "").strip()
        or str(os.environ.get("PROXY_BRIDGE_MCP_TOKEN") or "").strip()
        or _read_local_mcp_token(state_path)
    )
    parsed = urllib.parse.urlsplit(endpoint_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        sys.stderr.write(f"ProxyBridge MCP stdio 桥接地址无效：{endpoint_url}\n")
        return 2
    # 强制直连回环地址，禁止继承系统 HTTP_PROXY 环境变量导致 Token 泄露给外部代理。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    session_id = ""

    def emit(obj: Any) -> None:
        out_stream.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
        out_stream.flush()

    def forward_line(raw_line: str) -> None:
        nonlocal session_id
        text = raw_line.strip()
        if not text:
            return
        try:
            parsed_msg = json.loads(text)
        except json.JSONDecodeError as exc:
            emit(_jsonrpc_error(None, JSONRPC_PARSE_ERROR, f"JSON 解析失败：{exc.msg}"))
            return
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if resolved_token:
            headers["Authorization"] = f"Bearer {resolved_token}"
        if session_id:
            headers[MCP_SESSION_HEADER] = session_id
        req = urllib.request.Request(
            endpoint_url,
            data=text.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                resp_sid = resp.headers.get(MCP_SESSION_HEADER)
                if resp_sid:
                    session_id = resp_sid.strip()
                if resp.status == 202:
                    return
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in content_type:
                    for raw in resp:
                        decoded = raw.decode("utf-8", errors="replace").strip()
                        if decoded.startswith("data:"):
                            payload_str = decoded[5:].strip()
                            if payload_str:
                                try:
                                    emit(json.loads(payload_str))
                                except json.JSONDecodeError:
                                    pass
                else:
                    body = resp.read(MCP_BODY_LIMIT + 1)
                    if body:
                        emit(json.loads(body.decode("utf-8")))
        except urllib.error.HTTPError as exc:
            body = exc.read(65536).decode("utf-8", errors="replace")
            req_id = parsed_msg.get("id") if isinstance(parsed_msg, dict) else None
            try:
                err_obj = json.loads(body)
                if isinstance(err_obj, dict) and err_obj.get("jsonrpc") == "2.0":
                    emit(err_obj)
                    return
                detail = str(err_obj.get("error") or body)
            except json.JSONDecodeError:
                detail = body or f"HTTP {exc.code}"
            if req_id is not None:
                emit(_jsonrpc_error(req_id, JSONRPC_INTERNAL_ERROR, f"ProxyBridge MCP HTTP {exc.code}：{detail[:400]}"))
        except Exception as exc:
            req_id = parsed_msg.get("id") if isinstance(parsed_msg, dict) else None
            if req_id is not None:
                emit(_jsonrpc_error(req_id, JSONRPC_INTERNAL_ERROR, f"无法连接 ProxyBridge MCP 服务：{exc}"))

    try:
        for line in in_stream:
            forward_line(line)
    except KeyboardInterrupt:
        pass
    finally:
        if session_id:
            try:
                headers = {MCP_SESSION_HEADER: session_id}
                if resolved_token:
                    headers["Authorization"] = f"Bearer {resolved_token}"
                req = urllib.request.Request(endpoint_url, headers=headers, method="DELETE")
                opener.open(req, timeout=5.0).close()
            except Exception:
                pass
    return 0
