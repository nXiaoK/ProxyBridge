"""ProxyBridge MCP Tools 与 Resources 定义与业务适配层。

将 ProxyBridge 的代理节点、指纹浏览器生命周期与原生 CDP Computer Use 控制能力
暴露为符合 MCP 规范的工具集合，并负责参数校验、同步等待 CDP 就绪、单实例操作串行化
以及多模态（文本 + 截图 ImageContent）响应封装。
"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable

import browser_cdp_controller
import mcp_protocol


@dataclass(frozen=True)
class McpBackendAdapter:
    """将 app.py 中的业务函数注入 MCP 工具层，避免循环导入并便于单元测试替换。"""

    get_status: Callable[[], dict[str, Any]]
    start_bridge: Callable[[dict[str, Any]], dict[str, Any]]
    stop_bridge: Callable[[str], dict[str, Any]]
    create_browser: Callable[[dict[str, Any]], dict[str, Any]]
    update_browser: Callable[[dict[str, Any]], dict[str, Any]]
    rebind_browser: Callable[[dict[str, Any]], dict[str, Any]]
    launch_browser: Callable[[dict[str, Any]], dict[str, Any]]
    stop_browser: Callable[[dict[str, Any]], dict[str, Any]]
    delete_browser: Callable[[dict[str, Any]], dict[str, Any]]
    export_cookies: Callable[[dict[str, Any]], dict[str, Any]]
    import_cookies: Callable[[dict[str, Any]], dict[str, Any]]
    resolve_cdp_endpoint: Callable[[str], tuple[dict[str, Any], tuple[int, str]]]
    wait_cdp_endpoint: Callable[[str, float], tuple[int, str] | None]
    schedule_exit_check: Callable[[dict[str, Any]], None]
    cdp_manager: browser_cdp_controller.BrowserCdpManager
    console_port: Callable[[], int | None]


def _pick_node_for_region(status: dict[str, Any], region_query: str) -> str:
    """按地区关键词自动挑选节点：优先运行中代理，其次延迟最低且测速成功的节点。"""
    needle = str(region_query or "").strip().casefold()
    if not needle:
        raise ValueError("region 不能为空")
    nodes = [n for n in status.get("nodes") or [] if isinstance(n, dict) and not n.get("browser_preserved")]
    matched = [
        n
        for n in nodes
        if needle in str(n.get("region") or "").casefold()
        or needle == str(n.get("region_code") or "").casefold()
        or needle in str(n.get("name") or "").casefold()
    ]
    if not matched:
        raise ValueError(f"未找到匹配地区「{region_query}」的可用节点，请先调用 node_list 查看节点")
    running_node_ids = {
        str(b.get("node_id") or "")
        for b in status.get("bridges") or []
        if isinstance(b, dict) and b.get("status") == "running"
    }
    tests = status.get("tests") if isinstance(status.get("tests"), dict) else {}

    def score(node: dict[str, Any]) -> tuple[int, int, int, str]:
        nid = str(node.get("id") or "")
        is_running = 0 if nid in running_node_ids else 1
        test = tests.get(nid) if isinstance(tests.get(nid), dict) else {}
        test_ok = 0 if test.get("ok") else 1
        latency = int(test.get("latency_ms") or 999_999) if test.get("ok") else 999_999
        return (is_running, test_ok, latency, str(node.get("name") or ""))

    matched.sort(key=score)
    return str(matched[0]["id"])


def _should_attach_screenshot(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> bool:
    if "include_screenshot" in args:
        return args["include_screenshot"] is True
    return ctx.settings.get("auto_screenshot_on_action") is True


def _with_optional_screenshot(
    client: browser_cdp_controller.CdpBrowserClient,
    action_result: dict[str, Any],
    args: dict[str, Any],
    ctx: mcp_protocol.McpCallContext,
) -> Any:
    if not _should_attach_screenshot(args, ctx):
        return action_result
    if action_result.get("pending_dialog"):
        return action_result
    settle_ms = min(max(int(args.get("settle_ms", 300)), 0), 5000)
    if settle_ms > 0:
        time.sleep(settle_ms / 1000.0)
    try:
        shot = client.screenshot(
            target_id=action_result.get("target_id"),
            full_page=False,
            fmt=str(args.get("screenshot_format") or "jpeg"),
            quality=int(args.get("screenshot_quality") or 75),
        )
    except Exception as exc:
        return {**action_result, "screenshot_error": str(exc)[:300]}
    meta = {
        **action_result,
        "url": shot.get("url") or action_result.get("url", ""),
        "title": shot.get("title") or action_result.get("title", ""),
        "screenshot": {
            "coord_space": shot["coord_space"],
            "viewport_width": shot["viewport_width"],
            "viewport_height": shot["viewport_height"],
            "image_width": shot["image_width"],
            "image_height": shot["image_height"],
            "dpr": shot["dpr"],
            "mime_type": shot["mime_type"],
            "bytes": shot["bytes"],
        },
    }
    return mcp_protocol.mcp_content_result(
        [
            {"type": "text", "text": json.dumps(meta, ensure_ascii=False, indent=2)},
            {"type": "image", "data": shot["data_base64"], "mimeType": shot["mime_type"]},
        ],
        structured=meta,
    )


def _format_screenshot_response(shot: dict[str, Any]) -> dict[str, Any]:
    meta = {k: v for k, v in shot.items() if k != "data_base64"}
    return mcp_protocol.mcp_content_result(
        [
            {"type": "text", "text": json.dumps(meta, ensure_ascii=False, indent=2)},
            {"type": "image", "data": shot["data_base64"], "mimeType": shot["mime_type"]},
        ],
        structured=meta,
    )


def _with_cdp_client(
    adapter: McpBackendAdapter,
    instance_id: str,
    fn: Callable[[browser_cdp_controller.CdpBrowserClient], Any],
) -> Any:
    iid = str(instance_id or "").strip()
    if not iid:
        raise ValueError("缺少浏览器实例 ID（instance_id）")
    lock = adapter.cdp_manager.instance_lock(iid)
    with lock:
        _instance, endpoint = adapter.resolve_cdp_endpoint(iid)
        client = adapter.cdp_manager.get_client(iid, endpoint)
        return fn(client)


def register_proxybridge_mcp(server: mcp_protocol.McpServer, adapter: McpBackendAdapter) -> None:
    """向 McpServer 注册全部 ProxyBridge 工具与只读资源。"""

    # -----------------------------------------------------------------------
    # 1. 节点与代理组
    # -----------------------------------------------------------------------

    def handle_status(_args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        st = adapter.get_status()
        bridges = st.get("bridges") or []
        browsers = st.get("browser_instances") or []
        return {
            "runtime": st.get("runtime"),
            "platform": st.get("platform"),
            "features": st.get("features"),
            "mcp_permissions": ctx.permissions,
            "counts": {
                "subscriptions": len(st.get("subscriptions") or []),
                "nodes": len(st.get("nodes") or []),
                "bridges_running": sum(1 for b in bridges if b.get("status") == "running"),
                "browsers_total": len(browsers),
                "browsers_running": sum(1 for b in browsers if b.get("status") in {"running", "starting"}),
            },
            "fingerprint_kernel_ready": bool(st.get("fingerprint_chromium") or st.get("fingerprint_kernels")),
            "cores": {k: bool(v) for k, v in (st.get("cores") or {}).items()},
        }

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="proxybridge_status",
            description="获取 ProxyBridge 当前运行模式（本机/Docker）、MCP 已授权权限、内核就绪情况及代理与浏览器数量摘要。",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            permission="read",
            handler=handle_status,
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        )
    )

    def handle_node_list(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        st = adapter.get_status()
        q = str(args.get("q") or "").strip().casefold()
        region = str(args.get("region") or "").strip().casefold()
        favorite_only = args.get("favorite") is True
        running_only = args.get("running_only") is True
        limit = min(max(int(args.get("limit") or 50), 1), 200)

        bridge_by_node = {
            str(b.get("node_id") or ""): b
            for b in st.get("bridges") or []
            if isinstance(b, dict) and b.get("status") in {"running", "starting"}
        }
        tests = st.get("tests") if isinstance(st.get("tests"), dict) else {}
        items: list[dict[str, Any]] = []
        for node in st.get("nodes") or []:
            if not isinstance(node, dict) or node.get("browser_preserved"):
                continue
            nid = str(node.get("id") or "")
            bridge = bridge_by_node.get(nid)
            if favorite_only and not node.get("favorite"):
                continue
            if running_only and not bridge:
                continue
            if region and region not in str(node.get("region") or "").casefold() and region != str(node.get("region_code") or "").casefold():
                continue
            if q and q not in f"{node.get('name', '')} {node.get('region', '')} {node.get('protocol', '')} {node.get('remark', '')}".casefold():
                continue
            test = tests.get(nid) if isinstance(tests.get(nid), dict) else {}
            items.append(
                {
                    "node_id": nid,
                    "name": node.get("name"),
                    "region": node.get("region"),
                    "region_code": node.get("region_code"),
                    "protocol": node.get("protocol"),
                    "favorite": bool(node.get("favorite")),
                    "running": bool(bridge),
                    "bridge_id": bridge.get("id") if bridge else None,
                    "socks_url": bridge.get("socks_url") if bridge else None,
                    "http_url": bridge.get("http_url") if bridge else None,
                    "latency_ms": test.get("latency_ms") if test.get("ok") else None,
                    "test_ok": test.get("ok") if test else None,
                    "exit_ip": (test.get("exit") or {}).get("ip") if isinstance(test.get("exit"), dict) else None,
                }
            )
        return {"total_matched": len(items), "returned": min(len(items), limit), "nodes": items[:limit]}

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="node_list",
            description="查询可用代理节点列表（支持按关键词、地区、收藏、运行状态筛选），用于选择浏览器绑定的 node_id。",
            input_schema={
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "按节点名称、地区、协议或备注模糊搜索"},
                    "region": {"type": "string", "description": "按地区名称或两位国家码筛选（如 日本、JP、US）"},
                    "favorite": {"type": "boolean", "description": "仅返回收藏节点"},
                    "running_only": {"type": "boolean", "description": "仅返回已启动代理端口的节点"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                },
                "additionalProperties": False,
            },
            permission="read",
            handler=handle_node_list,
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        )
    )

    def handle_bridge_start(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        node_id = str(args.get("node_id") or "").strip()
        if not node_id:
            raise ValueError("缺少 node_id")
        ctx.report_progress(0.2, 1.0, "正在启动节点代理核心...")
        res = adapter.start_bridge(
            {
                "node_id": node_id,
                "core": str(args.get("core") or "auto"),
                "allow_port_fallback": args.get("allow_port_fallback") is True,
            }
        )
        ctx.report_progress(1.0, 1.0, "节点代理已就绪")
        return {
            "ok": True,
            "bridge_id": res.get("id"),
            "node_id": res.get("node_id"),
            "node_name": res.get("node_name"),
            "port": res.get("port"),
            "socks_url": res.get("socks_url"),
            "http_url": res.get("http_url"),
            "core": res.get("core"),
            "status": res.get("status"),
        }

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="bridge_start",
            description="启动指定代理节点的本地 SOCKS5/HTTP 端口（注：启动浏览器时会自动拉起其绑定节点代理）。",
            input_schema={
                "type": "object",
                "required": ["node_id"],
                "properties": {
                    "node_id": {"type": "string", "description": "节点 ID"},
                    "core": {"type": "string", "enum": ["auto", "sing-box", "xray"], "default": "auto"},
                    "allow_port_fallback": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
            permission="browser_lifecycle",
            handler=handle_bridge_start,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_bridge_stop(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        bridge_id = str(args.get("bridge_id") or "").strip()
        node_id = str(args.get("node_id") or "").strip()
        if not bridge_id and node_id:
            st = adapter.get_status()
            match = next(
                (b for b in st.get("bridges") or [] if str(b.get("node_id") or "") == node_id and b.get("status") == "running"),
                None,
            )
            if not match:
                return {"ok": True, "stopped": False, "message": "该节点当前没有运行中的代理"}
            bridge_id = str(match.get("id") or "")
        if not bridge_id:
            raise ValueError("必须提供 bridge_id 或 node_id")
        return adapter.stop_bridge(bridge_id)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="bridge_stop",
            description="停止指定运行中的节点代理端口。",
            input_schema={
                "type": "object",
                "properties": {
                    "bridge_id": {"type": "string", "description": "代理 Bridge ID"},
                    "node_id": {"type": "string", "description": "节点 ID（未传 bridge_id 时按节点查找）"},
                },
                "additionalProperties": False,
            },
            permission="browser_lifecycle",
            handler=handle_bridge_stop,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    # -----------------------------------------------------------------------
    # 2. 浏览器生命周期组
    # -----------------------------------------------------------------------

    def _public_browser_summary(inst: dict[str, Any], node_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
        nid = str(inst.get("node_id") or "")
        node = node_map.get(nid) or {}
        running = inst.get("status") in {"running", "starting"}
        cdp_ready = bool(running and inst.get("cdp_enabled") and inst.get("cdp_port") and inst.get("cdp_ws_path"))
        return {
            "instance_id": inst.get("id"),
            "name": inst.get("name"),
            "label": inst.get("label") or "",
            "group": inst.get("group") or "",
            "node_id": nid,
            "node_name": node.get("name") or inst.get("node_name") or "",
            "node_region": node.get("region") or "",
            "status": inst.get("status"),
            "cdp_enabled": bool(inst.get("cdp_enabled")),
            "cdp_ready": cdp_ready,
            "remote_worker": bool(inst.get("remote_worker")),
            "remote_url": inst.get("remote_url") or "",
            "proxy": inst.get("proxy") or "",
            "fingerprint_seed": inst.get("fingerprint_seed"),
            "exit_check": inst.get("exit_check"),
            "last_used_at": inst.get("last_used_at"),
            "launch_count": inst.get("launch_count", 0),
        }

    def handle_browser_list(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        st = adapter.get_status()
        node_map = {str(n.get("id") or ""): n for n in st.get("nodes") or [] if isinstance(n, dict)}
        node_filter = str(args.get("node_id") or "").strip()
        group_filter = str(args.get("group") or "").strip()
        status_filter = str(args.get("status") or "").strip().lower()
        q = str(args.get("q") or "").strip().casefold()

        results: list[dict[str, Any]] = []
        for inst in st.get("browser_instances") or []:
            if not isinstance(inst, dict):
                continue
            if node_filter and str(inst.get("node_id") or "") != node_filter:
                continue
            if group_filter and str(inst.get("group") or "") != group_filter:
                continue
            if status_filter and str(inst.get("status") or "").lower() != status_filter:
                continue
            summary = _public_browser_summary(inst, node_map)
            if q and q not in f"{summary['name']} {summary['label']} {summary['group']} {summary['node_name']} {summary['instance_id']}".casefold():
                continue
            results.append(summary)
        return {"count": len(results), "browsers": results}

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_list",
            description="列出 ProxyBridge 中已创建的指纹浏览器记录及其绑定节点、运行状态、CDP 就绪情况与出口信息。",
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "按绑定节点 ID 筛选"},
                    "group": {"type": "string", "description": "按分组名筛选"},
                    "status": {"type": "string", "enum": ["running", "starting", "stopping", "stopped", "failed"]},
                    "q": {"type": "string", "description": "按名称、标签、分组或节点名模糊搜索"},
                },
                "additionalProperties": False,
            },
            permission="read",
            handler=handle_browser_list,
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        )
    )

    def _launch_and_wait_cdp(
        payload: dict[str, Any],
        *,
        ensure_cdp: bool,
        wait_seconds: float,
        ctx: mcp_protocol.McpCallContext,
    ) -> dict[str, Any]:
        st = adapter.get_status()
        is_remote = bool((st.get("features") or {}).get("remote_browser"))
        instance_id = str(payload.get("instance_id") or "").strip()

        # 本机模式下按需在启动前自动开启 cdp_enabled，确保启动后可立即执行 Computer Use
        if not is_remote and ensure_cdp and instance_id:
            existing = next(
                (item for item in st.get("browser_instances") or [] if str(item.get("id") or "") == instance_id),
                None,
            )
            if existing is not None and existing.get("cdp_enabled") is not True:
                adapter.update_browser({"instance_id": instance_id, "cdp_enabled": True})

        launch_req: dict[str, Any] = dict(payload)
        if is_remote:
            # Docker 远程模式需要一次性登录凭据；未提供时自动生成强密码
            launch_req.setdefault("username", "proxybridge")
            if not launch_req.get("password"):
                launch_req["password"] = secrets.token_urlsafe(18)

        ctx.report_progress(0.3, 1.0, "正在启动浏览器与绑定节点代理...")
        result = adapter.launch_browser(launch_req)
        try:
            adapter.schedule_exit_check(result)
        except Exception:
            pass

        launched_id = str(result.get("instance_id") or instance_id)
        response: dict[str, Any] = {
            "ok": True,
            "instance_id": launched_id,
            "browser_name": result.get("browser_name"),
            "node_id": result.get("node_id"),
            "node_name": result.get("node_name"),
            "status": "running",
            "proxy": result.get("proxy"),
            "region": result.get("region"),
            "timezone": result.get("timezone"),
            "language": result.get("language"),
            "remote": bool(result.get("remote")),
            "remote_url": result.get("remote_url") or "",
            "cdp_enabled": bool(result.get("cdp_enabled")),
            "cdp_ready": False,
        }
        if not is_remote and ensure_cdp and result.get("cdp_enabled"):
            ctx.report_progress(0.7, 1.0, "正在等待本机 CDP 调试端口就绪...")
            endpoint = adapter.wait_cdp_endpoint(launched_id, wait_seconds)
            if endpoint:
                response["cdp_ready"] = True
                try:
                    client = adapter.cdp_manager.get_client(launched_id, endpoint)
                    tid, sid = client.ensure_page_session()
                    metrics = client.get_viewport_metrics(sid)
                    summary = client.get_page_summary(sid)
                    response["active_target_id"] = tid
                    response["url"] = summary.get("url", "")
                    response["title"] = summary.get("title", "")
                    response["viewport"] = {
                        "width": metrics["viewport_width"],
                        "height": metrics["viewport_height"],
                        "dpr": metrics["dpr"],
                    }
                except Exception as exc:
                    response["cdp_attach_warning"] = str(exc)[:300]
            else:
                response["cdp_warning"] = "浏览器已启动，但在等待时间内尚未检测到 CDP 端口；请稍后重试交互工具"
        ctx.report_progress(1.0, 1.0, "浏览器启动完成")
        return response

    def handle_browser_create(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        node_id = str(args.get("node_id") or "").strip()
        region = str(args.get("region") or "").strip()
        if not node_id:
            if not region:
                raise ValueError("必须提供 node_id，或提供 region 以按地区自动选择可用节点")
            node_id = _pick_node_for_region(adapter.get_status(), region)

        create_payload: dict[str, Any] = {"node_id": node_id, "count": 1}
        for key in ("name", "label", "group", "fingerprint", "kernel_version", "extensions"):
            if key in args and args[key] is not None:
                create_payload[key] = args[key]
        if "start_urls" in args and args["start_urls"] is not None:
            console_port = adapter.console_port()
            validated_urls = [
                browser_cdp_controller.validate_automation_url(
                    str(u), blocked_console_port=console_port, allow_about_blank=False
                )
                for u in (args["start_urls"] if isinstance(args["start_urls"], list) else [args["start_urls"]])
            ]
            create_payload["start_urls"] = validated_urls
        default_cdp = ctx.settings.get("default_enable_cdp") is not False
        create_payload["cdp_enabled"] = args["cdp_enabled"] is True if "cdp_enabled" in args else default_cdp

        created = adapter.create_browser(create_payload)
        instances = created.get("instances") or []
        if not instances:
            raise RuntimeError("创建浏览器失败：未返回新记录")
        record = instances[0]
        instance_id = str(record.get("id") or "")

        if args.get("auto_launch") is True:
            open_url = str(args.get("open_url") or "").strip()
            launch_payload: dict[str, Any] = {
                "instance_id": instance_id,
                "allow_port_fallback": args.get("allow_port_fallback", True) is True,
            }
            if open_url:
                safe_url = browser_cdp_controller.validate_automation_url(
                    open_url, blocked_console_port=adapter.console_port(), allow_about_blank=False
                )
                launch_payload["open_urls"] = [safe_url]
            launched = _launch_and_wait_cdp(
                launch_payload,
                ensure_cdp=bool(create_payload["cdp_enabled"]),
                wait_seconds=float(args.get("wait_for_cdp_seconds") or 20.0),
                ctx=ctx,
            )
            return {**launched, "created": True, "label": record.get("label") or "", "group": record.get("group") or ""}

        return {
            "ok": True,
            "created": True,
            "instance_id": instance_id,
            "name": record.get("name"),
            "label": record.get("label") or "",
            "group": record.get("group") or "",
            "node_id": record.get("node_id"),
            "cdp_enabled": bool(record.get("cdp_enabled")),
            "fingerprint_seed": record.get("fingerprint_seed"),
            "status": record.get("status", "stopped"),
        }

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_create",
            description="创建一个带独立 Profile 和随机指纹的浏览器记录（支持指定 node_id 或按 region 自动选节点），可选 auto_launch=true 一步创建并启动。",
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "绑定的代理节点 ID（与 region 二选一）"},
                    "region": {"type": "string", "description": "未传 node_id 时按地区自动优选节点（如 JP、US、香港）"},
                    "name": {"type": "string", "description": "浏览器名称"},
                    "label": {"type": "string", "description": "备注标签"},
                    "group": {"type": "string", "description": "分组名"},
                    "fingerprint": {"type": "object", "description": "可选指纹配置覆盖（platform/brand/brand_version/hardware_concurrency/disable_spoofing/window_size/timezone_mode/language_mode/geolocation/webrtc_policy 等）"},
                    "start_urls": {"type": "array", "items": {"type": "string"}, "description": "每次启动自动打开的 http(s) 网址"},
                    "cdp_enabled": {"type": "boolean", "description": "是否启用本机 CDP 调试端口（默认开启以支持 Computer Use）"},
                    "auto_launch": {"type": "boolean", "default": False, "description": "创建后是否立即启动并等待 CDP 就绪"},
                    "open_url": {"type": "string", "description": "当 auto_launch=true 时首次打开的目标网址"},
                    "wait_for_cdp_seconds": {"type": "number", "minimum": 1, "maximum": 60, "default": 20},
                },
                "additionalProperties": False,
            },
            permission="browser_lifecycle",
            handler=handle_browser_create,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_update(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        instance_id = str(args.get("instance_id") or "").strip()
        if not instance_id:
            raise ValueError("缺少 instance_id")
        result: dict[str, Any] = {"ok": True, "instance_id": instance_id}
        if args.get("node_id"):
            rebind_res = adapter.rebind_browser(
                {"instance_ids": [instance_id], "node_id": str(args["node_id"]).strip()}
            )
            result["rebound"] = True
            result["rebind_result"] = rebind_res
        patch: dict[str, Any] = {"instance_id": instance_id}
        for key in ("name", "label", "group", "fingerprint", "kernel_version", "cdp_enabled", "extensions"):
            if key in args and args[key] is not None:
                patch[key] = args[key]
        if "start_urls" in args and args["start_urls"] is not None:
            console_port = adapter.console_port()
            patch["start_urls"] = [
                browser_cdp_controller.validate_automation_url(
                    str(u), blocked_console_port=console_port, allow_about_blank=False
                )
                for u in (args["start_urls"] if isinstance(args["start_urls"], list) else [args["start_urls"]])
            ]
        if len(patch) > 1:
            upd = adapter.update_browser(patch)
            result["updated"] = True
            result["restart_required"] = bool(upd.get("restart_required"))
            if isinstance(upd.get("instance"), dict):
                result["instance"] = upd["instance"]
        if not result.get("rebound") and not result.get("updated"):
            raise ValueError("请至少提供一个需要更新的字段")
        return result

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_update",
            description="更新已有浏览器记录的名称、标签、分组、指纹参数、启动网址、CDP 开关或换绑代理节点。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "node_id": {"type": "string", "description": "换绑到新节点（需浏览器处于停止状态）"},
                    "name": {"type": "string"},
                    "label": {"type": "string"},
                    "group": {"type": "string"},
                    "fingerprint": {"type": "object"},
                    "start_urls": {"type": "array", "items": {"type": "string"}},
                    "cdp_enabled": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            permission="browser_lifecycle",
            handler=handle_browser_update,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_launch(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        instance_id = str(args.get("instance_id") or "").strip()
        node_id = str(args.get("node_id") or "").strip()
        region = str(args.get("region") or "").strip()
        ensure_cdp = (
            args["ensure_cdp"] is True
            if "ensure_cdp" in args
            else (ctx.settings.get("default_enable_cdp") is not False)
        )
        wait_seconds = min(max(float(args.get("wait_for_cdp_seconds") or 20.0), 1.0), 60.0)

        if not instance_id:
            if not node_id and region:
                node_id = _pick_node_for_region(adapter.get_status(), region)
            if not node_id:
                raise ValueError("必须提供 instance_id、node_id 或 region")
            # 先按默认参数建记录以便开启 cdp_enabled
            created = adapter.create_browser({"node_id": node_id, "count": 1, "cdp_enabled": ensure_cdp})
            instance_id = str((created.get("instances") or [{}])[0].get("id") or "")

        launch_payload: dict[str, Any] = {
            "instance_id": instance_id,
            "allow_port_fallback": args.get("allow_port_fallback", True) is True,
        }
        open_url = str(args.get("open_url") or "").strip()
        if open_url:
            safe_url = browser_cdp_controller.validate_automation_url(
                open_url, blocked_console_port=adapter.console_port(), allow_about_blank=False
            )
            launch_payload["open_urls"] = [safe_url]
        return _launch_and_wait_cdp(
            launch_payload,
            ensure_cdp=ensure_cdp,
            wait_seconds=wait_seconds,
            ctx=ctx,
        )

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_launch",
            description="启动指定的指纹浏览器实例（或按 node_id/region 新建并启动），自动拉起绑定代理并同步等待 CDP 就绪，返回 instance_id 与视口尺寸以便立即进行 Computer Use 操作。",
            input_schema={
                "type": "object",
                "properties": {
                    "instance_id": {"type": "string", "description": "已有浏览器实例 ID"},
                    "node_id": {"type": "string", "description": "未传 instance_id 时为该节点新建并启动浏览器"},
                    "region": {"type": "string", "description": "未传 instance_id/node_id 时按地区优选节点并启动"},
                    "open_url": {"type": "string", "description": "启动时打开的 http(s) 网址"},
                    "ensure_cdp": {"type": "boolean", "description": "是否自动开启本机 CDP 调试端口（默认按设置开启）"},
                    "wait_for_cdp_seconds": {"type": "number", "minimum": 1, "maximum": 60, "default": 20},
                    "allow_port_fallback": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
            permission="browser_lifecycle",
            handler=handle_browser_launch,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_stop(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        stop_all = args.get("all") is True
        instance_id = str(args.get("instance_id") or "").strip()
        if stop_all:
            st = adapter.get_status()
            active_ids = [
                str(b.get("id") or "")
                for b in st.get("browser_instances") or []
                if isinstance(b, dict) and b.get("status") in {"running", "starting"} and b.get("id")
            ]
            total_killed = 0
            for iid in active_ids:
                adapter.cdp_manager.close_instance(iid)
                res = adapter.stop_browser({"instance_id": iid})
                total_killed += int(res.get("killed_browsers") or 0)
            return {"ok": True, "stopped_instances": active_ids, "killed_browsers": total_killed}
        if not instance_id:
            raise ValueError("必须提供 instance_id 或设置 all=true")
        adapter.cdp_manager.close_instance(instance_id)
        return adapter.stop_browser({"instance_id": instance_id})

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_stop",
            description="关闭指定运行中的指纹浏览器（或设置 all=true 关闭全部），释放 CDP 连接并保留独立 Profile。",
            input_schema={
                "type": "object",
                "properties": {
                    "instance_id": {"type": "string", "description": "要关闭的浏览器实例 ID"},
                    "all": {"type": "boolean", "default": False, "description": "为 true 时关闭全部运行中的浏览器"},
                },
                "additionalProperties": False,
            },
            permission="browser_lifecycle",
            handler=handle_browser_stop,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_delete(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        instance_id = str(args.get("instance_id") or "").strip()
        if not instance_id:
            raise ValueError("缺少 instance_id")
        if args.get("confirm") is not True:
            raise ValueError("删除浏览器及其 Profile 不可恢复，必须显式传入 confirm: true")
        adapter.cdp_manager.close_instance(instance_id)
        return adapter.delete_browser({"instance_id": instance_id})

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_delete",
            description="[高危] 停止并永久删除指定指纹浏览器记录及其本地 Profile 目录（含登录状态与 Cookie）。必须传 confirm=true。",
            input_schema={
                "type": "object",
                "required": ["instance_id", "confirm"],
                "properties": {
                    "instance_id": {"type": "string", "description": "要删除的浏览器实例 ID"},
                    "confirm": {"type": "boolean", "description": "必须为 true 才会执行永久删除"},
                },
                "additionalProperties": False,
            },
            permission="browser_delete",
            handler=handle_browser_delete,
            annotations={"readOnlyHint": False, "destructiveHint": True},
        )
    )

    # -----------------------------------------------------------------------
    # 3. 标签页与导航组
    # -----------------------------------------------------------------------

    def handle_browser_tabs(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        return _with_cdp_client(
            adapter,
            str(args.get("instance_id") or ""),
            lambda client: client.manage_tabs(
                action=str(args.get("action") or "list"),
                target_id=str(args.get("target_id") or ""),
                url=str(args.get("url") or ""),
            ),
        )

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_tabs",
            description="管理运行中浏览器的多标签页：列出(list)、新建(new)、切换激活(select)或关闭(close)标签页。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["list", "new", "select", "close"], "default": "list"},
                    "target_id": {"type": "string", "description": "select/close 时的目标标签页 ID"},
                    "url": {"type": "string", "description": "action=new 时打开的 http(s) 网址"},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_tabs,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_navigate(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> Any:
        def run(client: browser_cdp_controller.CdpBrowserClient) -> Any:
            res = client.navigate(
                action=str(args.get("action") or "goto"),
                url=str(args.get("url") or ""),
                target_id=args.get("target_id"),
                wait_until=str(args.get("wait_until") or "load"),
                timeout_ms=int(args.get("timeout_ms") or 25_000),
            )
            return _with_optional_screenshot(client, res, args, ctx)

        return _with_cdp_client(adapter, str(args.get("instance_id") or ""), run)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_navigate",
            description="在运行中浏览器的标签页访问网址（goto）或执行后退（back）、前进（forward）、刷新（reload）。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["goto", "back", "forward", "reload"], "default": "goto"},
                    "url": {"type": "string", "description": "action=goto 时的目标 http(s) 网址"},
                    "target_id": {"type": "string"},
                    "wait_until": {"type": "string", "enum": ["load", "domcontentloaded", "none"], "default": "load"},
                    "timeout_ms": {"type": "integer", "minimum": 1000, "maximum": 60000, "default": 25000},
                    "include_screenshot": {"type": "boolean", "description": "导航完成后是否直接附带返回视口截图"},
                    "settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 300},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_navigate,
            annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        )
    )

    # -----------------------------------------------------------------------
    # 4. Computer Use 感知层（截图 + 结构化快照）
    # -----------------------------------------------------------------------

    def handle_browser_screenshot(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        shot = _with_cdp_client(
            adapter,
            str(args.get("instance_id") or ""),
            lambda client: client.screenshot(
                target_id=args.get("target_id"),
                full_page=args.get("full_page") is True,
                fmt=str(args.get("format") or "jpeg"),
                quality=int(args.get("quality") or 80),
                annotate_elements=args.get("annotate_elements") is True,
            ),
        )
        return _format_screenshot_response(shot)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_screenshot",
            description="截取浏览器当前页面并返回多模态图片（与 CSS 逻辑点击坐标 1:1 对齐）。可选 annotate_elements=true 叠加 Set-of-Mark 编号（e1, e2...）。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "full_page": {"type": "boolean", "default": False, "description": "是否截取整页长图"},
                    "format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg"},
                    "quality": {"type": "integer", "minimum": 10, "maximum": 100, "default": 80},
                    "annotate_elements": {"type": "boolean", "default": False, "description": "是否在截图上标注可交互元素 ref 编号并返回清单"},
                },
                "additionalProperties": False,
            },
            permission="read",
            handler=handle_browser_screenshot,
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        )
    )

    def handle_browser_snapshot(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        return _with_cdp_client(
            adapter,
            str(args.get("instance_id") or ""),
            lambda client: client.snapshot(
                target_id=args.get("target_id"),
                include_text=args.get("include_text", True) is not False,
                max_elements=int(args.get("max_elements") or 150),
                max_text_chars=int(args.get("max_text_chars") or 12_000),
            ),
        )

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_snapshot",
            description="获取当前页面的结构化语义快照：URL、标题、视口/滚动位置、可交互元素列表（含 ref 如 e1、角色、文本、值及坐标框 bbox）以及页面正文摘要。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "include_text": {"type": "boolean", "default": True},
                    "max_elements": {"type": "integer", "minimum": 10, "maximum": 400, "default": 150},
                    "max_text_chars": {"type": "integer", "minimum": 500, "maximum": 60000, "default": 12000},
                },
                "additionalProperties": False,
            },
            permission="read",
            handler=handle_browser_snapshot,
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        )
    )

    # -----------------------------------------------------------------------
    # 5. Computer Use 执行层（鼠标 / 拖拽 / 滚轮 / 输入 / 快捷键 / 等待 / 弹窗 / 高危）
    # -----------------------------------------------------------------------

    def handle_browser_click(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> Any:
        def run(client: browser_cdp_controller.CdpBrowserClient) -> Any:
            res = client.click(
                target_id=args.get("target_id"),
                x=args.get("x"),
                y=args.get("y"),
                ref=str(args.get("ref") or ""),
                selector=str(args.get("selector") or ""),
                button=str(args.get("button") or "left"),
                click_count=int(args.get("click_count") or 1),
                modifiers=args.get("modifiers") if isinstance(args.get("modifiers"), list) else None,
            )
            return _with_optional_screenshot(client, res, args, ctx)

        return _with_cdp_client(adapter, str(args.get("instance_id") or ""), run)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_click",
            description="在页面执行真实鼠标点击。支持按截图 CSS 坐标 (x, y) 点击，或按 browser_snapshot 返回的元素引用 ref（如 e12）或 CSS selector 点击。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "x": {"type": "number", "description": "视口 CSS X 坐标"},
                    "y": {"type": "number", "description": "视口 CSS Y 坐标"},
                    "ref": {"type": "string", "description": "browser_snapshot/annotate 返回的元素引用（如 e12）"},
                    "selector": {"type": "string", "description": "CSS 选择器"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "click_count": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                    "modifiers": {"type": "array", "items": {"type": "string", "enum": ["Alt", "Control", "Meta", "Shift"]}},
                    "include_screenshot": {"type": "boolean"},
                    "settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 300},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_click,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_hover(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> Any:
        def run(client: browser_cdp_controller.CdpBrowserClient) -> Any:
            res = client.hover(
                target_id=args.get("target_id"),
                x=args.get("x"),
                y=args.get("y"),
                ref=str(args.get("ref") or ""),
                selector=str(args.get("selector") or ""),
            )
            return _with_optional_screenshot(client, res, args, ctx)

        return _with_cdp_client(adapter, str(args.get("instance_id") or ""), run)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_hover",
            description="将鼠标移动到指定坐标 (x, y)、元素 ref 或 CSS selector 上悬停。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "ref": {"type": "string"},
                    "selector": {"type": "string"},
                    "include_screenshot": {"type": "boolean"},
                    "settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 300},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_hover,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_drag(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> Any:
        def run(client: browser_cdp_controller.CdpBrowserClient) -> Any:
            res = client.drag(
                start_x=float(args["start_x"]),
                start_y=float(args["start_y"]),
                end_x=float(args["end_x"]),
                end_y=float(args["end_y"]),
                steps=int(args.get("steps") or 10),
                target_id=args.get("target_id"),
            )
            return _with_optional_screenshot(client, res, args, ctx)

        return _with_cdp_client(adapter, str(args.get("instance_id") or ""), run)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_drag",
            description="按住鼠标左键从 (start_x, start_y) 分步平滑拖拽到 (end_x, end_y)。",
            input_schema={
                "type": "object",
                "required": ["instance_id", "start_x", "start_y", "end_x", "end_y"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "start_x": {"type": "number"},
                    "start_y": {"type": "number"},
                    "end_x": {"type": "number"},
                    "end_y": {"type": "number"},
                    "steps": {"type": "integer", "minimum": 1, "maximum": 60, "default": 10},
                    "include_screenshot": {"type": "boolean"},
                    "settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 300},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_drag,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_scroll(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> Any:
        def run(client: browser_cdp_controller.CdpBrowserClient) -> Any:
            res = client.scroll(
                target_id=args.get("target_id"),
                direction=str(args.get("direction") or ""),
                amount=int(args.get("amount") or 600),
                delta_x=args.get("delta_x"),
                delta_y=args.get("delta_y"),
                x=args.get("x"),
                y=args.get("y"),
            )
            return _with_optional_screenshot(client, res, args, ctx)

        return _with_cdp_client(adapter, str(args.get("instance_id") or ""), run)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_scroll",
            description="在页面或指定坐标 (x, y) 执行滚轮滚动（支持 direction+amount 或自定义 delta_x/delta_y）。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "amount": {"type": "integer", "minimum": 10, "maximum": 10000, "default": 600},
                    "delta_x": {"type": "number"},
                    "delta_y": {"type": "number"},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "include_screenshot": {"type": "boolean"},
                    "settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 300},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_scroll,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_type(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> Any:
        def run(client: browser_cdp_controller.CdpBrowserClient) -> Any:
            res = client.type_text(
                text=str(args.get("text") if args.get("text") is not None else ""),
                target_id=args.get("target_id"),
                x=args.get("x"),
                y=args.get("y"),
                ref=str(args.get("ref") or ""),
                selector=str(args.get("selector") or ""),
                clear_first=args.get("clear_first") is True,
                press_enter=args.get("press_enter") is True,
                delay_ms=int(args.get("delay_ms") or 0),
            )
            return _with_optional_screenshot(client, res, args, ctx)

        return _with_cdp_client(adapter, str(args.get("instance_id") or ""), run)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_type",
            description="在当前焦点或指定元素（ref / selector / (x, y)）输入文本（完整支持中文与 Unicode），可选先清空或输入后按回车。",
            input_schema={
                "type": "object",
                "required": ["instance_id", "text"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "text": {"type": "string", "description": "要输入的文本内容"},
                    "ref": {"type": "string"},
                    "selector": {"type": "string"},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "clear_first": {"type": "boolean", "default": False, "description": "输入前是否全选并清空"},
                    "press_enter": {"type": "boolean", "default": False, "description": "输入后是否按 Enter"},
                    "delay_ms": {"type": "integer", "minimum": 0, "maximum": 250, "default": 0, "description": "逐字输入间隔毫秒"},
                    "include_screenshot": {"type": "boolean"},
                    "settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 300},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_type,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_key(args: dict[str, Any], ctx: mcp_protocol.McpCallContext) -> Any:
        def run(client: browser_cdp_controller.CdpBrowserClient) -> Any:
            res = client.press_key(str(args.get("key") or ""), target_id=args.get("target_id"))
            return _with_optional_screenshot(client, res, args, ctx)

        return _with_cdp_client(adapter, str(args.get("instance_id") or ""), run)

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_key",
            description="发送单个按键或组合快捷键（例如 Enter、Escape、Tab、Backspace、ArrowDown、Control+a、Meta+c）。",
            input_schema={
                "type": "object",
                "required": ["instance_id", "key"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "key": {"type": "string", "description": "按键名称或组合键（如 Enter、Control+a、Meta+v）"},
                    "include_screenshot": {"type": "boolean"},
                    "settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 300},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_key,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_wait(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        return _with_cdp_client(
            adapter,
            str(args.get("instance_id") or ""),
            lambda client: client.wait(
                target_id=args.get("target_id"),
                ms=args.get("ms"),
                selector=str(args.get("selector") or ""),
                text=str(args.get("text") or ""),
                timeout_ms=int(args.get("timeout_ms") or 10_000),
            ),
        )

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_wait",
            description="等待指定毫秒数（上限 30000ms），或等待页面出现指定 CSS 选择器 / 文本内容。",
            input_schema={
                "type": "object",
                "required": ["instance_id"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "ms": {"type": "integer", "minimum": 0, "maximum": 30000},
                    "selector": {"type": "string"},
                    "text": {"type": "string"},
                    "timeout_ms": {"type": "integer", "minimum": 200, "maximum": 30000, "default": 10000},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_wait,
            annotations={"readOnlyHint": True, "destructiveHint": False},
        )
    )

    def handle_browser_dialog(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        return _with_cdp_client(
            adapter,
            str(args.get("instance_id") or ""),
            lambda client: client.handle_dialog(
                action=str(args.get("action") or "accept"),
                prompt_text=args.get("prompt_text"),
                target_id=args.get("target_id"),
            ),
        )

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_dialog",
            description="处理浏览器原生 alert / confirm / prompt 弹窗，解除页面操作阻塞。",
            input_schema={
                "type": "object",
                "required": ["instance_id", "action"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["accept", "dismiss"]},
                    "prompt_text": {"type": "string", "description": "prompt 弹窗输入内容"},
                },
                "additionalProperties": False,
            },
            permission="browser_interact",
            handler=handle_browser_dialog,
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
    )

    def handle_browser_evaluate(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        return _with_cdp_client(
            adapter,
            str(args.get("instance_id") or ""),
            lambda client: client.evaluate(
                expression=str(args.get("expression") or ""),
                target_id=args.get("target_id"),
                timeout_ms=int(args.get("timeout_ms") or 10_000),
            ),
        )

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_evaluate",
            description="[高危] 在当前页面主上下文中执行 JavaScript 表达式并返回 JSON 可序列化结果。",
            input_schema={
                "type": "object",
                "required": ["instance_id", "expression"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "expression": {"type": "string", "description": "JavaScript 表达式"},
                    "timeout_ms": {"type": "integer", "minimum": 500, "maximum": 30000, "default": 10000},
                },
                "additionalProperties": False,
            },
            permission="browser_eval",
            handler=handle_browser_evaluate,
            annotations={"readOnlyHint": False, "destructiveHint": True},
        )
    )

    def handle_browser_cookies(args: dict[str, Any], _ctx: mcp_protocol.McpCallContext) -> dict[str, Any]:
        instance_id = str(args.get("instance_id") or "").strip()
        action = str(args.get("action") or "").strip().lower()
        if action == "export":
            return adapter.export_cookies({"instance_id": instance_id, "format": str(args.get("format") or "json")})
        if action == "import":
            return adapter.import_cookies(
                {
                    "instance_id": instance_id,
                    "format": str(args.get("format") or "auto"),
                    "content": str(args.get("content") or ""),
                }
            )
        raise ValueError("action 只能是 export 或 import")

    server.register_tool(
        mcp_protocol.McpToolSpec(
            name="browser_cookies",
            description="[高危] 导出或导入运行中本机浏览器的 Cookie（支持 JSON 与 Netscape 格式）。",
            input_schema={
                "type": "object",
                "required": ["instance_id", "action"],
                "properties": {
                    "instance_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["export", "import"]},
                    "format": {"type": "string", "enum": ["auto", "json", "netscape"], "default": "json"},
                    "content": {"type": "string", "description": "action=import 时的 Cookie 文本内容"},
                },
                "additionalProperties": False,
            },
            permission="browser_cookies",
            handler=handle_browser_cookies,
            annotations={"readOnlyHint": False, "destructiveHint": True},
        )
    )

    # -----------------------------------------------------------------------
    # 6. MCP Resources（只读上下文）
    # -----------------------------------------------------------------------

    server.register_resource(
        mcp_protocol.McpResourceSpec(
            uri="proxybridge://status",
            name="ProxyBridge 状态摘要",
            description="ProxyBridge 运行模式、核心状态、代理与浏览器数量概览",
            mime_type="application/json",
            handler=lambda ctx: json.dumps(handle_status({}, ctx), ensure_ascii=False, indent=2),
        )
    )

    server.register_resource(
        mcp_protocol.McpResourceSpec(
            uri="proxybridge://nodes",
            name="可用代理节点列表",
            description="ProxyBridge 当前可用代理节点摘要（不含敏感协议密钥）",
            mime_type="application/json",
            handler=lambda ctx: json.dumps(handle_node_list({"limit": 200}, ctx), ensure_ascii=False, indent=2),
        )
    )

    server.register_resource(
        mcp_protocol.McpResourceSpec(
            uri="proxybridge://browsers",
            name="指纹浏览器列表",
            description="所有指纹浏览器记录、绑定节点、运行状态与 CDP 状态",
            mime_type="application/json",
            handler=lambda ctx: json.dumps(handle_browser_list({}, ctx), ensure_ascii=False, indent=2),
        )
    )

    def read_browser_resource(params: dict[str, str], _ctx: mcp_protocol.McpCallContext) -> str:
        iid = str(params.get("instance_id") or "")
        st = adapter.get_status()
        node_map = {str(n.get("id") or ""): n for n in st.get("nodes") or [] if isinstance(n, dict)}
        inst = next((b for b in st.get("browser_instances") or [] if str(b.get("id") or "") == iid), None)
        if inst is None:
            raise ValueError(f"未找到浏览器实例：{iid}")
        detail = _public_browser_summary(inst, node_map)
        if detail["cdp_ready"]:
            try:
                tabs = _with_cdp_client(adapter, iid, lambda client: client.list_tabs())
                detail["tabs"] = tabs
            except Exception:
                pass
        return json.dumps(detail, ensure_ascii=False, indent=2)

    server.register_resource_template(
        mcp_protocol.McpResourceTemplateSpec(
            uri_template="proxybridge://browsers/{instance_id}",
            name="单个指纹浏览器详情",
            description="读取指定指纹浏览器实例的运行态、代理绑定与当前标签页",
            mime_type="application/json",
            pattern=re.compile(r"^proxybridge://browsers/(?P<instance_id>[A-Za-z0-9._-]{1,64})$"),
            handler=read_browser_resource,
        )
    )
