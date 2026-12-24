import MarkdownIt from "./vendor/markdown-it-15.2.1.min.mjs";

const $ = (selector, root = document) => root.querySelector(selector);
const esc = (value = "") => String(value).replace(/[&<>"']/g, c => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
})[c]);

// 用户和助手的消息都不可信。禁用原始 HTML 和自动加载的远程图片。
const markdown = new MarkdownIt({ html: false, breaks: true, linkify: true });
markdown.validateLink = href => /^(?:https?:\/\/|mailto:)/i.test(href);
markdown.renderer.rules.image = (tokens, i) => esc(tokens[i].content || "图片");
markdown.renderer.rules.link_open = (tokens, i, options, env, renderer) => {
  tokens[i].attrSet("target", "_blank");
  tokens[i].attrSet("rel", "noopener noreferrer");
  return renderer.renderToken(tokens, i, options);
};

// 通过 HTTP 访问远程 Orbit 时不是安全上下文，crypto.randomUUID 不可用；回退到 getRandomValues。
function requestId() {
  if (globalThis.crypto?.randomUUID) return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  if (globalThis.crypto?.getRandomValues) crypto.getRandomValues(bytes);
  else for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map(b => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
const state = {
  inventory: { skills: [], mcp: [], agents: [], local_tools: [] }, tasks: [],
  status: {}, selected: null, creating: false, dirty: false, message: "", cursor: 0,
  sending: false, connected: false, eventController: null,
  installations: [], runs: [], learningJobs: [], candidates: [], bindings: [],
  deliveries: [], releaseData: null, evaluationData: null, selectedSkill: null, lastInstallation: null,
  workerCommand: null,
};
const labels = {
  queued: "排队中", running: "执行中", waiting: "等待处理", waiting_permission: "需要授权",
  completed: "已完成", partial: "部分完成", failed: "未完成", cancelled: "已取消", ready: "可连接",
  error: "连接失败", untested: "尚未测试", registered: "已登记", connected: "已连接",
  disconnected: "已断开", active: "执行中", collecting: "采集中", complete: "完整",
  incomplete: "不完整", settled_incomplete: "超时未补齐", pending: "待同步",
  downloaded: "已下载", installed: "已安装", notified: "已通知", superseded: "已作废",
  conflict: "本地冲突", revoked: "已撤销", cleaned: "已清理", draft: "草稿",
  validation_failed: "验证未通过", awaiting_review: "待审核", needs_remerge: "待重新合并",
  published: "已发布", rejected: "已拒绝", merged: "已合并", no_change: "无需修改",
  insufficient_evidence: "证据不足", candidate: "已生成候选", candidate_merged: "已合并候选",
  method_defect: "方法缺陷", transient_failure: "临时故障", permission_issue: "权限问题",
  none: "无明确缺陷",
};
const sections = {
  agents: { title: "你的 Agent 团队", description: "为每位员工明确职责，选择它可以使用的能力。", singular: "Agent" },
  skills: { title: "Skill 方法库", description: "管理可复用的方法与规范，再将它们交给合适的员工。", singular: "Skill" },
  mcp: { title: "MCP 连接", description: "连接外部工具，确认工具权限，然后按需分配。", singular: "MCP" },
  installations: { title: "Agent 接入实例", description: "注册外部执行环境，安装接入组件，检查连通性与采集能力。", singular: "接入实例" },
  traces: { title: "任务 Trace", description: "查看外部与内部执行的完整性、事件、版本和用户验收反馈。", singular: "运行" },
  learning: { title: "学习与候选", description: "查看集中学习的触发依据、候选差异、验证结果与未发布原因。", singular: "候选" },
  releases: { title: "Skill 版本", description: "管理发布策略、当前正式版、历史差异与恢复记录。", singular: "版本" },
  deliveries: { title: "安装与分发", description: "查看谁获准使用、谁固定旧版、谁已送达、安装或实际使用。", singular: "分发" },
};
const v2Sections = ["installations", "traces", "learning", "releases", "deliveries"];
let noticeTimer;
function notice(message, error = false) {
  const element = $("#notice");
  element.textContent = message;
  element.className = error ? "error" : "";
  element.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { element.hidden = true; }, error ? 7000 : 3500);
}
function headers() {
  const token = sessionStorage.getItem("orbit-access");
  return token ? { Authorization: `Bearer ${token}` } : {};
}
async function api(path, options = {}) {
  const response = await fetch(`/v1/personal${path}`, {
    ...options, headers: { ...headers(), ...(options.body ? { "Content-Type": "application/json" } : {}), ...options.headers },
  });
  if (response.status === 401) {
    if (!$("#auth-dialog").open) $("#auth-dialog").showModal();
    throw new Error("请先连接管理账号");
  }
  const value = await response.json();
  if (!response.ok) {
    const detail = Array.isArray(value.detail)
      ? value.detail.map(item => `${item.loc?.slice(1).join(".") || "配置"}：${item.msg}`).join("；")
      : value.detail || "请求未完成，请重试";
    throw new Error(detail);
  }
  return value;
}
async function upload(path, formData) {
  const response = await fetch(`/v1/personal${path}`, {
    method: "POST", headers: headers(), body: formData,
  });
  if (response.status === 401) {
    if (!$("#auth-dialog").open) $("#auth-dialog").showModal();
    throw new Error("请先连接管理账号");
  }
  const value = await response.json();
  if (!response.ok) {
    const detail = Array.isArray(value.detail)
      ? value.detail.map(item => `${item.loc?.slice(1).join(".") || "配置"}：${item.msg}`).join("；")
      : value.detail || "上传未完成，请重试";
    throw new Error(detail);
  }
  return value;
}
const send = (path, body, method = "POST") => api(path, { method, body: JSON.stringify(body) });
const section = () => location.pathname.startsWith("/manage/") ? location.pathname.split("/")[2] : "workbench";
const isV2 = () => v2Sections.includes(section());
const hasTeam = () => state.inventory.agents.some(agent => agent.data.personal);
const badge = (status) => `<span class="status ${esc(status)}">${esc(labels[status] || status)}</span>`;
// 调度状态说明任务是否还在跑；结果状态说明已经交付了什么（例如“部分完成”）。
const jobBadge = (job) => badge(job.artifact?.status === "partial" ? "partial" : job.status);
const jobProgressText = (job) => job.progress && ["queued", "running", "waiting"].includes(job.status) ? job.progress.message || "" : "";
function navigate(path) {
  if (state.dirty && !confirm("配置尚未保存，确定离开吗？")) return;
  history.pushState({}, "", path);
  state.selected = new URLSearchParams(location.search).get("edit");
  state.creating = false;
  state.dirty = false;
  render();
  if (isV2()) refresh({ inventory: true, learning: true }).catch(error => notice(error.message, true));
}
function shell(content) {
  const current = section();
  const team = hasTeam();
  const nav = (key, path, icon, label) => `<a class="nav ${current === key ? "active" : ""}" href="${path}" data-nav><span class="nav-icon" aria-hidden="true">${icon}</span>${label}</a>`;
  return `<div class="shell">
    <aside class="sidebar">
      <a class="brand" href="/" data-nav><span class="orbit-mark" aria-hidden="true"></span>Orbit</a>
      <nav aria-label="主导航">
        ${nav("workbench", "/", "◉", team ? "工作台" : "开始")}
        <div class="nav-section">管理配置</div>
        ${team ? nav("agents", "/manage/agents", "▦", "Agent 团队") : ""}
        ${nav("skills", "/manage/skills", "◇", "Skill 方法库")}
        ${team ? nav("mcp", "/manage/mcp", "⌁", "MCP 连接") : ""}
        <div class="nav-section">接入与持续学习</div>
        ${nav("installations", "/manage/installations", "⇄", "接入实例")}
        ${nav("traces", "/manage/traces", "≡", "任务 Trace")}
        ${nav("learning", "/manage/learning", "✧", "学习与候选")}
        ${nav("releases", "/manage/releases", "↑", "Skill 版本")}
        ${nav("deliveries", "/manage/deliveries", "⇩", "安装与分发")}
      </nav>
      <div class="sidebar-footer"><p>${team ? "一个入口，与你的团队一起工作。" : "接入本地 Agent，持续积累可复用方法。"}</p><button class="quiet" data-action="credentials">切换访问凭据</button></div>
    </aside><main class="main">${content}</main></div>`;
}
function setupPage() {
  return `<header class="page-head"><div><h1>接入你的本地 Agent</h1><p>用本机 Claude Code 等执行引擎完成任务，并在 Orbit 里管理可复用 Skill。</p></div></header>
    <div class="v2-stack">
      <section class="v2-card"><h2>接入一个外部 Agent</h2>
        <p>在「接入实例」里填一个名字、选择 Claude Code 或 TRAE CLI，一步创建对应的 Agent、登记实例并生成接入命令。接入后可以直接在实例卡片里勾选 Skill，不需要先组建内部团队。</p>
        <div class="toolbar"><button class="primary" data-action="open-installations">开始接入</button></div></section>
      <section class="v2-card"><h2>可选：启用个人助理团队</h2>
        <p>需要 Orbit 托管的个人助理、产品经理、研发工程师和后台派单时再启用。仅接入本机 Claude Code / TRAE CLI 不需要打开这一层。</p>
        <button data-action="enable-team">启用个人助理团队</button></section>
      <p class="muted">外部接入目前负责 Hook 采集和受管 Skill 同步。MCP、模型和系统权限仍由本机的 Claude Code / TRAE CLI 自己管理。</p>
    </div>`;
}
function workbench() {
  if (!hasTeam()) return setupPage();
  const roots = state.tasks.filter(job => job.kind === "conversation").reverse();
  const employees = state.inventory.agents.filter(agent => agent.enabled && !agent.data.personal);
  const hasPersonal = state.inventory.agents.some(agent => agent.enabled && agent.data.personal);
  const messages = roots.length ? roots.map(job => {
    const attention = state.tasks.filter(item => (item.root_id === job.id || item.id === job.id) && ["permission", "question", "approval"].includes(item.waiting_for) && !["completed", "cancelled", "failed"].includes(item.status));
    return `
    <article class="message user"><div class="byline">你</div><div class="body markdown">${markdown.render(job.text)}</div></article>
    <article class="message assistant"><div class="byline"><span class="avatar">助</span>${esc(job.agent_name)} ${jobBadge(job)}</div>
      ${job.output ? `<div class="body markdown">${markdown.render(job.output)}</div>`
        : `<div class="body">${esc(job.error || jobProgressText(job) || (job.status === "queued" ? "已收到，正在安排。" : "正在处理，你可以继续发送其他需求。"))}</div>`}
      ${job.status === "waiting_permission" ? `<p><a href="/manage/agents?edit=${encodeURIComponent(job.agent_id)}" data-nav>查看并配置所需权限</a></p>` : ""}
      ${attention.map(item => `<div class="interaction"><p>${esc(item.agent_name)}${item.waiting_for === "permission" ? "需要你配置权限" : item.waiting_for === "approval" ? "有一项操作等待你确认" : "需要你补充信息"}，相关工作已暂停。</p><button data-action="task" data-id="${esc(item.id)}">查看并处理</button></div>`).join("")}
      <button class="quiet" data-action="task" data-id="${esc(job.id)}">查看过程</button>
    </article>`; }).join("") : `
    <div class="welcome"><h2>今天，想和团队完成什么？</h2>
      <p>把目标交给个人助手。它会安排专业员工，在有结果或需要你决定时回来找你。</p>
      <div class="suggestions"><button data-action="suggest" data-text="帮我梳理一个个人任务管理工具的需求，先给出范围和验收标准。">梳理一个需求</button>
      <button data-action="suggest" data-text="介绍一下当前团队各自可以做什么，以及还需要配置哪些能力。">看看团队能做什么</button></div>
    </div>`;
  return `<header class="page-head"><div><h1>个人工作台</h1><p>交代目标，跟踪进展，把判断留给你。</p></div><div class="model-label">${esc(state.status.model || "正在连接")}</div></header>
    ${state.status.model_configured === false ? `<div class="banner">当前使用规则模式。连接模型后，个人助手才能理解需求并协调员工。你现在可以先配置团队。</div>` : ""}
    ${!hasPersonal ? `<div class="banner">还没有启用的个人助手，请先到 <a href="/manage/agents" data-nav>Agent 团队</a> 创建并启用。</div>` : ""}
    <div class="workbench"><section class="conversation" aria-label="与个人助手对话">
      <div class="messages" id="messages">${messages}</div>
      <form class="composer" id="message-form"><label for="message" class="muted">交给个人助手</label>
        <textarea id="message" name="text" aria-describedby="message-hint" placeholder="描述你想完成的事，也可以补充范围和交付要求…" required maxlength="16000">${esc(state.message)}</textarea>
        <div class="composer-actions"><small id="message-hint">Enter 发送，Shift + Enter 换行</small><button class="primary" type="submit">发送需求</button></div>
      </form></section>
      <aside class="task-rail"><h2>我的员工</h2><div class="team-people">${employees.map(agent => `<span class="person-tag"><span class="avatar">${esc(agent.data.name[0])}</span>${esc(agent.data.name)}</span>`).join("") || `<a href="/manage/agents" data-nav>配置员工</a>`}</div>
        <h2>后台工作 <small>${state.tasks.filter(job => !["completed", "failed", "cancelled"].includes(job.status)).length} 项进行中</small></h2>
        <div class="task-list">${state.tasks.slice(0, 30).map(job => `<button class="task-row" data-action="task" data-id="${esc(job.id)}"><span class="row-meta"><small>${esc(job.agent_name)}</small>${jobBadge(job)}</span><span class="title">${esc(job.text)}</span></button>`).join("") || `<p class="empty">任务安排后会出现在这里。完成的工作与执行记录也会保留。</p>`}</div>
      </aside></div>`;
}
function assetKey() { return section(); }
function selectedAsset() { return state.inventory[assetKey()]?.find(item => item.id === state.selected); }
function usedBy(asset) { return asset?.used_by?.length ? asset.used_by.map(item => item.name).join("、") : "暂无其他 Agent 引用"; }
function checkbox(name, value, label, checked, description = "", disabled = false) {
  return `<label class="check"><input type="checkbox" name="${esc(name)}" value="${esc(value)}" ${checked ? "checked" : ""} ${disabled ? "disabled" : ""}><span>${esc(label)}${description ? `<small>${esc(description)}</small>` : ""}</span></label>`;
}
function employeeForm(asset) {
  const data = asset?.data || { name: "", description: "", instructions: "", skills: [], mcp: {}, tools: [], delegates: [], personal: false, approvals: "writes" };
  const skills = state.inventory.skills;
  const connections = state.inventory.mcp;
  return `<form id="agent-form">
    <div class="field-grid"><label>员工名称<input type="text" name="name" value="${esc(data.name)}" required maxlength="80" placeholder="例如：数据分析师"></label>
    <label>一句话职责<input type="text" name="description" value="${esc(data.description)}" maxlength="1000" placeholder="让个人助手知道何时找它"></label></div>
    <label>职责与工作要求<textarea name="instructions" required maxlength="24000" placeholder="描述任务范围、工作方法和交付要求…">${esc(data.instructions)}</textarea></label>
    ${checkbox("personal", "yes", "作为我的个人助手", data.personal, "负责与你对话、派单和汇总；同时只能启用一个个人助手。")}
    <label>人工操作审批<select name="approvals"><option value="writes" ${data.approvals === "writes" ? "selected" : ""}>写操作需要确认</option><option value="always" ${data.approvals === "always" ? "selected" : ""}>每次工具操作都需要确认</option></select></label>
    <fieldset><legend>可加载的 Skill</legend>${skills.map(skill => checkbox("skills", skill.id, skill.data.name, data.skills.includes(skill.id), skill.enabled ? skill.data.description : "已停用，保存前请移除绑定")).join("") || `<small>还没有 Skill。先到 <a href="/manage/skills" data-nav>方法库</a> 注册。</small>`}</fieldset>
    <fieldset><legend>可调用的 MCP 工具</legend>${connections.map(connection => `<div class="subgroup"><h3>${esc(connection.data.name)} ${badge(connection.data.status)}</h3>
      ${connection.data.tools.filter(tool => tool.confirmed).map(tool => checkbox(`mcp:${connection.id}`, tool.name, tool.name, (data.mcp[connection.id] || []).includes(tool.name), `${tool.permission === "writable" ? "写操作" : "只读"} · ${tool.description}`)).join("") || `<small>测试连接并确认工具读写权限后，才能分配。</small>`}</div>`).join("") || `<small>还没有连接。先到 <a href="/manage/mcp" data-nav>MCP 管理</a> 添加。</small>`}</fieldset>
    <fieldset><legend>可使用的本地工具</legend>${state.inventory.local_tools.map(tool => checkbox("tools", tool.name, tool.name, data.tools.includes(tool.name), tool.description)).join("") || `<small>暂无已注册的本地工具。</small>`}</fieldset>
    <fieldset><legend>可派单的员工（个人助手使用）</legend>${state.inventory.agents.filter(agent => agent.id !== asset?.id && !agent.data.personal).map(agent => checkbox("delegates", agent.id, agent.data.name, data.delegates.includes(agent.id), agent.data.description)).join("") || `<small>先创建员工，再将它分配给个人助手。</small>`}</fieldset>
    <div class="preview" id="capability-preview"></div>
    <div class="toolbar"><button class="primary" type="submit">保存配置</button><small>保存新版本，后续任务使用新配置。移除授权会阻止后续调用。</small></div>
  </form>`;
}
function skillForm(asset) {
  if (!asset) return `<form id="skill-upload-form"><label>Skill 文件夹<input type="file" name="files" webkitdirectory multiple></label><p class="field-help">选择包含 SKILL.md 的文件夹，脚本、参考资料和模板会一起上传；最多 128 个文件、总计 4 MiB。注册会保存独立版本，不运行脚本。如果浏览器不支持文件夹选择，可多选文件夹内的全部文件。</p><button class="primary" type="submit">上传并注册 Skill</button></form>`;
  return `<form id="skill-form"><p class="muted">${esc(asset.data.description)}</p><label>SKILL.md<textarea class="code-editor" name="content" spellcheck="false" required>${esc(asset.data.content)}</textarea></label>
    <p class="field-help">包含 name、description 的 frontmatter 和正文。保存时校验格式，并生成新版本。</p>
    <details><summary>来源与附带资源</summary><p>${esc(asset.data.source)}</p><pre>${esc(asset.data.resources.join("\n") || "没有附带资源")}</pre></details>
    <p class="muted">使用此 Skill：${esc(usedBy(asset))}</p><button class="primary" type="submit">校验并保存</button></form>`;
}
function mcpForm(asset) {
  const data = asset?.data || { name: "", url: "", credential_env: "", tools: [], status: "untested" };
  return `<form id="mcp-form"><label>连接名称<input name="name" type="text" required value="${esc(data.name)}" placeholder="例如：项目文档"></label>
    <label>服务地址<input name="url" type="url" required value="${esc(data.url)}" placeholder="http://127.0.0.1:8001/mcp"></label>
    <p class="field-help">支持 Streamable HTTP。地址中请勿携带凭据。</p>
    <label>认证环境变量（可选）<input name="credential_env" type="text" value="${esc(data.credential_env || "")}" placeholder="例如：DOCUMENTS_API_KEY" pattern="[A-Z][A-Z0-9_]+"></label>
    <p class="field-help">引用运行服务时设置的凭据，页面不会显示实际秘密值。</p>
    <div class="toolbar"><button class="primary" type="submit">保存连接</button>${asset ? `<button type="button" data-action="test-mcp" data-id="${esc(asset.id)}">测试连接并刷新工具</button>` : ""}</div></form>
    ${asset ? `<div class="subgroup" style="margin-top:28px"><h3>工具目录 ${badge(data.status)}</h3>${data.error ? `<div class="banner">${esc(data.error)}</div>` : ""}
      <p class="field-help" style="margin-top:8px">先确认每个工具是只读还是写操作，再到 Agent 页面勾选。测试不会执行业务工具。</p>
      ${data.tools.length ? `<form id="mcp-tools-form">${data.tools.map(tool => `<div class="tool-policy"><div><strong>${esc(tool.name)}</strong><p>${esc(tool.description)}</p><small>${tool.confirmed ? "已确认" : "待人工确认"}</small><details><summary>输入参数</summary><pre>${esc(JSON.stringify(tool.input_schema, null, 2))}</pre></details></div>
        <select aria-label="${esc(tool.name)} 读写权限" data-tool="${esc(tool.name)}"><option value="writable" ${tool.permission === "writable" ? "selected" : ""}>写操作</option><option value="readonly" ${tool.permission === "readonly" ? "selected" : ""}>只读</option></select></div>`).join("")}<div class="toolbar"><button class="primary" type="submit">确认工具权限</button></div></form>` : `<p class="empty">保存连接后测试，以获取工具目录。</p>`}</div>` : ""}`;
}
function management() {
  const key = assetKey(), info = sections[key];
  if (!info) return `<h1>页面不存在</h1><a href="/" data-nav>回到工作台</a>`;
  if (v2Sections.includes(key)) return v2Management(key);
  const records = state.inventory[key];
  if (!state.selected && !state.creating && records.length) state.selected = records[0].id;
  const asset = state.creating ? null : selectedAsset();
  const form = key === "agents" ? employeeForm : key === "skills" ? skillForm : mcpForm;
  const title = asset ? asset.data.name : `新增 ${info.singular}`;
  const relatedAgents = asset ? (key === "agents" ? [asset.id] : asset.used_by.map(item => item.id)) : [];
  const relatedTasks = state.tasks.filter(item => relatedAgents.includes(item.agent_id) && !["completed", "failed", "cancelled"].includes(item.status));
  return `<header class="page-head"><div><h1>${info.title}</h1><p>${info.description}</p></div><a href="/" data-nav>回到工作台</a></header>
    <div class="management"><aside class="asset-list"><div class="list-head"><span>${records.length} 个${info.singular}</span><button data-action="new">新增</button></div><div class="asset-items">
      ${records.map(item => `<button class="asset-row ${item.id === state.selected && !state.creating ? "active" : ""}" data-action="select" data-id="${esc(item.id)}"><span class="name">${esc(item.data.name)}</span><span class="desc">${esc(item.data.description || item.data.url || "")}</span><span class="row-meta"><small>版本 ${item.revision}</small><span class="status ${item.enabled ? "ready" : "cancelled"}">${item.enabled ? "已启用" : "已停用"}</span></span></button>`).join("") || `<p class="empty" style="padding:20px">添加第一个${info.singular}。</p>`}
    </div></aside><section class="editor"><div class="editor-head"><div><h2>${esc(title)}</h2>${asset ? `<small>版本 ${asset.revision} · ${esc(usedBy(asset))}</small>` : `<small>注册后只向明确绑定的 Agent 开放。</small>`}</div>
    ${asset ? `<div class="toolbar tight"><button data-action="toggle" data-id="${esc(asset.id)}" class="${asset.enabled ? "danger" : ""}">${asset.enabled ? "停用" : "启用"}</button>${key === "agents" ? `<button class="danger" data-action="delete-agent" data-id="${esc(asset.id)}">删除</button>` : ""}</div>` : ""}</div>
    ${relatedTasks.length ? `<div class="preview"><strong>关联员工的进行中任务</strong>${relatedTasks.map(job => `<button class="quiet" data-action="task" data-id="${esc(job.id)}">${esc(job.agent_name)}：${esc(job.text.slice(0,45))} · ${esc(labels[job.status])}</button>`).join("")}</div>` : ""}
    ${form(asset)}</section></div>`;
}
function v2Header(key, extra = "") {
  const info = sections[key];
  return `<header class="page-head"><div><h1>${info.title}</h1><p>${info.description}</p></div>${extra || `<a href="/" data-nav>回到工作台</a>`}</header>`;
}
function installationForm() {
  const agents = state.inventory.agents.filter(agent => agent.enabled && !agent.data.personal);
  const skills = state.inventory.skills;
  return `<form id="installation-form" class="v2-card"><h2>接入一个 Agent</h2>
    <div class="field-grid"><label>名称<input name="name" required maxlength="80" placeholder="例如：本机 Claude Code"></label>
    <label>执行引擎<select name="engine"><option value="claude-code">Claude Code（已通过契约验证）</option><option value="trae-cli">TRAE CLI / traex（已通过契约验证）</option><option value="codex-cli">Codex CLI（已通过契约验证）</option></select></label></div>
    <p class="field-help">默认会用这里的名称自动创建一个新的执行角色 Agent 并绑定到新实例；个人助理会按角色职责把任务派给这个实例。</p>
    <label data-new-agent-only>角色职责（个人助理据此派单）<input name="description" maxlength="1000" placeholder="例如：负责需求分析、PRD 与验收标准；需要澄清需求时找我"></label>
    <label data-new-agent-only>补充执行要求（可选）<textarea name="instructions" maxlength="24000" placeholder="例如：输出前先列出假设和未确认的问题，不要虚构测试结果。"></textarea></label>
    <label>工作目录（可选）<input name="workdir" maxlength="2048" placeholder="例如：D:/Projects/my-app；留空使用 Orbit 服务启动目录"></label>
    <fieldset data-new-agent-only><legend>初始 Skill（可选，仅新建 Agent 时生效）</legend>
      ${skills.map(skill => checkbox("skills", skill.id, skill.data.name, false, `${skill.enabled ? "" : "已停用 · "}${skill.data.description || "（无说明）"}`, !skill.enabled)).join("") || `<small>还没有 Skill。可以先接入，再回到实例卡片里为它配置 Skill。</small>`}
      <p class="field-help">选中的 Skill 会授权给新 Agent，并以「跟随更新」绑定到这个实例。MCP 同步暂未接入外部实例；模型和系统工具权限仍由 Claude Code / TRAE CLI / Codex CLI 自己管理。</p>
    </fieldset>
    ${agents.length ? `<details><summary>复用已有 Agent（可选）</summary>
      <label>已有 Agent<select name="agent_id"><option value="">不选：创建同名的新 Agent</option>${agents.map(agent => `<option value="${esc(agent.id)}">${esc(agent.data.name)}${agent.enabled ? "" : "（已停用）"}</option>`).join("")}</select></label>
      <p class="field-help">复用后沿用该 Agent 现有的职责和 Skill 授权。该角色的新派单会交给已连接的接入实例执行；可稍后在实例卡片里编辑 Skill。</p>
    </details>` : ""}
    <p class="field-help">登记后还需在目标机器安装接入组件并完成连通性检查，仅登记名称不会被标记为已连接。</p>
    <div class="toolbar"><button class="primary" type="submit">创建 Agent 并生成接入命令</button></div>
    ${state.lastInstallation ? `<div class="preview"><strong>接入凭据只显示一次，请立即保存</strong><p>Agent：${esc(state.lastInstallation.agent?.data?.name || "")} · 实例 ID：${esc(state.lastInstallation.installation.id)}</p><pre>${esc(state.lastInstallation.install_command)}</pre><small>在目标机器的终端运行。如果提示找不到 <code>orbit</code>，在命令开头加上 <code>uv run</code>，或先激活安装了本包的虚拟环境。</small></div>` : ""}
  </form>`;
}
function installationCard(item) {
  const caps = item.capabilities || {};
  const features = caps.features || {};
  const connectivity = item.connectivity || {};
  const config = item.config_state || {};
  const agent = state.inventory.agents.find(a => a.id === item.agent_id);
  const bindings = state.bindings.filter(b => b.installation_id === item.id);
  const deliveries = state.deliveries.filter(d => d.installation_id === item.id);
  const authorized = new Set(agent?.data.skills || []);
  const sharedCount = state.installations.filter(other => other.agent_id === item.agent_id).length;
  return `<section class="v2-card">
    <div class="editor-head"><div><h2>${esc(item.name)} ${badge(item.connection_state)}</h2>
      <small>${esc(item.engine)} ${esc(item.engine_version || "版本未知")} · 绑定 <a href="/manage/agents?edit=${encodeURIComponent(item.agent_id)}" data-nav>${esc(agent?.data.name || item.agent_id)}</a> · ${esc(item.token_prefix || "")}…</small>
      <small>角色职责：${esc(agent?.data.description || "未填写（个人助理无法据此选择）")} · 工作目录：${esc(item.workdir || "使用 Orbit 服务启动目录")}</small></div>
      <div class="toolbar tight">${item.enabled ? `<button data-action="worker-command" data-id="${esc(item.id)}">激活 Worker</button>` : ""}<button data-action="installation-toggle" data-id="${esc(item.id)}" data-enabled="${item.enabled ? "false" : "true"}">${item.enabled ? "断开" : "启用"}</button><button class="danger" data-action="delete-installation" data-id="${esc(item.id)}">删除</button></div></div>
    ${state.workerCommand?.installationId === item.id ? `<div class="preview"><strong>启动 Worker 命令</strong><p>Profile：<code>${esc(state.workerCommand.profile || "")}</code></p><pre>${esc(state.workerCommand.command || "")}</pre><small>${esc(state.workerCommand.note || "")}</small><small>旧版 Orbit 可用：<code>${esc(state.workerCommand.fallback_command || "")}</code></small><small>希望登录后自动启动：<code>${esc(state.workerCommand.autostart_command || "")}</code></small></div>` : ""}
    <div class="v2-facts">
      <div><strong>连通性</strong>${connectivity.verified ? `<span class="status completed">已验证</span><small>${esc(connectivity.checked_at || "")}</small>` : `<span class="status waiting">未验证</span>`}</div>
      <div><strong>可采集事件</strong>${(caps.events || []).map(e => `<code>${esc(e)}</code>`).join(" ") || `<small>未知</small>`}</div>
      <div><strong>已落实隔离能力</strong>${Object.entries(caps.isolation || {}).map(([k, v]) => `<span class="pill">${esc(k)}：${v ? "是" : "否"}</span>`).join(" ") || `<small>未报告</small>`}</div>
      <div><strong>Hook 配置</strong><small>${esc(config.settings_path || "尚未报告")} · 事件 ${(config.managed_hook_events || []).length} 个</small></div>
      <div><strong>采集状态</strong>${config.queue?.degraded ? `<span class="status failed">采集降级</span><small>已丢弃 ${config.queue.dropped_events || 0} 条非关键事件</small>` : `<span class="status completed">正常</span><small>待上传 ${config.queue?.pending_events ?? 0} 条</small>`}</div>
      <div><strong>本地未纳管 Skill</strong>${(config.local_skills || []).filter(s => !s.managed).map(s => `<span class="pill">${esc(s.name)}</span>`).join(" ") || `<small>无</small>`}</div>
    </div>
    <form class="capability-picker" data-installation-skills="${esc(item.id)}" data-agent-revision="${agent?.revision ?? ""}">
      <div class="editor-head"><div><h3>Skill 授权与同步</h3>
        <small>勾选即把 Skill 授权给绑定的 Agent，并以「跟随更新」安装到此实例；取消勾选会撤销授权并停止使用。</small></div>
        <button type="submit">保存配置</button></div>
      <label class="workdir-field">工作目录（可选）<input type="text" name="workdir" value="${esc(item.workdir || "")}" maxlength="2048" placeholder="留空则使用 Orbit 服务启动目录"></label>
      <label class="check web-access-field"><input type="checkbox" name="web_access" ${item.web_access ? "checked" : ""}><span>允许联网检索<small>仅给此实例额外授予联网检索权限，默认关闭；联网内容可能含不可信指令，请只对可信任务开启。</small></span></label>
      <div class="check-grid">${state.inventory.skills.map(skill => `<label class="check"><input type="checkbox" name="skill" value="${esc(skill.id)}" ${skill.enabled && authorized.has(skill.id) ? "checked" : ""} ${skill.enabled ? "" : "disabled"}><span>${esc(skill.data.name)}<small>${esc(skill.enabled ? (skill.data.description || "（无说明）") : "已停用，保存配置时会移除该授权")}</small></span></label>`).join("") || `<small>还没有 Skill。先到 Skill 方法库注册。</small>`}</div>
      ${sharedCount > 1 ? `<p class="field-help">这个 Agent 同时绑定到 ${sharedCount} 个接入实例，Skill 授权由它们共享；取消授权会影响其他实例。</p>` : ""}
    </form>
    ${bindings.length ? `<table class="v2-table"><thead><tr><th>Skill</th><th>策略</th><th>目标</th><th>已安装</th><th>最后使用</th><th>状态</th><th></th></tr></thead><tbody>
      ${bindings.map(b => `<tr><td>${esc(b.skill_name || b.skill_id)}</td>
        <td><form class="inline-form" data-binding-policy data-id="${esc(b.id)}" data-revision="${b.revision}">
          <select name="update_policy"><option value="follow" ${b.update_policy === "follow" ? "selected" : ""}>跟随更新</option><option value="fixed" ${b.update_policy === "fixed" ? "selected" : ""}>固定版本</option></select>
          <button type="submit">更新</button></form></td>
        <td>${b.target_version ?? "-"}</td><td>${b.installed_version ?? "-"}</td><td>${b.last_used_version ?? "-"}</td>
        <td>${badge(b.sync_status)}${b.available_version ? ` <small>可用 v${b.available_version}</small>` : ""}${b.error ? `<small class="error-text">${esc(b.error)}</small>` : ""}</td>
        <td>${b.sync_status !== "revoked" ? `<button class="quiet danger" data-action="delete-binding" data-installation="${esc(item.id)}" data-skill="${esc(b.skill_id)}">移除 Skill</button>` : ""}</td></tr>`).join("")}
      </tbody></table>` : `<p class="muted">尚未绑定受管 Skill。</p>`}
    ${deliveries.length ? `<details><summary>分发任务 ${deliveries.length} 条</summary>${deliveries.slice(0, 12).map(d => `<div class="history-item"><small>v${d.release_version} · ${d.action === "notify" ? "更新通知" : "安装"} · ${esc(labels[d.status] || d.status)}</small>${d.error ? `<p class="error-text">${esc(d.error)}</p>` : ""}</div>`).join("")}</details>` : ""}
  </section>`;
}
function installationsPage() {
  return `${v2Header("installations")}
    <div class="v2-stack">${installationForm()}
      ${state.installations.map(installationCard).join("") || `<p class="empty">还没有接入实例。登记一个实例并运行接入命令后，这里会展示引擎版本、事件能力与隔离能力。</p>`}
    </div>`;
}
function tracesPage() {
  return `${v2Header("traces")}
    <div class="v2-card"><div class="list-head"><span>${state.runs.length} 条运行记录</span><button data-action="refresh-learning">刷新</button></div>
      <table class="v2-table"><thead><tr><th>目标</th><th>来源</th><th>状态</th><th>完整度</th><th>实际使用 Skill</th><th>反馈</th><th></th></tr></thead><tbody>
      ${state.runs.map(run => `<tr><td>${esc((run.goal || "（无目标）").slice(0, 80))}<small>${esc(run.id)}</small></td>
        <td>${esc(run.installation_name || run.installation_id)}<small>${esc(run.origin)}</small></td>
        <td>${badge(run.status)}${run.waiting_for ? `<small>等待 ${esc(run.waiting_for)}</small>` : ""}</td>
        <td>${badge(run.completeness)}${run.missing_sequences?.length ? `<small class="error-text">缺序号 ${run.missing_sequences.slice(0, 12).join(",")}</small>` : ""}</td>
        <td>${(run.used_skills || []).map(s => `<span class="pill">${esc(s.name || s.skill_id)} v${esc(s.version ?? "?")}</span>`).join(" ") || `<small>未知</small>`}</td>
        <td>${run.feedback_ids?.length || 0} 条</td>
        <td><button data-action="run" data-id="${esc(run.id)}">查看 Trace</button></td></tr>`).join("") || `<tr><td colspan="7" class="empty">尚无运行记录。接入组件上报任务后会出现在这里。</td></tr>`}
      </tbody></table></div>`;
}
function validationBlock(v) {
  if (!v || !v.checked_at) return `<small>尚未验证</small>`;
  return `<div class="v2-facts">
    <div><strong>格式/来源/行为</strong><span class="pill">${v.format_ok ? "格式通过" : "格式失败"}</span> <span class="pill">${v.sources_ok ? "来源通过" : "来源失败"}</span> <span class="pill">${v.behavior_ok ? "行为通过" : "行为未通过"}</span></div>
    <div><strong>基线与依赖</strong>${v.baseline_missing ? `<span class="status waiting">缺少独立典型案例基线</span>` : ""}${v.dependency_change ? `<span class="status waiting">依赖变化</span>` : ""}${v.permission_change ? `<span class="status waiting">权限变化</span>` : ""}${!v.baseline_missing && !v.dependency_change && !v.permission_change ? `<span class="status completed">无阻断项</span>` : ""}</div>
    <div><strong>问题案例</strong>${(v.problem_cases || []).map(c => `<span class="pill">${c.passed ? "通过" : "未通过"} · ${esc(c.case_id)}</span>`).join(" ") || `<small>无</small>`}</div>
    <div><strong>独立典型案例</strong>${(v.typical_cases || []).map(c => `<span class="pill">${c.passed ? "通过" : "未通过"} · ${esc(c.source_run_id)}</span>`).join(" ") || `<small>无</small>`}</div>
    <div><strong>隔离验证</strong><small>隔离=${v.isolated ? "是" : "否"} · 生产重放=${v.production_replay ? "是" : "否"}</small></div>
    ${(v.errors || []).length ? `<div><strong>验证说明</strong>${v.errors.map(e => `<small class="error-text">${esc(e)}</small>`).join("")}</div>` : ""}
  </div>`;
}
function candidateCard(c) {
  const decision = c.publication_decision || {};
  const canPublish = ["awaiting_review", "validation_failed", "draft"].includes(c.status);
  return `<section class="v2-card">
    <div class="editor-head"><div><h2>${esc(c.skill_name || c.skill_id)} ${badge(c.status)}</h2>
      <small>基础版本 v${c.base_version} · ${esc(c.category)} · 来源运行 ${c.source_run_ids.length} · 反馈 ${c.source_feedback_ids.length}</small></div>
      <div class="toolbar tight">
        <button data-action="candidate-verify" data-id="${esc(c.id)}">重新验证</button>
        ${c.status === "needs_remerge" ? `<button data-action="candidate-remerge" data-id="${esc(c.id)}">重新合并</button>` : ""}
        ${canPublish ? `<button class="primary" data-action="candidate-publish" data-id="${esc(c.id)}">发布</button>` : ""}
        ${!["published", "rejected"].includes(c.status) ? `<button class="danger" data-action="candidate-reject" data-id="${esc(c.id)}">拒绝</button>` : ""}
      </div></div>
    <p>${esc(c.reason)}</p>
    <div class="v2-facts"><div><strong>适用条件</strong><small>${esc(c.applicability || "未说明")}</small></div>
      <div><strong>预期收益</strong><small>${esc(c.expected_benefit || "未说明")}</small></div>
      <div><strong>来源证据</strong><small>运行 ${esc(c.source_run_ids.join("、") || "无")}</small><small>事件 ${esc(c.source_event_ids.slice(0, 6).join("、") || "无")}</small></div>
      <div><strong>未发布/发布原因</strong><small>${esc(decision.reason || "待处理")}${decision.auto_published ? " · 自动发布" : ""}${decision.manual_publish ? " · 人工发布" : ""}</small></div></div>
    ${validationBlock(c.validation)}
    <details open><summary>候选差异</summary><pre class="diff">${esc(c.diff || "无差异")}</pre></details>
    ${c.merge_notes?.length ? `<details><summary>合并记录</summary>${c.merge_notes.map(n => `<p class="muted">${esc(n)}</p>`).join("")}</details>` : ""}
  </section>`;
}
function learningPage() {
  return `${v2Header("learning")}
    <div class="v2-stack">
      <section class="v2-card"><h2>学习任务</h2>
        <table class="v2-table"><thead><tr><th>触发</th><th>Skill</th><th>基础版本</th><th>状态</th><th>结果</th><th>诊断</th><th>原因</th></tr></thead><tbody>
        ${state.learningJobs.map(job => `<tr><td>${esc(job.trigger_kind)}<small>${esc(job.id)}</small></td><td>${esc(job.skill_id)}</td><td>v${job.base_version}</td>
          <td>${badge(job.status)}</td><td>${job.outcome ? badge(job.outcome) : "-"}</td><td>${job.diagnosis ? badge(job.diagnosis) : "-"}</td>
          <td>${esc(job.reason || job.error || "")}</td></tr>`).join("") || `<tr><td colspan="7" class="empty">尚无学习任务。执行终态回执或用户纠正会触发轻量筛选。</td></tr>`}
        </tbody></table></section>
      ${state.candidates.map(candidateCard).join("") || `<p class="empty">尚无候选。学习任务生成修订后会显示证据、差异与验证结果。</p>`}
    </div>`;
}
function releasesPage() {
  const skills = state.inventory.skills;
  const data = state.releaseData;
  if (!skills.length) return `${v2Header("releases")}<p class="empty">还没有 Skill。先到 Skill 方法库注册。</p>`;
  if (!state.selectedSkill) state.selectedSkill = skills[0].id;
  const skill = skills.find(s => s.id === state.selectedSkill) || skills[0];
  const st = data?.state || { publication_policy: "review", paused: false, current_release_id: null };
  return `${v2Header("releases")}
    <div class="v2-stack">
      <section class="v2-card"><div class="editor-head"><div><h2>${esc(skill.data.name)}</h2><small>当前正式版：${esc(st.current_release_id || "尚无")} · ${st.paused ? "已暂停发布与分发" : "运行中"}</small></div>
        <div class="toolbar tight">${skills.map(s => `<button class="${s.id === skill.id ? "primary" : ""}" data-action="select-skill" data-id="${esc(s.id)}">${esc(s.data.name)}</button>`).join("")}</div></div>
        <form id="skill-policy-form" class="inline-form" data-skill="${esc(skill.id)}" data-revision="${st.revision}">
          <label>发布策略<select name="publication_policy"><option value="review" ${st.publication_policy === "review" ? "selected" : ""}>人工审核后发布</option><option value="auto_validated" ${st.publication_policy === "auto_validated" ? "selected" : ""}>验证通过自动发布</option></select></label>
          <button type="submit">保存策略</button>
          <button type="button" data-action="skill-pause" data-skill="${esc(skill.id)}" data-paused="${st.paused ? "false" : "true"}" data-revision="${st.revision}">${st.paused ? "恢复发布与分发" : "暂停发布与分发"}</button>
        </form>
      </section>
      ${(data?.releases || []).slice().reverse().map(release => `<section class="v2-card">
        <div class="editor-head"><div><h2>v${release.version} ${release.is_current ? `<span class="status completed">当前正式版</span>` : ""}</h2>
          <small>${esc(release.origin)} · ${esc(release.created_at)} · 整包 ${esc(release.package_hash.slice(0, 12))}…</small></div>
          ${!release.is_current ? `<button data-action="rollback" data-skill="${esc(skill.id)}" data-release="${esc(release.id)}">恢复此版本</button>` : ""}</div>
        <p>${esc(release.reason || "无说明")}</p>
        <div class="v2-facts"><div><strong>基础版本</strong><small>${esc(release.base_release_id || "-")}</small></div>
          <div><strong>恢复来源</strong><small>${esc(release.restored_from_release_id || "-")}</small></div>
          <div><strong>来源运行</strong><small>${esc((release.source_run_ids || []).join("、") || "-")}</small></div>
          <div><strong>发布策略</strong><small>${esc(release.publication_policy)}</small></div></div>
        ${release.diff_from_previous ? `<details><summary>相对上一版本的差异</summary><pre class="diff">${esc(release.diff_from_previous)}</pre></details>` : `<small>初始版本或内容相同</small>`}
      </section>`).join("") || `<p class="empty">尚无发布记录。</p>`}
      ${state.evaluationData ? `<section class="v2-card"><h2>效果评估</h2>
        <p class="muted">${esc(state.evaluationData.note || "")} 排除提炼来源运行 ${state.evaluationData.excluded_source_runs} 条。</p>
        <table class="v2-table"><thead><tr><th>版本</th><th>未参与提炼运行</th><th>业务成功率</th><th>人工纠正</th><th>错误复用率</th><th>执行成本</th><th>学习/验证成本</th></tr></thead><tbody>
        ${(state.evaluationData.releases || []).map(item => `<tr><td>v${item.version}</td><td>${item.evaluated_runs}（来源排除 ${item.source_runs_excluded}）</td>
          <td>${item.business_success_rate === null ? "-" : `${Math.round(item.business_success_rate * 100)}%`}</td><td>${item.human_corrections}</td>
          <td>${Math.round((item.error_reuse_rate || 0) * 100)}%</td>
          <td>${item.execution_cost.model_calls} 次模型 / ${item.execution_cost.tool_calls} 次工具 / ${item.execution_cost.input_tokens + item.execution_cost.output_tokens} tokens</td>
          <td>${item.learning_cost.jobs} 个学习任务 / ${item.learning_cost.validation_runs} 次验证</td></tr>`).join("") || `<tr><td colspan="7" class="empty">尚无未参与提炼的评估运行。</td></tr>`}
        </tbody></table></section>` : ""}
    </div>`;
}
function deliveriesPage() {
  return `${v2Header("deliveries")}
    <div class="v2-stack">
      <section class="v2-card"><h2>安装者与版本状态</h2>
        <table class="v2-table"><thead><tr><th>接入实例</th><th>Skill</th><th>更新策略</th><th>目标</th><th>已安装</th><th>最后实际使用</th><th>同步状态</th><th>可用更新</th></tr></thead><tbody>
        ${state.bindings.map(b => `<tr><td>${esc(b.installation_name || b.installation_id)}<small>${esc(labels[b.installation_state] || b.installation_state || "")}${b.installation_last_seen_at ? ` · ${esc(b.installation_last_seen_at)}` : ""}</small></td><td>${esc(b.skill_name || b.skill_id)}${b.authorized ? "" : ` <span class="status failed">未授权</span>`}</td>
          <td>${b.update_policy === "fixed" ? "固定版本" : "跟随更新"}</td><td>${b.target_version ?? "-"}</td><td>${b.installed_version ?? "-"}</td>
          <td>${b.last_used_version ?? "未知"}${b.last_used_at ? `<small>${esc(b.last_used_at)}</small>` : ""}</td>
          <td>${badge(b.sync_status)}${b.error ? `<small class="error-text">${esc(b.error)}</small>` : ""}</td>
          <td>${b.available_version ? `v${b.available_version}（仅通知）` : "-"}</td></tr>`).join("") || `<tr><td colspan="8" class="empty">尚无安装关系。</td></tr>`}
        </tbody></table></section>
      <section class="v2-card"><h2>分发任务</h2>
        <table class="v2-table"><thead><tr><th>实例</th><th>Skill</th><th>版本</th><th>动作</th><th>状态</th><th>尝试</th><th>时间</th><th></th></tr></thead><tbody>
        ${state.deliveries.map(d => `<tr><td>${esc(d.installation_name || d.installation_id)}</td><td>${esc(d.skill_name || d.skill_id)}</td><td>v${d.release_version}</td>
          <td>${d.action === "notify" ? "更新通知" : "安装"}</td><td>${badge(d.status)}${d.error ? `<small class="error-text">${esc(d.error)}</small>` : ""}</td><td>${d.attempts}</td>
          <td><small>下载 ${esc(d.downloaded_at || "-")}</small><small>安装 ${esc(d.installed_at || "-")}</small></td>
          <td>${["failed", "conflict"].includes(d.status) ? `<button data-action="retry-delivery" data-id="${esc(d.id)}">重试</button>` : ""}</td></tr>`).join("") || `<tr><td colspan="8" class="empty">尚无分发任务。</td></tr>`}
        </tbody></table></section>
    </div>`;
}
function v2Management(key) {
  if (key === "installations") return installationsPage();
  if (key === "traces") return tracesPage();
  if (key === "learning") return learningPage();
  if (key === "releases") return releasesPage();
  return deliveriesPage();
}
function preview() {
  const form = $("#agent-form"), target = $("#capability-preview");
  if (!form || !target) return;
  const selected = [...form.querySelectorAll('input[type="checkbox"]:checked')];
  const skills = selected.filter(x => x.name === "skills").length;
  const tools = selected.filter(x => x.name === "tools" || x.name.startsWith("mcp:")).length;
  const delegates = selected.filter(x => x.name === "delegates").length;
  const keys = elements => new Set(elements.filter(item => item.name !== "personal").map(item => `${item.name}:${item.value}`));
  const now = keys(selected);
  const previous = selectedAsset()?.data || { skills: [], tools: [], delegates: [], mcp: {} };
  const before = new Set([
    ...previous.skills.map(id => `skills:${id}`), ...previous.tools.map(name => `tools:${name}`),
    ...previous.delegates.map(id => `delegates:${id}`),
    ...Object.entries(previous.mcp).flatMap(([id, names]) => names.map(name => `mcp:${id}:${name}`)),
  ]);
  const names = new Map([...form.querySelectorAll('input[type="checkbox"]')].map(item => [`${item.name}:${item.value}`, item.closest('label').querySelector('span').firstChild.textContent]));
  const added = [...now].filter(key => !before.has(key)).map(key => names.get(key) || key);
  const removed = [...before].filter(key => !now.has(key)).map(key => names.get(key) || key);
  target.innerHTML = `<strong>当前能力范围</strong>${skills} 个 Skill，${tools} 个工具，可派单给 ${delegates} 位员工。未选中的能力不会出现在该 Agent 的目录中。
    ${added.length ? `<div>将新增：${esc(added.join('、'))}</div>` : ''}${removed.length ? `<div>将移除：${esc(removed.join('、'))}</div>` : ''}`;
}
function updateSendButton() {
  const button = $("#message-form button[type=submit]");
  if (!button) return;
  button.disabled = state.sending || !state.message.trim();
  button.textContent = state.sending ? "正在发送" : "发送需求";
}
function render() {
  const messages = $("#messages");
  const follow = !messages || messages.scrollHeight - messages.scrollTop - messages.clientHeight < 4;
  const previousScroll = messages?.scrollTop;
  const taskScroll = $(".task-list")?.scrollTop;
  const typing = document.activeElement?.id === "message";
  const selection = typing ? [$("#message").selectionStart, $("#message").selectionEnd] : null;
  $("#app").innerHTML = shell(section() === "workbench" ? workbench() : management());
  preview();
  updateSendButton();
  const nextMessages = $("#messages");
  if (nextMessages) nextMessages.scrollTop = follow ? nextMessages.scrollHeight : previousScroll;
  if (taskScroll && $(".task-list")) $(".task-list").scrollTop = taskScroll;
  if (typing && $("#message")) {
    $("#message").focus({ preventScroll: true });
    $("#message").setSelectionRange(...selection);
  }
}
async function refresh({ inventory = false, learning = false } = {}) {
  const wantInventory = inventory || isV2();
  const wantLearning = learning || isV2();
  const requests = [api("/tasks"), wantInventory ? api("/inventory?bootstrap=0") : Promise.resolve(null)];
  if (wantLearning) {
    requests.push(
      api("/installations"), api("/runs"), api("/learning/jobs"), api("/candidates"),
      api("/bindings"), api("/deliveries"),
    );
  }
  const results = await Promise.all(requests);
  const tasksChanged = JSON.stringify(state.tasks) !== JSON.stringify(results[0].tasks);
  const inventoryChanged = results[1] && JSON.stringify(state.inventory) !== JSON.stringify(results[1]);
  state.tasks = results[0].tasks;
  if (results[1]) state.inventory = results[1];
  let learningChanged = false;
  if (wantLearning) {
    const [, , installations, runs, jobs, candidates, bindings, deliveries] = results;
    const snapshot = JSON.stringify([
      installations.installations, runs.runs, jobs.jobs, candidates.candidates,
      bindings.bindings, deliveries.deliveries,
    ]);
    learningChanged = snapshot !== state.learningSnapshot;
    state.learningSnapshot = snapshot;
    state.installations = installations.installations;
    state.runs = runs.runs;
    state.learningJobs = jobs.jobs;
    state.candidates = candidates.candidates;
    state.bindings = bindings.bindings;
    state.deliveries = deliveries.deliveries;
    if (section() === "releases" && state.inventory.skills.length) {
      if (!state.selectedSkill || !state.inventory.skills.some(s => s.id === state.selectedSkill)) {
        state.selectedSkill = state.inventory.skills[0].id;
      }
      const [releaseData, evaluationData] = await Promise.all([
        api(`/skills/${encodeURIComponent(state.selectedSkill)}/releases`),
        api(`/skills/${encodeURIComponent(state.selectedSkill)}/evaluation`),
      ]);
      const releaseSnapshot = JSON.stringify([releaseData, evaluationData]);
      if (releaseSnapshot !== JSON.stringify([state.releaseData, state.evaluationData])) learningChanged = true;
      state.releaseData = releaseData;
      state.evaluationData = evaluationData;
    }
  }
  const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "") && isV2();
  const hasSelectedFile = [...document.querySelectorAll('input[type="file"]')].some(input => input.files?.length);
  if (section() === "workbench") {
    if (tasksChanged || inventoryChanged) render();
  } else if (!state.dirty && !typing && !hasSelectedFile && (inventoryChanged || tasksChanged || learningChanged)) {
    render();
  }
}
async function saved(asset, message) {
  state.selected = asset.id;
  state.creating = false;
  state.dirty = false;
  await refresh({ inventory: true, learning: isV2() });
  render();
  notice(message);
}
async function showTask(id) {
  const job = await api(`/tasks/${encodeURIComponent(id)}`);
  const dialog = $("#task-dialog");
  const pending = !["completed", "cancelled", "failed"].includes(job.status);
  const canResumeExternal = Boolean(job.resume_external_available);
  dialog.innerHTML = `<div class="dialog-head"><div><h2>${esc(job.agent_name)}</h2>${jobBadge(job)}</div><button data-action="close-task" aria-label="关闭任务详情">关闭</button></div>
    <p style="margin-top:18px">${esc(job.text)}</p><small>尝试 ${job.attempt} · 配置版本 ${job.agent_revision}</small>
    ${job.progress ? `<p class="muted">最近进度：${esc(job.progress.message)} · ${esc(job.progress.updated_at)}</p>` : ""}
    ${job.artifact?.status === "partial" ? `<div class="preview"><strong>这是部分结果</strong>任务未能完成全部汇总/执行流程，但下面保留了已产出的内容和未解决项。</div>` : ""}
    ${job.error ? `<div class="banner">${esc(job.error)}</div>` : ""}
    ${job.artifact?.unresolved?.length ? `<p class="muted">未解决：${esc(job.artifact.unresolved.join("；"))}</p>` : ""}
    <div class="result">${esc(job.artifact?.summary || job.output || "结果将在这里保留。")}</div>
    ${job.checkpoints?.length ? `<details><summary>阶段检查点 ${job.checkpoints.length} 条</summary>${job.checkpoints.slice(-12).map(c => `<div class="history-item"><small>#${c.sequence} · 尝试 ${c.attempt} · ${esc(c.phase)} · ${esc(c.created_at)}</small><p>${esc(c.message)}</p></div>`).join("")}</details>` : ""}
    ${job.permission_request ? `<div class="interaction"><h3>需要你授权</h3><p>${esc(job.permission_request.reason)}</p><a href="${esc(job.permission_request.url)}" data-nav>前往员工配置</a><div class="toolbar"><button class="primary" data-action="resume" data-id="${esc(job.id)}">已处理，重新检查并继续</button></div></div>` : ""}
    ${job.interactions.map(item => `<form class="interaction" data-reply="${esc(job.id)}" data-interaction="${esc(item.id)}"><h3>${item.kind === "question" ? "员工需要补充信息" : "操作需要你的确认"}</h3>
      <p>${esc(item.question || item.call?.action?.name || "确认本次操作")}</p>
      ${item.kind === "question" ? `<textarea name="answer" required placeholder="输入你的回复"></textarea><div class="toolbar"><button class="primary" name="decision" value="answer">回复并继续</button></div>` : `<pre>${esc(JSON.stringify(item.call?.action?.arguments || {}, null, 2))}</pre><div class="toolbar"><button class="primary" name="decision" value="allow_once">允许本次</button><button name="decision" value="deny">拒绝</button></div>`}</form>`).join("")}
    ${job.usage ? `<p class="muted" style="margin-top:20px">本轮模型调用 ${job.usage.model_calls} 次，工具调用 ${job.usage.tool_calls} 次。</p>` : ""}
    <details><summary>查看执行记录</summary>${job.history.map(item => `<div class="history-item"><small>${esc(item.kind)} ${esc(item.action?.name || "")}</small><pre>${esc(item.text || JSON.stringify(item.result || item.inputs || {}, null, 2))}</pre></div>`).join("")}</details>
    <div class="toolbar"><button data-action="task" data-id="${esc(job.id)}">刷新状态</button>${canResumeExternal ? `<button class="primary" data-action="resume-external" data-id="${esc(job.id)}">从上次会话继续</button>` : ""}${pending ? `<button class="danger" data-action="cancel" data-id="${esc(job.id)}">取消任务</button>` : ""}</div>`;
  if (!dialog.open) dialog.showModal();
}
async function showRun(id) {
  const run = await api(`/runs/${encodeURIComponent(id)}`);
  const dialog = $("#task-dialog");
  const skills = (run.used_skills || []).filter(s => s.skill_id);
  dialog.innerHTML = `<div class="dialog-head"><div><h2>${esc(run.goal || "运行详情")}</h2>${badge(run.status)} ${badge(run.completeness)}</div><button data-action="close-task" aria-label="关闭运行详情">关闭</button></div>
    <p style="margin-top:14px"><small>${esc(run.id)} · ${esc(run.origin)} · ${esc(run.installation_name || run.installation_id)} · ${esc(run.created_at)}</small></p>
    ${run.missing_sequences?.length ? `<div class="banner">缺少事件序号：${esc(run.missing_sequences.slice(0, 30).join(", "))}，记录尚未完整。</div>` : ""}
    ${run.unknown_tool_calls?.length ? `<div class="banner">有 ${run.unknown_tool_calls.length} 个工具调用缺少结果，保持结果未知，不能自动重试：${run.unknown_tool_calls.map(c => esc(c.tool_name)).join("、")}</div>` : ""}
    ${run.receipt ? `<div class="preview"><strong>终态回执 ${esc(labels[run.receipt.status] || run.receipt.status)}</strong><p>最后序号 ${run.receipt.last_sequence} · ${esc(run.receipt.occurred_at)}</p>${run.receipt.summary ? `<p>${esc(run.receipt.summary)}</p>` : ""}${run.receipt.reason ? `<p class="error-text">${esc(run.receipt.reason)}</p>` : ""}</div>` : `<p class="muted">尚未收到终态回执。</p>`}
    <div class="v2-facts"><div><strong>实际使用 Skill</strong>${(run.used_skills || []).map(s => `<span class="pill">${esc(s.name || s.skill_id)} ${s.release_id ? `v${esc(s.version)}` : "版本未知"} · ${esc(s.evidence || "")}</span>`).join(" ") || `<small>未知/未观察到</small>`}</div>
      <div><strong>获准安装清单</strong>${(run.approved_skills || []).map(s => `<span class="pill">${esc(s.name || s.skill_id)} ${s.installed_version ? `已装 v${s.installed_version}` : `目标 v${s.target_version ?? "?"}`}</span>`).join(" ") || `<small>无</small>`}</div>
      <div><strong>本地发现清单</strong>${(run.local_manifest || []).map(s => `<span class="pill">${esc(s.name || s.skill_id)} v${esc(s.version ?? "?")}</span>`).join(" ") || `<small>无</small>`}</div></div>
    <h3 style="margin-top:18px">用户反馈</h3>
    ${(run.feedback || []).map(f => `<div class="history-item"><small>${esc(f.verdict)} ${esc(f.category || "")} · ${esc(f.created_at)}</small><p>${esc(f.comment || "")}</p>${f.alternative ? `<p>替代方法：${esc(f.alternative)}</p>` : ""}</div>`).join("") || `<p class="muted">尚无反馈。可在记录封存后追加验收、退回或纠正。</p>`}
    ${run.sealed ? `<form id="feedback-form" data-run="${esc(run.id)}"><h3>追加反馈</h3>
      <div class="field-grid"><label>结论<select name="verdict"><option value="accepted">验收通过</option><option value="corrected">纠正方法</option><option value="rejected">退回</option></select></label>
      <label>分类<select name="category"><option value="">未指定</option><option value="method">方法问题</option><option value="transient">临时故障</option><option value="permission">权限问题</option><option value="preference">个人偏好</option><option value="other">其他</option></select></label></div>
      <label>说明<textarea name="comment" maxlength="4000" placeholder="说明哪里不符合预期、应如何修正…"></textarea></label>
      <label>已验证替代方法（可选）<input type="text" name="alternative" maxlength="4000" placeholder="如果存在已验证的替代做法，可写在这里"></label>
      ${skills.length ? `<label>关联 Skill<select name="skill_id"><option value="">全部实际使用 Skill</option>${skills.map(s => `<option value="${esc(s.skill_id)}">${esc(s.name || s.skill_id)}</option>`).join("")}</select></label>` : ""}
      <div class="toolbar"><button class="primary" type="submit">保存反馈并触发筛选</button></div></form>` : `<p class="muted">终态回执到达并封存后可追加反馈。</p>`}
    <details open><summary>事件（${run.events.length}）</summary>
      ${run.events.map(e => `<div class="history-item"><small>#${e.sequence} ${esc(e.kind)}${e.call_id ? ` · ${esc(e.call_id)}` : ""} · ${esc(e.occurred_at)}</small><pre>${esc(JSON.stringify(e.payload, null, 2))}</pre></div>`).join("")}
    </details>
    <div class="toolbar"><button data-action="run" data-id="${esc(run.id)}">刷新状态</button></div>`;
  if (!dialog.open) dialog.showModal();
}
function selectedSkillFromDom() { return state.selectedSkill; }

document.addEventListener("keydown", event => {
  if (event.target.id !== "message" || event.key !== "Enter" || event.defaultPrevented ||
      event.isComposing || event.keyCode === 229 || event.shiftKey || event.ctrlKey ||
      event.altKey || event.metaKey) return;
  event.preventDefault();
  if (!event.repeat && event.target.value.trim()) event.target.form.requestSubmit();
});
document.addEventListener("input", event => {
  if (event.target.id === "message") {
    state.message = event.target.value;
    updateSendButton();
  } else if (event.target.closest(".editor")) { state.dirty = true; preview(); }
});
document.addEventListener("change", event => {
  if (!event.target.matches('#installation-form select[name="agent_id"]')) return;
  const form = event.target.closest("form");
  form.querySelectorAll("[data-new-agent-only]").forEach(node => { node.hidden = Boolean(event.target.value); });
});
document.addEventListener("click", async event => {
  const link = event.target.closest("[data-nav]");
  if (link) {
    event.preventDefault();
    if ($("#task-dialog").open) $("#task-dialog").close();
    navigate(link.getAttribute("href"));
    return;
  }
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const { action, id } = button.dataset;
  try {
    if (action === "credentials") { $("#auth-dialog").showModal(); return; }
    if (action === "suggest") { state.message = button.dataset.text; render(); $("#message").focus(); return; }
    if (action === "close-task") { $("#task-dialog").close(); return; }
    if (action === "new" || action === "select") {
      if (state.dirty && !confirm("配置尚未保存，确定切换吗？")) return;
      state.selected = id || null; state.creating = action === "new"; state.dirty = false; render(); return;
    }
    if (action === "task") { await showTask(id); return; }
    if (action === "run") { await showRun(id); return; }
    if (action === "open-installations") { navigate("/manage/installations"); return; }
    button.disabled = true;
    if (action === "enable-team") {
      button.textContent = "正在启用…";
      await api("/team/enable", { method: "POST" });
      await refresh({ inventory: true, learning: isV2() }); render();
      notice("个人助理团队已启用，可在「Agent 团队」配置员工和派单");
    } else if (action === "toggle") {
      const asset = selectedAsset();
      if (asset.enabled && !confirm("停用后，后续任务和操作将无法使用这项能力。确定停用吗？")) return;
      const kind = { agents: "agent", skills: "skill", mcp: "mcp" }[section()];
      await api(`/assets/${kind}/${id}/enabled`, { method: "PUT", body: JSON.stringify({ revision: asset.revision, enabled: !asset.enabled }) });
      state.dirty = false; await refresh({ inventory: true }); notice("配置已更新");
    } else if (action === "delete-agent") {
      const asset = selectedAsset();
      if (!asset) return;
      if (!confirm(`确定删除 Agent「${asset.data.name}」吗？\n\n删除后不可恢复；绑定到它的接入实例和 Skill 安装关系也会移除，历史任务记录保留。`)) return;
      await api(`/agents/${id}?revision=${asset.revision}`, { method: "DELETE" });
      state.selected = null; state.creating = false; state.dirty = false;
      await refresh({ inventory: true, learning: true }); render(); notice("Agent 已删除");
    } else if (action === "test-mcp") {
      if (state.dirty) { notice("请先保存连接配置，再测试。", true); return; }
      button.textContent = "正在连接…";
      const asset = await api(`/mcp/${id}/test`, { method: "POST" });
      await saved(asset, asset.data.status === "ready" ? "连接成功，请确认工具权限" : asset.data.error);
    } else if (action === "cancel") {
      await api(`/tasks/${id}/cancel`, { method: "POST" }); await refresh(); await showTask(id);
  } else if (action === "resume") {
    await api(`/tasks/${id}/resume`, { method: "POST" }); await refresh(); await showTask(id);
  } else if (action === "resume-external") {
    await api(`/tasks/${id}/resume-external`, { method: "POST" });
    await refresh({ inventory: true, learning: true }); await showTask(id);
    } else if (action === "refresh-learning") {
      await refresh({ inventory: true, learning: true }); render();
    } else if (action === "worker-command") {
      const result = await api(`/installations/${id}/worker-command`, { method: "POST" });
      state.workerCommand = { installationId: id, ...result };
      render(); notice("已生成启动 Worker 命令");
    } else if (action === "installation-toggle") {
      await send(`/installations/${id}/enabled`, { enabled: button.dataset.enabled === "true" }, "PUT");
      await refresh({ inventory: true, learning: true }); render(); notice("接入实例状态已更新");
    } else if (action === "delete-installation") {
      const installation = state.installations.find(item => item.id === id);
      if (!installation) return;
      if (!confirm(`确定删除接入实例「${installation.name}」吗？\n\n删除后实例 Token 和 Skill 安装关系会失效，目标机器需要重新接入；历史任务和 Trace 保留。`)) return;
      await api(`/installations/${id}`, { method: "DELETE" });
      await refresh({ inventory: true, learning: true }); render(); notice("接入实例已删除");
    } else if (action === "delete-binding") {
      const installation = state.installations.find(item => item.id === button.dataset.installation);
      const agent = state.inventory.agents.find(item => item.id === installation?.agent_id);
      if (!installation || !agent) { notice("找不到这个接入实例绑定的 Agent，请刷新后重试", true); return; }
      const shared = state.installations.filter(item => item.agent_id === agent.id).length;
      const prefix = shared > 1 ? "这个 Agent 还被其他接入实例共用，移除会同时影响它们。" : "";
      if (!confirm(`${prefix}移除授权后实例将停止使用并清理这个 Skill，确定移除吗？`)) return;
      const skills = (agent.data.skills || []).filter(skillId => skillId !== button.dataset.skill);
      await api(`/installations/${installation.id}/skills`, {
        method: "PUT", body: JSON.stringify({ agent_revision: agent.revision, skills }),
      });
      await refresh({ inventory: true, learning: true }); render(); notice("Skill 授权与安装关系已移除");
    } else if (action === "select-skill") {
      state.selectedSkill = id; await refresh({ inventory: true, learning: true }); render();
    } else if (action === "skill-pause") {
      await send(`/skills/${encodeURIComponent(button.dataset.skill)}/policy`, {
        paused: button.dataset.paused === "true", revision: Number(button.dataset.revision),
      }, "PUT");
      await refresh({ inventory: true, learning: true }); render(); notice("发布与分发状态已更新");
    } else if (action === "rollback") {
      const reason = prompt("请输入恢复旧内容的原因", "恢复已验证的稳定版本");
      if (!reason) return;
      await send(`/skills/${encodeURIComponent(button.dataset.skill)}/rollback`, { release_id: button.dataset.release, reason });
      await refresh({ inventory: true, learning: true }); render(); notice("已创建恢复发布记录");
    } else if (action === "retry-delivery") {
      await api(`/deliveries/${id}/retry`, { method: "POST" });
      await refresh({ inventory: true, learning: true }); render(); notice("分发任务已重新排队");
    } else if (action === "candidate-verify") {
      await api(`/candidates/${id}/verify`, { method: "POST" });
      await refresh({ inventory: true, learning: true }); render(); notice("候选已重新验证");
    } else if (action === "candidate-remerge") {
      await api(`/candidates/${id}/remerge`, { method: "POST" });
      await refresh({ inventory: true, learning: true }); render(); notice("候选已基于当前版本重新合并");
    } else if (action === "candidate-publish") {
      if (!confirm("确认发布这个候选版本吗？")) return;
      const result = await send(`/candidates/${id}/publish`, { user_verified: true });
      await refresh({ inventory: true, learning: true }); render();
      notice(result.status === "published" ? "候选已发布并创建分发任务" : `候选未发布：${result.publication_decision?.reason || result.status}`);
    } else if (action === "candidate-reject") {
      const reason = prompt("请输入拒绝原因", "不符合当前方法范围");
      if (!reason) return;
      await send(`/candidates/${id}/reject`, { reason });
      await refresh({ inventory: true, learning: true }); render(); notice("候选已拒绝");
    }
  } catch (error) { notice(error.message, true); }
  finally { button.disabled = false; }
});

document.addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.target, data = new FormData(form), button = event.submitter;
  if (form.id === "message-form" && (state.sending || !data.get("text").trim())) return;
  if (button) button.disabled = true;
  try {
    if (form.id === "auth-form") {
      sessionStorage.setItem("orbit-access", data.get("token"));
      await connect(); $("#auth-dialog").close(); form.reset(); return;
    }
    if (form.id === "message-form") {
      const text = data.get("text");
      state.sending = true;
      updateSendButton();
      await send("/messages", { text, request_id: requestId() });
      // 发送途中可能已开始录入下一条，且事件流可能先于请求返回刷新页面。
      if (state.message === text) {
        state.message = "";
        if ($("#message")) $("#message").value = "";
      }
      await refresh();
      if ($("#messages")) $("#messages").scrollTop = $("#messages").scrollHeight;
      return;
    }
    if (form.dataset.reply) {
      await send(`/tasks/${form.dataset.reply}/reply`, {
        interaction_id: form.dataset.interaction, request_id: requestId(),
        decision: button.value, answer: data.get("answer") || null,
      });
      await showTask(form.dataset.reply); await refresh(); return;
    }
    if (form.id === "installation-form") {
      const payload = { name: data.get("name"), engine: data.get("engine") };
      const existingAgent = data.get("agent_id");
      const workdir = (data.get("workdir") || "").trim();
      if (workdir) payload.workdir = workdir;
      if (existingAgent) payload.agent_id = existingAgent;
      else {
        payload.skills = data.getAll("skills");
        const description = (data.get("description") || "").trim();
        const instructions = (data.get("instructions") || "").trim();
        if (description) payload.description = description;
        if (instructions) payload.instructions = instructions;
      }
      const result = await send("/installations", payload);
      state.lastInstallation = result;
      await refresh({ inventory: true, learning: true }); render(); notice("已创建 Agent 和接入实例，请在目标机器运行接入命令");
      return;
    }
    if (form.dataset.installationSkills !== undefined) {
      await api(`/installations/${form.dataset.installationSkills}/skills`, {
        method: "PUT",
        body: JSON.stringify({
          agent_revision: Number(form.dataset.agentRevision),
          skills: data.getAll("skill"),
          workdir: (data.get("workdir") || "").trim(),
          web_access: data.has("web_access"),
        }),
      });
      await refresh({ inventory: true, learning: true }); render(); notice("实例配置已保存");
      return;
    }
    if (form.dataset.bindingCreate !== undefined) {
      await send(`/installations/${form.dataset.installation}/skills`, {
        skill_id: data.get("skill_id"), update_policy: data.get("update_policy"),
      });
      await refresh({ inventory: true, learning: true }); render(); notice("Skill 已绑定到实例");
      return;
    }
    if (form.dataset.bindingPolicy !== undefined) {
      await send(`/bindings/${form.dataset.id}`, {
        revision: Number(form.dataset.revision), update_policy: data.get("update_policy"),
      }, "PUT");
      await refresh({ inventory: true, learning: true }); render(); notice("更新策略已保存");
      return;
    }
    if (form.id === "skill-policy-form") {
      await send(`/skills/${encodeURIComponent(form.dataset.skill)}/policy`, {
        publication_policy: data.get("publication_policy"), revision: Number(form.dataset.revision),
      }, "PUT");
      await refresh({ inventory: true, learning: true }); render(); notice("发布策略已保存");
      return;
    }
    if (form.id === "feedback-form") {
      await send(`/runs/${encodeURIComponent(form.dataset.run)}/feedback`, {
        verdict: data.get("verdict"), category: data.get("category") || null,
        comment: data.get("comment") || "", alternative: data.get("alternative") || null,
        skill_id: data.get("skill_id") || null,
      });
      await refresh({ inventory: true, learning: true });
      await showRun(form.dataset.run); notice("反馈已保存，进入学习筛选");
      return;
    }
    const asset = selectedAsset();
    if (form.id === "agent-form") {
      const mcp = {};
      for (const [key, value] of data.entries()) if (key.startsWith("mcp:")) (mcp[key.slice(4)] ||= []).push(value);
      const payload = {
        name: data.get("name"), description: data.get("description"), instructions: data.get("instructions"),
        personal: data.has("personal"), skills: data.getAll("skills"), tools: data.getAll("tools"),
        delegates: data.getAll("delegates"), mcp, approvals: data.get("approvals"), revision: asset?.revision || null,
      };
      if (asset) payload.limits = asset.data.limits;
      await saved(await send(asset ? `/agents/${asset.id}` : "/agents", payload, asset ? "PUT" : "POST"), "Agent 配置已保存");
    } else if (form.id === "skill-upload-form") {
      const input = form.querySelector('input[type="file"]');
      const files = Array.from(input?.files || []).map(file => ({
        file, relative: (file.webkitRelativePath || file.name).replace(/\\/g, "/"),
      })).filter(({ relative }) => {
        const parts = relative.split("/");
        return !parts.some(part => [".git", "node_modules", "__pycache__", "__MACOSX"].includes(part))
          && !relative.endsWith("/.DS_Store") && relative !== ".DS_Store";
      });
      if (!files.length) { notice("请选择包含 SKILL.md 的 Skill 文件夹", true); return; }
      const stripRoot = files.every(({ relative }) => relative.includes("/"))
        && new Set(files.map(({ relative }) => relative.split("/")[0])).size === 1;
      const normalized = files.map(({ relative }) => stripRoot ? relative.split("/").slice(1).join("/") : relative);
      if (!normalized.includes("SKILL.md")) {
        notice("所选文件夹根目录必须包含 SKILL.md", true);
        return;
      }
      if (files.length > 128 || files.reduce((sum, { file }) => sum + file.size, 0) > 4 * 1024 * 1024) {
        notice("Skill 文件夹最多 128 个文件且不超过 4 MiB", true);
        return;
      }
      const formData = new FormData();
      for (const { file, relative } of files) formData.append("files", file, relative);
      const submit = form.querySelector('button[type="submit"]');
      if (submit) submit.textContent = "正在上传…";
      await saved(await upload("/skills/upload", formData), "Skill 已上传并注册，可在 Agent 配置中绑定");
    } else if (form.id === "skill-form") {
      await saved(await send(`/skills/${asset.id}`, { revision: asset.revision, content: data.get("content") }, "PUT"), "Skill 校验通过，新版本已保存");
    } else if (form.id === "mcp-form") {
      await saved(await send(asset ? `/mcp/${asset.id}` : "/mcp", {
        name: data.get("name"), url: data.get("url"), credential_env: data.get("credential_env") || null, revision: asset?.revision || null,
      }, asset ? "PUT" : "POST"), "连接已保存");
    } else if (form.id === "mcp-tools-form") {
      const permissions = Object.fromEntries([...form.querySelectorAll("[data-tool]")].map(select => [select.dataset.tool, select.value]));
      await saved(await send(`/mcp/${asset.id}/tools`, { revision: asset.revision, permissions }, "PUT"), "工具权限已确认，可到 Agent 页面分配");
    }
  } catch (error) { notice(error.message, true); }
  finally {
    if (form.id === "message-form") {
      state.sending = false;
      updateSendButton();
    } else if (button) button.disabled = false;
  }
});
window.addEventListener("popstate", () => { state.dirty = false; state.creating = false; state.selected = new URLSearchParams(location.search).get("edit"); render(); });

async function events() {
  state.eventController?.abort();
  const controller = new AbortController();
  state.eventController = controller;
  while (!controller.signal.aborted) {
    try {
      const response = await fetch(`/v1/personal/events?stream=true&after=${state.cursor}`, { headers: headers(), signal: controller.signal });
      if (!response.ok) throw new Error("事件连接中断");
      const reader = response.body.getReader(), decoder = new TextDecoder();
      let buffer = "";
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let boundary;
        let inventoryChanged = false, changed = false;
        while ((boundary = buffer.indexOf("\n\n")) >= 0) {
          const block = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 2);
          const line = block.split("\n").find(item => item.startsWith("data: "));
          if (!line) continue;
          const item = JSON.parse(line.slice(6));
          state.cursor = Math.max(state.cursor, item.cursor);
          changed = true; inventoryChanged ||= item.kind === "config_changed";
        }
        if (changed) await refresh({ inventory: inventoryChanged, learning: isV2() });
      }
    } catch (error) { if (controller.signal.aborted) return; }
    await new Promise(resolve => setTimeout(resolve, 2000));
  }
}
async function connect() {
  state.status = await api("/status");
  state.selected = new URLSearchParams(location.search).get("edit");
  state.dirty = false;
  await refresh({ inventory: true, learning: isV2() });
  render();
  state.connected = true;
  events();
}
connect().catch(error => {
  render();
  notice(error.message, true);
});
