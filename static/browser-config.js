(function (root, factory) {
  const browserConfig = factory();
  if (typeof module === "object" && module.exports) module.exports = browserConfig;
  root.ProxyBridgeBrowserConfig = browserConfig;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  // 选项取值必须与后端 browser_fingerprint.py 保持一致；标签只用于界面显示。
  const KEEP = "__keep__";
  const PLATFORM_OPTIONS = [
    ["auto", "跟随系统"],
    ["windows", "Windows"],
    ["macos", "macOS"],
    ["linux", "Linux"],
  ];
  const BRAND_OPTIONS = [
    ["Chrome", "Chrome"],
    ["Edge", "Edge"],
    ["Opera", "Opera"],
    ["Vivaldi", "Vivaldi"],
    ["", "Chromium（内核默认）"],
  ];
  const LOCALE_MODE_OPTIONS = [
    ["exit_ip", "按出口 IP"],
    ["region", "按节点地区"],
    ["custom", "自定义"],
  ];
  // 语言另有「跟随系统」：macOS 版 Chromium 的 Intl 区域只认系统语言，改成其他语言会被检测站识破。
  const LANGUAGE_MODE_OPTIONS = [["system", "跟随系统"], ...LOCALE_MODE_OPTIONS];
  // 批量修改「关闭伪装项」的预设；
  // macOS 上除 font/canvas/gpu 外，audio 会导致非整数采样率（如 44099.996 Hz），
  // clientrects 会注入约 0.0009px 的固定亚像素偏移，单号/少号推荐 5 项全关以消除篡改痕迹。
  const SPOOFING_PRESET_OPTIONS = [
    ["font,audio,canvas,clientrects,gpu", "全部关闭（macOS 零噪点检测友好，推荐）"],
    ["font,canvas,gpu", "仅关闭字体、Canvas 与 GPU（保留音频与 ClientRects 种子差异）"],
    ["canvas,font", "关闭 Canvas 与字体伪装（通用检测友好）"],
    ["none", "全部伪装开启"],
  ];
  const DETECTION_FRIENDLY_DISABLED = ["canvas", "font"];
  const MACOS_DETECTION_FRIENDLY_DISABLED = ["font", "audio", "canvas", "clientrects", "gpu"];
  // 地理位置权限默认使用「询问」，避免向所有网站提前暴露 geolocation=denied。
  const GEOLOCATION_OPTIONS = [
    ["ask", "询问（推荐，避免暴露全局禁用）"],
    ["block", "全局禁止（可能被检测站提示定位被拦截）"],
  ];
  // WebRTC IP 处理策略（对应 --webrtc-ip-handling-policy）：默认禁用非代理 UDP 以防 STUN 泄漏真实 IP。
  const WEBRTC_POLICY_OPTIONS = [
    ["disable_non_proxied_udp", "禁止非代理 UDP（推荐，防真实 IP 泄漏）"],
    ["default_public_interface_only", "仅默认公网接口 / 允许 mDNS（仅全局 VPN 可用）"],
    ["default", "浏览器默认（可能泄漏真实 IP）"],
  ];
  // CPU 核心数可选值，含 Apple Silicon 常见 11/14/18 核（M3/M4 Pro/Max）。
  const HARDWARE_OPTIONS = [0, 2, 4, 6, 8, 10, 11, 12, 14, 16, 18, 20, 24, 32].map((value) => [String(value), value ? `${value} 核` : "随种子"]);
  const SPOOFING_OPTIONS = [
    ["canvas", "Canvas"],
    ["audio", "Audio"],
    ["font", "字体"],
    ["clientrects", "ClientRects"],
    ["gpu", "WebGL / GPU"],
  ];
  const LOCALE_SOURCE_LABELS = {
    exit_ip: "出口 IP",
    region: "节点地区",
    region_fallback: "节点地区（出口查询失败）",
    system: "系统语言",
    custom: "自定义",
  };
  const ACTIVE_STATUSES = new Set(["running", "starting", "stopping"]);

  function optionLabel(options, value) {
    const match = options.find(([key]) => String(key) === String(value));
    return match ? match[1] : String(value || "");
  }

  function isActive(instance) {
    return ACTIVE_STATUSES.has(String(instance?.status || ""));
  }

  function fingerprintOf(instance) {
    return instance && typeof instance.fingerprint === "object" && instance.fingerprint ? instance.fingerprint : {};
  }

  // 列表中显示的指纹摘要：品牌 · 平台 · 时区来源。
  function fingerprintSummary(instance) {
    const fp = fingerprintOf(instance);
    const parts = [
      optionLabel(BRAND_OPTIONS, fp.brand || ""),
      fp.platform && fp.platform !== "auto" ? optionLabel(PLATFORM_OPTIONS, fp.platform) : "",
      `时区${optionLabel(LOCALE_MODE_OPTIONS, fp.timezone_mode || "region")}`,
    ].filter(Boolean);
    if (fp.language_mode === "system") parts.push("语言跟随系统");
    if (fp.geolocation === "block") parts.push("禁止定位");
    if (fp.webrtc_policy && fp.webrtc_policy !== "disable_non_proxied_udp") parts.push("WebRTC 放宽");
    return parts.join(" · ");
  }

  function parseMajorVersion(value) {
    const match = String(value || "").match(/(?:^|[^\d.])(\d{2,4})\.\d+/);
    return match ? Number(match[1]) : 0;
  }

  // fingerprint-chromium 148+ 按 seed % 3 选取 deviceMemory = 8 / 16 / 32；3 的倍数可保证上报符合 Chrome 上限的 8。
  function isDeviceMemoryCompliantSeed(seed) {
    const num = Number(seed);
    return Number.isInteger(num) && num > 0 && num % 3 === 0;
  }

  // 对当前表单或已有记录做指纹一致性冲突体检，提前暴露常见检测破绽。
  function analyzeFingerprintWarnings({
    fingerprint = {},
    seed = 0,
    kernelVersion = "",
    hostPlatform = "",
    remoteBrowser = false,
  } = {}) {
    const warnings = [];
    const fp = fingerprint && typeof fingerprint === "object" ? fingerprint : {};
    const runtimePlatform = remoteBrowser ? "linux" : String(hostPlatform || "").toLowerCase();
    const platform = String(fp.platform || "auto").toLowerCase();
    const effectivePlatform = platform === "auto" || platform === KEEP ? runtimePlatform : platform;
    const languageMode = String(fp.language_mode || "").toLowerCase();
    const geolocation = String(fp.geolocation || "").toLowerCase();
    const webrtcPolicy = String(fp.webrtc_policy || "disable_non_proxied_udp").toLowerCase();
    const disabled = new Set(Array.isArray(fp.disable_spoofing) ? fp.disable_spoofing.map((item) => String(item).toLowerCase()) : []);
    const kernelMajor = parseMajorVersion(kernelVersion);

    if (!remoteBrowser && runtimePlatform === "macos" && languageMode && languageMode !== "system" && languageMode !== KEEP) {
      warnings.push({
        level: "high",
        code: "macos_intl_mismatch",
        message: "macOS 版 Chromium 的 Intl 区域只跟随系统语言，当前语言设置易造成 navigator.language 与 Intl 不一致，建议改为「跟随系统」。",
      });
    }
    const seedNum = Number(seed);
    if (Number.isInteger(seedNum) && seedNum > 0 && kernelMajor >= 148 && !isDeviceMemoryCompliantSeed(seedNum)) {
      warnings.push({
        level: "high",
        code: "device_memory_seed",
        message: "当前指纹种子在 148+ 内核上会使 navigator.deviceMemory 上报 16 或 32（超出真实 Chrome 上限 8），建议停止后点击「重新生成指纹」修复。",
      });
    }
    if (
      !remoteBrowser
      && runtimePlatform === "macos"
      && effectivePlatform === "macos"
      && Array.isArray(fp.disable_spoofing)
      && !disabled.has("gpu")
    ) {
      warnings.push({
        level: "medium",
        code: "macos_gpu_mismatch",
        message: "148+ 内核在 macOS 上默认按种子伪造 GPU（如 Apple M2/M4），易与真实 Mac 屏幕分辨率及 CPU 核心数矛盾，建议关闭「WebGL / GPU」伪装。",
      });
    }
    if (
      !remoteBrowser
      && runtimePlatform === "macos"
      && effectivePlatform === "macos"
      && Array.isArray(fp.disable_spoofing)
      && !disabled.has("audio")
    ) {
      warnings.push({
        level: "medium",
        code: "audio_spoofing_artifact",
        message: "开启 Audio 伪装会使 OfflineAudioContext 出现非整数采样率（如 44099.996 Hz）等异常，若追求零篡改痕迹建议关闭「Audio」伪装（多号防关联可按需保留）。",
      });
    }
    if (
      !remoteBrowser
      && runtimePlatform === "macos"
      && effectivePlatform === "macos"
      && Array.isArray(fp.disable_spoofing)
      && !disabled.has("clientrects")
    ) {
      warnings.push({
        level: "medium",
        code: "clientrects_spoofing_artifact",
        message: "开启 ClientRects 伪装会给固定整数布局注入约 0.0009px 的亚像素偏移，易被 DOMRect 脚本识别，若追求零篡改痕迹建议关闭「ClientRects」伪装。",
      });
    }
    if (runtimePlatform && platform && platform !== "auto" && platform !== KEEP && platform !== runtimePlatform) {
      warnings.push({
        level: "medium",
        code: "cross_platform_spoof",
        message: "操作系统伪装与当前运行环境不同，系统字体与图形特征仍来自宿主系统，可能被深度检测站识别。",
      });
    }
    if (webrtcPolicy && webrtcPolicy !== "disable_non_proxied_udp" && webrtcPolicy !== KEEP) {
      warnings.push({
        level: "medium",
        code: "webrtc_leak_risk",
        message: "放宽 WebRTC 策略后，普通 SOCKS5 代理下的 STUN 请求可能绕过代理泄漏真实公网 IP，仅建议在全局 TUN/VPN 下使用。",
      });
    }
    if (geolocation === "block") {
      warnings.push({
        level: "low",
        code: "geolocation_blocked",
        message: "全局禁止地理定位会让所有网站直接读到 geolocation=denied（Pixelscan 会提示 Geo API check was blocked）；改为「询问」既符合真实 Chrome 默认行为，不点击允许也不会暴露位置。",
      });
    }
    const brand = String(fp.brand || "");
    const brandVersion = String(fp.brand_version || "").trim();
    const brandMajor = parseMajorVersion(brandVersion);
    if (brand === "Chrome" && brandVersion && kernelMajor > 0 && brandMajor > 0 && brandMajor !== kernelMajor) {
      warnings.push({
        level: "low",
        code: "chrome_brand_version_mismatch",
        message: `手动填写的 Chrome 品牌主版本（${brandMajor}）与当前内核主版本（${kernelMajor}）不一致；留空将自动跟随内核完整版本号。`,
      });
    }
    return warnings;
  }

  function localeSourceLabel(source) {
    return LOCALE_SOURCE_LABELS[source] || String(source || "");
  }

  function cdpEndpoint(instance) {
    const port = Number(instance?.cdp_port || 0);
    const path = String(instance?.cdp_ws_path || "");
    if (!isActive(instance) || !Number.isInteger(port) || port < 1024 || port > 65535) return "";
    if (!/^\/devtools\/browser\/[A-Za-z0-9-]{8,64}$/.test(path)) return "";
    return `ws://127.0.0.1:${port}${path}`;
  }

  function parseLines(text) {
    return String(text || "")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
  }

  function browserGroups(records) {
    const groups = new Set();
    for (const record of Array.isArray(records) ? records : []) {
      const group = String(record?.group || "").trim();
      if (group) groups.add(group);
    }
    return [...groups].sort((a, b) => a.localeCompare(b, "zh-Hans-CN"));
  }

  // 浏览器页、批量操作与「停止全部」共用的筛选逻辑，保证作用范围一致。
  function filterBrowserRecords(records, filter, nodeById) {
    const query = String(filter?.search || "").trim().toLowerCase();
    return (Array.isArray(records) ? records : []).filter((instance) => {
      if (filter?.node && filter.node !== "all" && instance.node_id !== filter.node) return false;
      if (filter?.group && filter.group !== "all") {
        const group = String(instance.group || "");
        if (filter.group === "__none__" ? group : group !== filter.group) return false;
      }
      const running = isActive(instance);
      if (filter?.status === "running" && !running) return false;
      if (filter?.status === "stopped" && running) return false;
      if (query) {
        const node = typeof nodeById === "function" ? nodeById(instance.node_id) : null;
        const haystack = [instance.label, instance.name, instance.group, instance.node_name, node?.name];
        if (!haystack.some((value) => String(value || "").toLowerCase().includes(query))) return false;
      }
      return true;
    });
  }

  // 把表单值转换为 /api/browser/update 或 /api/browser/create 的请求体。
  // batch 模式下值为 KEEP 的字段不提交，保持各记录原值。
  function buildConfigPayload(values, { batch = false } = {}) {
    const payload = {};
    const fingerprint = {};
    const keep = (value) => batch && value === KEEP;
    const text = (value) => String(value ?? "").trim();
    if (!batch && values.name !== undefined) payload.name = text(values.name);
    if (values.label !== undefined && !keep(values.label) && (!batch || values.labelEnabled)) payload.label = text(values.label);
    if (values.group !== undefined && !keep(values.group) && (!batch || values.groupEnabled)) payload.group = text(values.group);
    for (const key of ["platform", "brand", "timezone_mode", "language_mode", "geolocation", "webrtc_policy"]) {
      if (values[key] !== undefined && !keep(values[key])) fingerprint[key] = text(values[key]);
    }
    if (values.hardware_concurrency !== undefined && !keep(values.hardware_concurrency)) {
      fingerprint.hardware_concurrency = Number(values.hardware_concurrency || 0);
    }
    if (batch && values.spoofing_preset !== undefined && !keep(values.spoofing_preset)) {
      fingerprint.disable_spoofing = values.spoofing_preset === "none" ? [] : String(values.spoofing_preset).split(",");
    }
    if (!batch) {
      for (const key of ["platform_version", "brand_version", "timezone", "language", "accept_language", "window_size"]) {
        if (values[key] !== undefined) fingerprint[key] = text(values[key]);
      }
      if (Array.isArray(values.disable_spoofing)) fingerprint.disable_spoofing = values.disable_spoofing.slice();
      if (values.start_urls !== undefined) payload.start_urls = parseLines(values.start_urls);
      if (Array.isArray(values.extensions)) payload.extensions = values.extensions.slice();
    }
    if (Object.keys(fingerprint).length) payload.fingerprint = fingerprint;
    if (values.kernel_version !== undefined && !keep(values.kernel_version)) payload.kernel_version = text(values.kernel_version);
    if (values.cdp_enabled !== undefined && !keep(values.cdp_enabled)) {
      payload.cdp_enabled = values.cdp_enabled === true || values.cdp_enabled === "true";
    }
    return payload;
  }

  function cookieFileName(instance, format) {
    const base = String(instance?.label || instance?.name || "browser").replace(/[^\w.一-龥-]+/g, "-").replace(/^-+|-+$/g, "") || "browser";
    return `${base.slice(0, 60)}-cookies.${format === "netscape" ? "txt" : "json"}`;
  }

  return Object.freeze({
    KEEP,
    PLATFORM_OPTIONS,
    BRAND_OPTIONS,
    LOCALE_MODE_OPTIONS,
    LANGUAGE_MODE_OPTIONS,
    SPOOFING_PRESET_OPTIONS,
    DETECTION_FRIENDLY_DISABLED,
    MACOS_DETECTION_FRIENDLY_DISABLED,
    GEOLOCATION_OPTIONS,
    WEBRTC_POLICY_OPTIONS,
    HARDWARE_OPTIONS,
    SPOOFING_OPTIONS,
    optionLabel,
    isActive,
    fingerprintOf,
    fingerprintSummary,
    isDeviceMemoryCompliantSeed,
    analyzeFingerprintWarnings,
    localeSourceLabel,
    cdpEndpoint,
    parseLines,
    browserGroups,
    filterBrowserRecords,
    buildConfigPayload,
    cookieFileName,
  });
});
