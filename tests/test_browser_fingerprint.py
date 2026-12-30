from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path

import browser_fingerprint as bf


class FingerprintConfigTests(unittest.TestCase):
    def test_legacy_and_recommended_defaults_differ_only_in_recommended_fields(self) -> None:
        legacy = bf.legacy_fingerprint_config()
        recommended = bf.recommended_fingerprint_config()
        self.assertEqual(legacy["brand"], "")
        self.assertEqual(legacy["timezone_mode"], "region")
        self.assertEqual(legacy["geolocation"], "ask")
        self.assertEqual(recommended["brand"], "Chrome")
        self.assertEqual(recommended["timezone_mode"], "exit_ip")
        self.assertEqual(recommended["language_mode"], "exit_ip")
        self.assertEqual(recommended["geolocation"], "ask")
        self.assertEqual(recommended["webrtc_policy"], "disable_non_proxied_udp")
        changed = {key for key in legacy if legacy[key] != recommended[key]}
        self.assertEqual(changed, {"brand", "timezone_mode", "language_mode"})
        # macOS：语言默认跟随系统避免 ICU/Intl 撕裂，同时默认关闭全部 5 项会引入可检测破绽的伪装。
        mac = bf.recommended_fingerprint_config("macos")
        self.assertEqual(mac["language_mode"], "system")
        self.assertEqual(mac["geolocation"], "ask")
        self.assertEqual(mac["disable_spoofing"], ["font", "audio", "canvas", "clientrects", "gpu"])
        self.assertEqual(bf.recommended_fingerprint_config("linux")["language_mode"], "exit_ip")

    def test_strict_patch_validation_merges_and_rejects_invalid_values(self) -> None:
        merged = bf.validate_fingerprint_patch(
            {
                "platform": "Windows",
                "brand": "edge",
                "hardware_concurrency": 14,
                "disable_spoofing": ["gpu", "canvas", "gpu"],
                "webrtc_policy": "default_public_interface_only",
                "window_size": "1920×1080",
            },
            base=bf.recommended_fingerprint_config(),
        )
        self.assertEqual(merged["platform"], "windows")
        self.assertEqual(merged["brand"], "Edge")
        self.assertEqual(merged["hardware_concurrency"], 14)
        self.assertEqual(merged["disable_spoofing"], ["canvas", "gpu"])
        self.assertEqual(merged["webrtc_policy"], "default_public_interface_only")
        self.assertEqual(merged["window_size"], "1920x1080")
        self.assertEqual(merged["timezone_mode"], "exit_ip")

        invalid = (
            {"platform": "android"},
            {"brand": "Firefox"},
            {"hardware_concurrency": 3},
            {"hardware_concurrency": True},
            {"disable_spoofing": ["webgl"]},
            {"webrtc_policy": "allow_all"},
            {"timezone": "Not A Zone"},
            {"language": "english"},
            {"accept_language": "en-US;q=\"0.9\""},
            {"window_size": "100x100"},
            {"timezone_mode": "custom"},
            {"timezone_mode": "system"},
            {"unknown": 1},
        )
        for patch in invalid:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                bf.validate_fingerprint_patch(patch)

    def test_brand_version_is_cleared_without_brand(self) -> None:
        merged = bf.validate_fingerprint_patch({"brand": "", "brand_version": "150.0.1.2"})
        self.assertEqual(merged["brand_version"], "")

    def test_device_memory_seed_alignment_and_brand_version_auto_fill(self) -> None:
        for raw in (1, 2, 3, 4, 389916827, 0x7FFFFFFF):
            aligned = bf.seed_aligned_for_device_memory(raw)
            self.assertTrue(bf.is_device_memory_compliant_seed(aligned))
            self.assertGreaterEqual(aligned, 3)
            self.assertLessEqual(aligned, 0x7FFFFFFF)
        self.assertFalse(bf.is_device_memory_compliant_seed(389916827))
        for _ in range(20):
            generated = bf.random_fingerprint_seed(exclude=3)
            self.assertNotEqual(generated, 3)
            self.assertTrue(bf.is_device_memory_compliant_seed(generated))

        chrome_cfg = bf.recommended_fingerprint_config("linux")
        self.assertEqual(bf.effective_brand_version(chrome_cfg, "148.0.7778.215"), "148.0.7778.215")
        self.assertEqual(bf.effective_brand_version({**chrome_cfg, "brand_version": "148.0.7778.99"}, "148.0.7778.215"), "148.0.7778.99")
        self.assertEqual(bf.effective_brand_version({**chrome_cfg, "brand": "Edge"}, "148.0.7778.215"), "")
        self.assertEqual(bf.effective_brand_version({**chrome_cfg, "brand": ""}, "148.0.7778.215"), "")
        self.assertEqual(bf.effective_brand_version(chrome_cfg, "legacy"), "")

        self.assertEqual(
            bf.webrtc_policy_switch({"webrtc_policy": "disable_non_proxied_udp"}),
            "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        )
        self.assertEqual(
            bf.webrtc_policy_switch({"webrtc_policy": "default_public_interface_only"}),
            "--webrtc-ip-handling-policy=default_public_interface_only",
        )
        self.assertEqual(bf.webrtc_policy_switch({"webrtc_policy": "default"}), "")

    def test_lenient_normalization_falls_back_per_field(self) -> None:
        normalized = bf.normalize_fingerprint_config(
            {"platform": "beos", "brand": "Chrome", "timezone_mode": "custom", "timezone": ""},
            bf.legacy_fingerprint_config(),
        )
        self.assertEqual(normalized["platform"], "auto")
        self.assertEqual(normalized["brand"], "Chrome")
        self.assertEqual(normalized["timezone_mode"], "region")

    def test_instance_option_normalizers(self) -> None:
        self.assertEqual(bf.normalize_group("  电商   店铺 "), "电商 店铺")
        self.assertEqual(
            bf.normalize_start_urls("https://a.test/\n\nhttps://a.test/\nhttp://b.test/x?y=1", strict=True),
            ["https://a.test/", "http://b.test/x?y=1"],
        )
        with self.assertRaises(ValueError):
            bf.normalize_start_urls(["javascript:alert(1)"], strict=True)
        with self.assertRaises(ValueError):
            bf.normalize_start_urls(["https://a.test/ x"], strict=True)
        self.assertEqual(bf.normalize_start_urls(["file:///etc/passwd", "https://ok.test/"], strict=False), ["https://ok.test/"])
        self.assertEqual(bf.normalize_extension_ids(["ABCDEF0123456789", "bad"], strict=False), ["abcdef0123456789"])
        with self.assertRaises(ValueError):
            bf.normalize_extension_ids(["bad"], strict=True)
        self.assertEqual(bf.normalize_kernel_id("150.0.7871.186", strict=True), "150.0.7871.186")
        with self.assertRaises(ValueError):
            bf.normalize_kernel_id("../escape", strict=True)


class LaunchSwitchTests(unittest.TestCase):
    def test_legacy_config_keeps_previous_switches(self) -> None:
        locale = {"timezone": "Asia/Tokyo", "language": "ja-JP", "accept_language": "ja-JP,ja;q=0.9"}
        switches = bf.fingerprint_switches(bf.legacy_fingerprint_config(), seed=42, host_platform="macos", locale=locale)
        self.assertEqual(
            switches,
            [
                "--fingerprint=42",
                "--fingerprint-platform=macos",
                "--timezone=Asia/Tokyo",
                "--lang=ja-JP",
                # --accept-lang 只接受纯语言列表，权重由 Chromium 生成请求头时添加。
                "--accept-lang=ja-JP,ja",
            ],
        )

    def test_system_language_omits_language_switches(self) -> None:
        config = bf.validate_fingerprint_patch({"language_mode": "system"}, base=bf.recommended_fingerprint_config())
        locale = bf.resolve_locale(config, ("Asia/Tokyo", "ja-JP", "ja-JP,ja;q=0.9"), ("America/Chicago", "en-US", "en-US,en"))
        self.assertEqual(locale["language_source"], "system")
        self.assertEqual(locale["timezone"], "America/Chicago")
        switches = bf.fingerprint_switches(config, seed=1, host_platform="macos", locale=locale)
        self.assertIn("--timezone=America/Chicago", switches)
        self.assertFalse(any(arg.startswith(("--lang=", "--accept-lang=")) for arg in switches))

    def test_accept_language_list_strips_weights_and_puts_language_first(self) -> None:
        self.assertEqual(bf.chromium_accept_languages("en-US,en;q=0.9"), "en-US,en")
        self.assertEqual(bf.chromium_accept_languages("zh-CN,zh;q=0.9,en;q=0.8,zh;q=0.1"), "zh-CN,zh,en")
        self.assertEqual(bf.chromium_accept_languages("en;q=0.9", "fr-FR"), "fr-FR,en")

    def test_full_config_emits_every_supported_switch(self) -> None:
        config = bf.validate_fingerprint_patch(
            {
                "platform": "windows",
                "platform_version": "10.0.0",
                "brand": "Chrome",
                "brand_version": "150.0.7871.186",
                "hardware_concurrency": 8,
                "disable_spoofing": ["audio", "font"],
                "window_size": "1600x900",
            }
        )
        locale = {"timezone": "UTC", "language": "en-US", "accept_language": "en-US,en;q=0.9"}
        switches = bf.fingerprint_switches(config, seed=7, host_platform="linux", locale=locale)
        for expected in (
            "--fingerprint-platform=windows",
            "--fingerprint-platform-version=10.0.0",
            "--fingerprint-brand=Chrome",
            "--fingerprint-brand-version=150.0.7871.186",
            "--fingerprint-hardware-concurrency=8",
            "--disable-spoofing=font,audio",
            "--window-size=1600,900",
        ):
            self.assertIn(expected, switches)

        # Chrome 品牌留空 brand_version 时自动跟随内核完整版本号。
        auto_switches = bf.fingerprint_switches(
            bf.recommended_fingerprint_config("linux"),
            seed=9,
            host_platform="linux",
            locale=locale,
            kernel_version="148.0.7778.215",
        )
        self.assertIn("--fingerprint-brand=Chrome", auto_switches)
        self.assertIn("--fingerprint-brand-version=148.0.7778.215", auto_switches)

    def test_locale_resolution_sources(self) -> None:
        region = ("America/Los_Angeles", "en-US", "en-US,en;q=0.9")
        exit_locale = ("America/New_York", "en-US", "en-US,en;q=0.9")
        recommended = bf.recommended_fingerprint_config()
        resolved = bf.resolve_locale(recommended, region, exit_locale)
        self.assertEqual(resolved["timezone"], "America/New_York")
        self.assertEqual(resolved["timezone_source"], "exit_ip")
        fallback = bf.resolve_locale(recommended, region, None)
        self.assertEqual(fallback["timezone"], "America/Los_Angeles")
        self.assertEqual(fallback["timezone_source"], "region_fallback")
        custom = bf.validate_fingerprint_patch(
            {"timezone_mode": "custom", "timezone": "Europe/Paris", "language_mode": "custom", "language": "fr-FR"}
        )
        resolved_custom = bf.resolve_locale(custom, region, exit_locale)
        self.assertEqual(resolved_custom["timezone"], "Europe/Paris")
        self.assertEqual(resolved_custom["accept_language"], "fr-FR,fr,en")
        self.assertEqual(bf.default_accept_language("en-GB"), "en-GB,en")

    def test_geolocation_preference_block_and_ask(self) -> None:
        prefs: dict[str, object] = {"profile": {"default_content_setting_values": {"notifications": 2}}}
        bf.apply_geolocation_preference(prefs, "block")
        self.assertEqual(prefs["profile"]["default_content_setting_values"], {"notifications": 2, "geolocation": 2})
        bf.apply_geolocation_preference(prefs, "ask")
        self.assertEqual(prefs["profile"]["default_content_setting_values"], {"notifications": 2})

    def test_browser_identity_display_name_prefs_and_bookmark_badge(self) -> None:
        self.assertEqual(bf.browser_display_name({"label": "  TW-ChatGPT \n", "name": "浏览器 1"}), "TW-ChatGPT")
        self.assertEqual(bf.browser_display_name({"label": "", "name": "浏览器 2"}), "浏览器 2")
        self.assertEqual(bf.browser_display_name({}), "浏览器")
        self.assertEqual(bf.bookmark_identity_label("TW-ChatGPT"), "【TW-ChatGPT】")
        self.assertEqual(bf.bookmark_identity_label("【已有括号】"), "【已有括号】")

        # 首次写入会默认开启书签栏，但用户手动隐藏（False）后不再覆盖。
        prefs: dict[str, object] = {}
        bf.apply_profile_identity_preferences(prefs, "TW-ChatGPT", show_bookmark_bar=True)
        self.assertEqual(prefs["profile"]["name"], "TW-ChatGPT")
        self.assertFalse(prefs["profile"]["using_default_name"])
        self.assertTrue(prefs["bookmark_bar"]["show_on_all_tabs"])

        prefs["bookmark_bar"]["show_on_all_tabs"] = False
        bf.apply_profile_identity_preferences(prefs, "改名后", show_bookmark_bar=True)
        self.assertEqual(prefs["profile"]["name"], "改名后")
        self.assertFalse(prefs["bookmark_bar"]["show_on_all_tabs"])

        local_state: dict[str, object] = {}
        bf.apply_local_state_profile_name(local_state, "改名后")
        self.assertEqual(local_state["profile"]["info_cache"]["Default"]["name"], "改名后")
        self.assertFalse(local_state["profile"]["info_cache"]["Default"]["is_using_default_name"])

        # 书签栏名牌：新建 -> 无变化不写 -> 保留用户书签并支持改名 -> 关闭时仅移除空名牌。
        created, changed = bf.apply_identity_bookmark(None, "TW-ChatGPT", enabled=True, now_us=100)
        self.assertTrue(changed)
        self.assertNotIn("checksum", created)
        bar_children = created["roots"]["bookmark_bar"]["children"]
        self.assertEqual(len(bar_children), 1)
        self.assertEqual(bar_children[0]["name"], "【TW-ChatGPT】")
        self.assertEqual(bar_children[0]["guid"], bf.BROWSER_IDENTITY_BOOKMARK_GUID)

        same, changed_again = bf.apply_identity_bookmark(created, "TW-ChatGPT", enabled=True, now_us=200)
        self.assertFalse(changed_again)
        self.assertEqual(same["roots"]["bookmark_bar"]["children"][0]["name"], "【TW-ChatGPT】")

        # 用户自行添加一个书签并放到首位后，改名会把名牌重新置顶且完整保留用户书签。
        with_user = json.loads(json.dumps(created))
        with_user["checksum"] = "stale-md5"
        with_user["roots"]["bookmark_bar"]["children"].insert(
            0, {"id": "10", "name": "我的收藏", "type": "url", "url": "https://example.com/"}
        )
        renamed, renamed_changed = bf.apply_identity_bookmark(with_user, "JP-工作", enabled=True, now_us=300)
        self.assertTrue(renamed_changed)
        self.assertNotIn("checksum", renamed)
        names = [item["name"] for item in renamed["roots"]["bookmark_bar"]["children"]]
        self.assertEqual(names, ["【JP-工作】", "我的收藏"])

        removed, removed_changed = bf.apply_identity_bookmark(renamed, "JP-工作", enabled=False, now_us=400)
        self.assertTrue(removed_changed)
        self.assertEqual([item["name"] for item in removed["roots"]["bookmark_bar"]["children"]], ["我的收藏"])

    def test_version_extraction_from_package_names(self) -> None:
        self.assertEqual(bf.fingerprint_version_from_name("ungoogled-chromium_150.0.7871.186-1_linux.tar.xz"), "150.0.7871.186")
        self.assertEqual(bf.fingerprint_version_from_name("v148.0.7778.215"), "148.0.7778.215")
        self.assertEqual(bf.fingerprint_version_from_name("fingerprint-chromium_macos.dmg"), "")
        self.assertGreater(bf.version_sort_key("150.0.1.2"), bf.version_sort_key("148.9.9.9"))


class CookieFormatTests(unittest.TestCase):
    def test_json_import_handles_host_only_domain_and_same_site(self) -> None:
        cookies = bf.parse_cookie_text(
            json.dumps(
                [
                    {"domain": "example.com", "hostOnly": True, "name": "sid", "value": "1", "path": "/", "secure": True, "httpOnly": True, "sameSite": "lax", "expirationDate": 1999999999},
                    {"domain": ".example.com", "name": "pref", "value": "x", "sameSite": "no_restriction", "secure": False, "session": True},
                ]
            )
        )
        self.assertEqual(cookies[0]["url"], "https://example.com/")
        self.assertNotIn("domain", cookies[0])
        self.assertEqual(cookies[0]["sameSite"], "Lax")
        self.assertEqual(cookies[0]["expires"], 1999999999)
        self.assertEqual(cookies[1]["domain"], ".example.com")
        # 非 secure 的 SameSite=None 会被 Chromium 拒绝，因此降级为默认策略。
        self.assertNotIn("sameSite", cookies[1])
        self.assertNotIn("expires", cookies[1])

    def test_netscape_import_and_round_trip(self) -> None:
        text = "# Netscape HTTP Cookie File\n#HttpOnly_.example.com\tTRUE\t/\tTRUE\t1999999999\tsid\tabc\nexample.org\tFALSE\t/app\tFALSE\t0\tk\tv\tw\n"
        cookies = bf.parse_cookie_text(text)
        self.assertEqual(cookies[0]["domain"], ".example.com")
        self.assertTrue(cookies[0]["httpOnly"])
        self.assertEqual(cookies[1]["url"], "http://example.org/app")
        self.assertEqual(cookies[1]["value"], "v\tw")
        exported = [
            {"name": "sid", "value": "abc", "domain": ".example.com", "path": "/", "expires": 1999999999, "httpOnly": True, "secure": True, "session": False, "sameSite": "Lax"},
            {"name": "k", "value": "v", "domain": "example.org", "path": "/", "expires": -1, "httpOnly": False, "secure": False, "session": True},
        ]
        as_json = json.loads(bf.format_cookies_json(exported))
        self.assertEqual(as_json[0]["sameSite"], "lax")
        self.assertFalse(as_json[0]["hostOnly"])
        self.assertTrue(as_json[1]["hostOnly"])
        self.assertNotIn("expirationDate", as_json[1])
        self.assertEqual(len(bf.parse_cookie_text(json.dumps(as_json))), 2)
        netscape = bf.format_cookies_netscape(exported)
        self.assertIn("#HttpOnly_.example.com\tTRUE\t/\tTRUE\t1999999999\tsid\tabc", netscape)
        self.assertEqual(len(bf.parse_cookie_text(netscape)), 2)

    def test_invalid_cookie_payloads_raise(self) -> None:
        for content in ("", "{}", "[1]", '[{"name": "", "domain": "a"}]', "a\tb\n"):
            with self.subTest(content=content), self.assertRaises(ValueError):
                bf.parse_cookie_text(content)


class ExtensionPackageTests(unittest.TestCase):
    def test_crx_offsets(self) -> None:
        self.assertEqual(bf.crx_zip_offset(b"PK\x03\x04" + b"\x00" * 12), 0)
        self.assertEqual(bf.crx_zip_offset(b"Cr24" + struct.pack("<II", 3, 100) + b"\x00" * 4), 112)
        self.assertEqual(bf.crx_zip_offset(b"Cr24" + struct.pack("<III", 2, 10, 20) + b"\x00" * 4), 46)
        with self.assertRaises(ValueError):
            bf.crx_zip_offset(b"Cr24" + struct.pack("<II", 9, 0) + b"\x00" * 4)

    def test_manifest_resolves_localized_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "manifest.json").write_text(json.dumps({"manifest_version": 3, "name": "__MSG_appName__", "version": "1.2", "default_locale": "en"}), encoding="utf-8")
            (root / "_locales" / "en").mkdir(parents=True)
            (root / "_locales" / "en" / "messages.json").write_text(json.dumps({"appName": {"message": "Demo"}}), encoding="utf-8")
            self.assertEqual(bf.read_extension_manifest(root)["name"], "Demo")
            (root / "manifest.json").write_text(json.dumps({"manifest_version": 1, "name": "x", "version": "1"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                bf.read_extension_manifest(root)


class FakeDevToolsServer:
    """最小 WebSocket 服务端：校验握手，按方法名返回预设结果并先推送一条事件。"""

    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[dict[str, object]] = []
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(4)
        self.port = self.server.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                request = b""
                while b"\r\n\r\n" not in request:
                    request += conn.recv(4096)
                key = next(
                    line.split(":", 1)[1].strip()
                    for line in request.decode().split("\r\n")
                    if line.lower().startswith("sec-websocket-key")
                )
                accept = base64.b64encode(hashlib.sha1((key + bf._WEBSOCKET_GUID).encode()).digest()).decode()
                conn.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode())
                while True:
                    try:
                        _fin, opcode, payload = bf._read_frame(conn)
                    except bf.CdpError:
                        break
                    if opcode == 0x8:
                        break
                    message = json.loads(payload)
                    self.calls.append(message)
                    response = self.responses.get(message["method"], {})
                    conn.sendall(self.frame({"method": "Target.targetCreated", "params": {}}))
                    if isinstance(response, Exception):
                        body = {"id": message["id"], "error": {"message": str(response)}}
                    elif callable(response):
                        body = response(message)
                    else:
                        body = {"id": message["id"], "result": response}
                    conn.sendall(self.frame(body))

    @staticmethod
    def frame(body: dict[str, object]) -> bytes:
        payload = json.dumps(body).encode()
        header = bytearray([0x81])
        if len(payload) < 126:
            header.append(len(payload))
        else:
            header.append(126)
            header.extend(struct.pack(">H", len(payload)))
        return bytes(header) + payload

    def close(self) -> None:
        self.server.close()


class CdpClientTests(unittest.TestCase):
    def test_session_ignores_events_and_returns_matching_result(self) -> None:
        server = FakeDevToolsServer({"Storage.getCookies": {"cookies": [{"name": "a"}]}})
        try:
            result = bf.cdp_call(server.port, "/devtools/browser/abcdef12-3456", "Storage.getCookies", timeout=5)
        finally:
            server.close()
        self.assertEqual(result, {"cookies": [{"name": "a"}]})
        self.assertEqual(server.calls[0]["method"], "Storage.getCookies")

    def test_set_cookies_retries_individually_after_batch_rejection(self) -> None:
        def handler(message: dict[str, object]) -> dict[str, object]:
            cookies = message["params"]["cookies"]
            if len(cookies) > 1 or cookies[0]["name"] == "bad":
                return {"id": message["id"], "error": {"message": "Invalid cookie fields"}}
            return {"id": message["id"], "result": {}}

        server = FakeDevToolsServer({"Storage.setCookies": handler})
        try:
            with bf.CdpSession(server.port, "/devtools/browser/abcdef12-3456", timeout=5) as session:
                imported, failures = bf.set_cookies(
                    session,
                    [{"name": "good", "domain": ".a.test"}, {"name": "bad", "domain": ".a.test"}],
                )
        finally:
            server.close()
        self.assertEqual(imported, 1)
        self.assertEqual(len(failures), 1)
        self.assertIn("bad", failures[0])

    def test_rejects_non_devtools_paths_and_reads_active_port_file(self) -> None:
        with self.assertRaises(bf.CdpError):
            bf.CdpSession(9222, "/json/version")
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            self.assertIsNone(bf.read_devtools_active_port(profile))
            (profile / bf.DEVTOOLS_ACTIVE_PORT_FILE).write_text("45678\n/devtools/browser/abcdef12-3456\n", encoding="utf-8")
            self.assertEqual(bf.read_devtools_active_port(profile), (45678, "/devtools/browser/abcdef12-3456"))
            (profile / bf.DEVTOOLS_ACTIVE_PORT_FILE).write_text("80\n/devtools/browser/abcdef12-3456\n", encoding="utf-8")
            self.assertIsNone(bf.read_devtools_active_port(profile))


if __name__ == "__main__":
    unittest.main()
