(function (root) {
  "use strict";

  const PERMISSION_META = [
    { key: "read", label: "只读查询与视觉感知", desc: "查询状态、节点、浏览器列表、页面截图与结构化快照。", highRisk: false },
    { key: "browser_lifecycle", label: "浏览器生命周期管理", desc: "创建、修改、启动、停止指纹浏览器以及关联的本地代理端口。", highRisk: false },
    { key: "browser_interact", label: "Computer Use 交互操作", desc: "标签页管理、网址导航、鼠标点击/悬停/拖拽、滚轮、键盘输入、等待与弹窗处理。", highRisk: false },
    { key: "browser_delete", label: "永久删除浏览器与 Profile", desc: "高危：允许 Agent 删除浏览器记录及其本地 Profile 数据目录（不可恢复）。", highRisk: true },
    { key: "browser_cookies", label: "导出与导入 Cookie", desc: "高危：允许 Agent 读取或写入浏览器中的登录凭据 Cookie。", highRisk: true },
    { key: "browser_eval", label: "执行任意页面 JavaScript", desc: "高危：允许 Agent 在目标网页主上下文中执行自定义 JS 表达式。", highRisk: true },
  ];

  const CONFIG_TABS = [
    ["streamable_http", "Streamable HTTP"],
    ["claude_code", "Claude Code"],
    ["codex_toml", "Codex"],
    ["stdio_bridge", "Stdio 桥接"],
  ];

  function createMcpRenderer(context) {
    const {
      $,
      appState,
      escapeHtml,
      formatLogTime,
      formatRelativeTime,
      revealedSecrets,
      getActiveConfigTab,
    } = context;

    function renderMcpPage() {
      const container = $("#mcpContent");
      if (!container) return;
      const statusLine = $("#mcpStatusLine");
      const mcp = appState.mcpDetail || appState.mcp;
      if (!mcp) {
        if (statusLine) statusLine.textContent = "正在读取 MCP 服务状态";
        container.innerHTML = `<div class="compact-empty">正在加载 MCP 服务配置…</div>`;
        return;
      }

      const enabled = mcp.enabled === true;
      const sessions = Array.isArray(mcp.sessions) ? mcp.sessions : [];
      const audit = Array.isArray(mcp.audit) ? mcp.audit : [];
      const permissions = mcp.permissions || {};
      const overrides = mcp.overrides || {};
      const token = String(mcp.token || "");
      const tokenRevealed = revealedSecrets.has("mcp:token");
      const maskedToken = token ? `${token.slice(0, 6)}••••••••••••${token.slice(-4)}` : "开启 MCP 后自动生成";
      const activeTab = getActiveConfigTab ? getActiveConfigTab() : "streamable_http";
      const configs = mcp.client_configs || {};
      const selectedConfig = configs[activeTab] || configs.streamable_http || null;

      if (statusLine) {
        statusLine.textContent = enabled
          ? `已开启 · ${mcp.session_count || sessions.length || 0} 个活跃会话 · ${mcp.tool_count || 0} 个工具`
          : "已关闭 · 仅在手动开启后接受外部 Agent 调用";
      }

      const disconnectBtn = $("#mcpDisconnectAll");
      if (disconnectBtn) {
        disconnectBtn.hidden = !(sessions.length > 0 || (mcp.session_count || 0) > 0);
      }
      const rotateBtn = $("#mcpRotateToken");
      if (rotateBtn) {
        rotateBtn.disabled = Boolean(overrides.token_by_env) || !mcp.has_token;
      }

      const envHint = overrides.enabled_by_env || overrides.token_by_env
        ? `<div class="network-warning" role="note"><p><strong>环境变量已生效：</strong>${[
            overrides.enabled_by_env ? "开关由 PROXY_BRIDGE_MCP_ENABLED 固定控制" : "",
            overrides.token_by_env ? "令牌由 PROXY_BRIDGE_MCP_TOKEN 固定提供" : "",
          ].filter(Boolean).join("；")}。</p></div>`
        : "";

      const modeHint = mcp.computer_use_supported === false
        ? `<div class="network-warning" role="note"><p><strong>当前运行模式说明：</strong>Docker 远程浏览器模式当前支持 MCP 节点查询及远程浏览器创建/启动/关闭/删除；基于本机 CDP 的页面截图与 Computer Use 交互仅在本机桌面/无壳模式下可用。</p></div>`
        : "";

      const permissionRows = PERMISSION_META.map((item) => {
        const checked = permissions[item.key] === true;
        return `<label class="settings-toggle-row mcp-perm-row ${item.highRisk ? "is-high-risk" : ""}">
          <span class="settings-toggle-copy">
            <strong>${escapeHtml(item.label)}${item.highRisk ? ` <span class="status-pill is-warn">高危</span>` : ""}</strong>
            <span>${escapeHtml(item.desc)}</span>
          </span>
          <input type="checkbox" class="mcp-perm-checkbox" data-mcp-perm="${escapeHtml(item.key)}" ${checked ? "checked" : ""}>
        </label>`;
      }).join("");

      const configTabsHtml = CONFIG_TABS.map(([key, label]) => {
        const isActive = key === activeTab;
        return `<button type="button" class="filter-chip ${isActive ? "is-active" : ""}" data-action="select-mcp-config-tab" data-mcp-tab="${escapeHtml(key)}" aria-pressed="${isActive ? "true" : "false"}">${escapeHtml(label)}</button>`;
      }).join("");

      const configSnippet = selectedConfig
        ? `<p class="view-hint">${escapeHtml(selectedConfig.note || "")}</p>
           <div class="mcp-code-block">
             <pre><code>${escapeHtml(tokenRevealed || !token ? selectedConfig.content : String(selectedConfig.content || "").replaceAll(token, "<YOUR_MCP_TOKEN>"))}</code></pre>
             <button class="toolbar-button" type="button" data-action="copy-mcp-config" data-mcp-tab="${escapeHtml(activeTab)}">复制配置（含真实令牌）</button>
           </div>`
        : `<p class="view-hint">开启 MCP 服务后将自动生成可直接粘贴到 Agent 客户端的接入配置。</p>`;

      const sessionsHtml = sessions.length
        ? `<div class="responsive-table"><table><thead><tr><th>客户端</th><th>会话 ID</th><th>来源</th><th>协议版本</th><th>最近活动</th><th>操作</th></tr></thead><tbody>${sessions.map((s) => `
            <tr>
              <td><strong>${escapeHtml(s.client_name || "未知客户端")}</strong>${s.client_version ? ` <small>${escapeHtml(s.client_version)}</small>` : ""}</td>
              <td><code>${escapeHtml(String(s.session_id || "").slice(0, 12))}</code></td>
              <td><code>${escapeHtml(s.remote_addr || "")}</code></td>
              <td><code>${escapeHtml(s.protocol_version || "")}</code></td>
              <td>${escapeHtml(formatRelativeTime(s.last_seen_at))}</td>
              <td><button class="row-button danger" type="button" data-action="disconnect-mcp-session" data-session="${escapeHtml(s.session_id)}">断开</button></td>
            </tr>`).join("")}</tbody></table></div>`
        : `<div class="compact-empty">当前没有已连接的外部 Agent 会话。</div>`;

      const auditHtml = audit.length
        ? `<div class="responsive-table"><table><thead><tr><th>时间</th><th>工具</th><th>目标实例</th><th>耗时</th><th>结果</th></tr></thead><tbody>${audit.slice(0, 30).map((entry) => `
            <tr>
              <td><time>${escapeHtml(formatLogTime(entry.ts))}</time></td>
              <td><code>${escapeHtml(entry.tool || "")}</code></td>
              <td>${entry.instance_id ? `<code>${escapeHtml(entry.instance_id)}</code>` : "—"}</td>
              <td>${escapeHtml(`${entry.duration_ms ?? 0} ms`)}</td>
              <td><span class="status-pill ${entry.ok ? "is-ok" : "is-error"}">${entry.ok ? "成功" : "失败"}</span>${entry.error ? `<small class="text-warning"> ${escapeHtml(entry.error)}</small>` : ""}</td>
            </tr>`).join("")}</tbody></table></div>`
        : `<div class="compact-empty">暂无 MCP 工具调用记录。</div>`;

      container.innerHTML = `
        <section class="settings-card mcp-card" aria-label="MCP 总开关">
          <div class="import-card-title">
            <h2 data-i18n>MCP 服务开关</h2>
            <span class="status-pill ${enabled ? "is-ok" : "is-idle"}">${enabled ? "已开启" : "已关闭"}</span>
          </div>
          <div class="settings-toggle-row">
            <div class="settings-toggle-copy">
              <strong data-i18n>开启 MCP 服务，允许外部 AI Agent 调用</strong>
              <span>支持通过 Streamable HTTP（/mcp）或 --mcp-stdio 桥接创建、启动、关闭、删除指纹浏览器，并执行页面访问与 Computer Use 交互。</span>
            </div>
            <label class="settings-switch">
              <input id="mcpEnabledToggle" type="checkbox" ${enabled ? "checked" : ""} ${overrides.enabled_by_env ? "disabled" : ""} aria-label="开启 MCP 服务">
              <span class="settings-switch-track" aria-hidden="true"></span>
            </label>
          </div>
          ${envHint}
          ${modeHint}
          <div class="network-warning" role="note">
            <p><strong>安全边界：</strong>MCP 默认仅允许本机回环地址访问，并拦截浏览器访问 ProxyBridge 控制台端口及 file:///chrome:// 等内部协议。开启高危权限（删除浏览器、Cookie、JS 执行）前请确认调用方 Agent 可信。</p>
          </div>
        </section>

        <section class="settings-card mcp-card" aria-label="接入配置">
          <div class="import-card-title">
            <h2 data-i18n>客户端接入</h2>
            <span class="security-badge">Bearer Token 鉴权</span>
          </div>
          <div class="form-grid settings-form-grid">
            <div class="sync-span-2 sensitive-field">
              <label><span>MCP 端点地址（Streamable HTTP）</span><input id="mcpEndpointInput" type="text" readonly spellcheck="false" value="${escapeHtml(mcp.endpoint || "")}"></label>
              <button class="icon-button" type="button" data-action="copy" data-text="${escapeHtml(mcp.endpoint || "")}" aria-label="复制 MCP 地址" title="复制 MCP 地址">⧉</button>
            </div>
            <div class="sync-span-2 sensitive-field">
              <label><span>访问令牌（Bearer Token）</span><input id="mcpTokenInput" type="text" readonly spellcheck="false" value="${escapeHtml(tokenRevealed ? token : maskedToken)}"></label>
              <button class="icon-button" type="button" data-action="reveal-mcp-token" aria-label="显示或隐藏 MCP 令牌" title="显示或隐藏令牌">${tokenRevealed ? "◌" : "◉"}</button>
              <button class="icon-button" type="button" data-action="copy-mcp-token" ${token ? "" : "disabled"} aria-label="复制 MCP 令牌" title="复制令牌">⧉</button>
              <button class="toolbar-button" type="button" data-action="rotate-mcp-token" ${overrides.token_by_env || !mcp.has_token ? "disabled" : ""}>轮换令牌</button>
            </div>
          </div>
          <div class="pool-link-formats mcp-config-tabs" role="group" aria-label="Agent 客户端配置模板">${configTabsHtml}</div>
          ${configSnippet}
        </section>

        <form id="mcpSettingsForm" class="settings-card mcp-card">
          <div class="import-card-title">
            <h2 data-i18n>权限分级与行为设置</h2>
          </div>
          <div class="mcp-perm-list">${permissionRows}</div>
          <div class="form-grid settings-form-grid mcp-options-grid">
            <label class="settings-toggle-row sync-span-2">
              <span class="settings-toggle-copy">
                <strong>启动浏览器时默认开启本机 CDP 调试端口</strong>
                <span>推荐开启。通过 MCP 创建或启动的本机浏览器将自动就绪 CDP，直接支持截图与 Computer Use。</span>
              </span>
              <input id="mcpDefaultEnableCdp" type="checkbox" ${mcp.default_enable_cdp !== false ? "checked" : ""}>
            </label>
            <label class="settings-toggle-row sync-span-2">
              <span class="settings-toggle-copy">
                <strong>交互动作后默认附带最新截图</strong>
                <span>开启后，点击、输入、滚动、导航等工具未显式传 include_screenshot 时也会自动附带截图。</span>
              </span>
              <input id="mcpAutoScreenshot" type="checkbox" ${mcp.auto_screenshot_on_action === true ? "checked" : ""}>
            </label>
            <label class="settings-toggle-row sync-span-2">
              <span class="settings-toggle-copy">
                <strong>允许局域网设备访问 MCP 端点</strong>
                <span>默认关闭（仅本机回环）。仅当其他机器上的 Agent 需要远程调用且网络可信时开启。</span>
              </span>
              <input id="mcpAllowLan" type="checkbox" ${mcp.allow_lan === true ? "checked" : ""}>
            </label>
            <label>
              <span>最大并发会话数</span>
              <input id="mcpMaxSessions" type="number" min="1" max="32" step="1" value="${escapeHtml(mcp.max_sessions ?? 8)}">
            </label>
            <label class="sync-span-2">
              <span>局域网允许的 IP / CIDR（每行一项）</span>
              <textarea id="mcpAllowedCidrs" rows="2" spellcheck="false">${escapeHtml((mcp.allowed_cidrs || []).join("\n"))}</textarea>
            </label>
          </div>
          <div class="import-card-actions">
            <button class="primary-button" type="submit" id="mcpSaveButton">保存 MCP 配置</button>
          </div>
        </form>

        <section class="settings-card mcp-card" aria-label="活跃 MCP 会话">
          <div class="import-card-title">
            <h2 data-i18n>活跃 Agent 会话</h2>
            <span class="countline">${sessions.length} 个连接</span>
          </div>
          ${sessionsHtml}
        </section>

        <section class="settings-card mcp-card" aria-label="最近 MCP 调用审计">
          <div class="import-card-title">
            <h2 data-i18n>最近调用审计</h2>
            <button class="row-button" type="button" data-action="refresh-mcp-status">刷新</button>
          </div>
          ${auditHtml}
        </section>
      `;
    }

    return renderMcpPage;
  }

  const api = { createMcpRenderer };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.ProxyBridgePages = { ...(root.ProxyBridgePages || {}), ...api };
})(typeof window !== "undefined" ? window : globalThis);
