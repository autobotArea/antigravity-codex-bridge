import { App, applyDocumentTheme, applyHostStyleVariables, type McpUiHostContext } from "@modelcontextprotocol/ext-apps";
import { z } from "zod";

const tabs = ["timeline", "prompt", "result", "diff", "logs"] as const;
type Tab = (typeof tabs)[number];
type Artifact = "prompt" | "last_message" | "events" | "stderr" | "job_dir";
type ToolOutput = { isError?: boolean; structuredContent?: unknown; content?: { type: string; text?: string }[] };
type RuntimeInfo = {
  model?: string | null; reasoning_effort?: string | null; task_type?: string | null;
};
type Job = RuntimeInfo & {
  job_id: string; status: string; mode: string; created_at: string; cwd_name: string;
  prompt_title: string; prompt_preview: string; event_count: number; elapsed_seconds: number;
};
type MonitorEvent = {
  index: number; type: string; item_type?: string; status?: string; command?: string;
  exit_code?: number; output_preview?: string; text?: string; error?: string;
  changes?: { path: string; kind: string }[]; usage?: Record<string, number>;
};
type Git = {
  is_git_repo: boolean; branch?: string; status_short?: string; diff_stat?: string; diff_patch?: string;
  diff_total_chars?: number; diff_truncated?: boolean; status_short_truncated?: boolean;
  diff_stat_truncated?: boolean; error?: string;
};
type ActiveJob = {
  meta: RuntimeInfo & {
    job_id: string; status: string; mode: string; sandbox: string; cwd: string; codex_session_id?: string; exit_code?: number | null;
    model_source?: string | null; reasoning_effort_source?: string | null; models_cache_fetched_at?: string | null;
  };
  elapsed_seconds: number; event_count: number; usage?: Record<string, number> | null;
  artifacts: Partial<Record<Artifact, string>>;
  events: MonitorEvent[]; prompt: string; last_message: string; stderr_tail?: string; git?: Git | null;
  prompt_total_chars?: number; prompt_truncated?: boolean; last_message_total_chars?: number; last_message_truncated?: boolean;
};
type InitialSummary = Omit<ActiveJob, "events" | "prompt" | "last_message"> & {
  recent_events: MonitorEvent[]; prompt_preview: string; last_message_preview: string;
};
type Snapshot = {
  server_time: string; selected_job_id: string | null; jobs: Job[];
  active_job?: ActiveJob | null; active_summary?: InitialSummary | null; initial_tab?: Tab;
};

function element<T extends HTMLElement = HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}
const ui = {
  connection: element("connection"), refresh: element<HTMLButtonElement>("refresh"),
  auto: element<HTMLButtonElement>("auto"), cancel: element<HTMLButtonElement>("cancel"),
  confirm: element("confirm"), confirmCancel: element<HTMLButtonElement>("confirm-cancel"),
  dismiss: element<HTMLButtonElement>("dismiss-cancel"), filter: element<HTMLSelectElement>("status-filter"),
  select: element<HTMLSelectElement>("job-select"), queue: element("job-list"), count: element("queue-count"),
  header: element("job-header"), title: element("job-title"), status: element("job-status"), id: element("job-id"),
  runtime: element("job-runtime"),
  tabs: element("tabs"), panel: element("tabpanel"), toast: element("toast"),
  manual: element<HTMLDialogElement>("manual-copy"), copyText: element<HTMLTextAreaElement>("copy-text"),
};
const app = new App({ name: "Codex 监控", version: "1.2.0" }, {}, { autoResize: false });
const hostStyles = { applyDocumentTheme, applyHostStyleVariables };
const statusNames: Record<string, string> = { running: "运行中", completed: "已完成", failed: "失败", cancelled: "已取消" };
const effortNames: Record<string, string> = {
  low: "低", medium: "中", high: "高", xhigh: "极高", max: "最大", ultra: "Ultra", persistent: "持久",
};
const taskTypeNames: Record<string, string> = { coding: "开发", design: "设计", verification: "验证", review: "审查" };
const sourceNames: Record<string, string> = {
  explicit: "显式指定", models_cache_latest_gen_sol: "最新一代 Sol", models_cache_latest_gen_astra: "最新一代 Astra",
  models_cache_latest_gen_fallback: "同代备选模型", models_cache_priority_fallback: "按缓存优先级选择",
  env_override: "环境变量指定", codex_config: "Codex 配置", codex_config_fallback: "回退到 Codex 配置",
  session_inherited: "继承原会话", session_db: "会话数据库", default_high: "默认高强度",
  env_default: "环境变量默认值", model_default_fallback: "回退到模型默认值",
};
const eventNames: Record<string, string> = {
  "thread.started": "会话启动", "turn.started": "开始执行", "turn.completed": "执行完成", "turn.failed": "执行失败",
  agent_message: "Agent 消息", assistant_message: "Agent 消息", command_execution: "命令执行", file_change: "文件变更",
  reasoning: "推理摘要", mcp_tool_call: "MCP 工具调用", web_search: "搜索", error: "错误", todo_list: "任务计划",
};
const artifactNames: Record<Artifact, string> = {
  prompt: "prompt.md", last_message: "last_message.md", events: "events.jsonl", stderr: "stderr.log", job_dir: "任务目录",
};
const entities: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const number = new Intl.NumberFormat("zh-CN");
const time = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

let jobs: Job[] = [];
let jobId: string | null = null;
let active: ActiveJob | null = null;
let full = false;
let statusFilter = "all";
let limit = 30;
let tab: Tab = "timeline";
let reverse = true;
let auto = true;
let ready = false;
let disposed = false;
let inFlight = false;
let queued = false;
let cancelling = false;
let confirmJob: string | null = null;
let revision = 0;
let pollTimer: number | undefined;
let toastTimer: number | undefined;
let lastSync = "";
let error = "";
let panelMarkup = "";
let queueMarkup: string | undefined;
let selectMarkup: string | undefined;

const html = (value: unknown) => String(value ?? "").replace(/[&<>"']/g, (char) => entities[char]);
const statusLabel = (status?: string) => status ? (statusNames[status] ?? status) : "未知";
const empty = (label: string) => `<p class="empty">${html(label)}</p>`;
const code = (text: string, className = "") => `<pre class="codeblock ${className}"><code>${html(text)}</code></pre>`;
const isTab = (value: unknown): value is Tab => tabs.some((item) => item === value);
const isRunning = () => active?.meta.status === "running";

function duration(seconds: number): string {
  const whole = Math.floor(seconds || 0);
  if (whole >= 3600) return `${Math.floor(whole / 3600)} 小时 ${Math.floor(whole % 3600 / 60)} 分钟`;
  if (whole >= 60) return `${Math.floor(whole / 60)} 分钟 ${whole % 60} 秒`;
  return `${whole} 秒`;
}

function applyContext(ctx?: McpUiHostContext) {
  if (ctx?.theme) hostStyles.applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) hostStyles.applyHostStyleVariables(ctx.styles.variables);
  renderPanel();
}

function effortSuffix(effort: string): string {
  return Object.hasOwn(effortNames, effort) ? `（${effortNames[effort]}）` : "";
}

function taskLabel(type?: string | null): string {
  return type && Object.hasOwn(taskTypeNames, type) ? taskTypeNames[type] : type || "";
}

function runtimeValue(value?: string | null, source?: string | null, suffix = ""): string {
  const label = value ? `<code>${html(value)}</code>${html(suffix)}` : "默认配置";
  if (!source) return label;
  const origin = Object.hasOwn(sourceNames, source) ? sourceNames[source] : source;
  return `${label} <span class="subtle">· ${html(origin)}</span>`;
}

function renderControls() {
  const job = jobs.find((item) => item.job_id === jobId);
  const meta = active?.meta;
  ui.connection.textContent = error || (inFlight ? "正在刷新" : lastSync ? `刷新于 ${lastSync}` : ready ? "已连接" : "等待宿主连接");
  ui.connection.dataset.error = String(!!error);
  ui.refresh.disabled = !ready;
  ui.auto.disabled = !ready;
  ui.auto.setAttribute("aria-pressed", String(auto));
  ui.filter.disabled = !ready;
  ui.cancel.hidden = !isRunning();
  ui.cancel.disabled = cancelling;
  ui.confirm.hidden = !isRunning() || !confirmJob || confirmJob !== jobId;
  ui.confirmCancel.disabled = cancelling;
  ui.dismiss.disabled = cancelling;
  ui.header.hidden = !jobId;
  ui.title.textContent = job?.prompt_title || "Codex 任务";
  ui.id.textContent = jobId ?? "";
  const { model, reasoning_effort: effort, task_type: type } = meta ?? job ?? {};
  ui.runtime.hidden = !model && !effort && !type;
  ui.runtime.innerHTML = [
    model && `<span class="runtime-pill">模型 ${runtimeValue(model)}</span>`,
    effort && `<span class="runtime-pill">推理 ${runtimeValue(effort, null, effortSuffix(effort))}</span>`,
    type && `<span class="runtime-pill">类型 <strong>${html(taskLabel(type))}</strong></span>`,
  ].filter(Boolean).join("");
  ui.status.textContent = statusLabel(meta?.status ?? job?.status);
  ui.status.dataset.status = meta?.status ?? job?.status ?? "";
}

function renderQueue() {
  const rows = jobs.map((job) => ({
    job, runtime: [job.model, job.reasoning_effort, taskLabel(job.task_type)].filter(Boolean).join(" · "),
  }));
  const options = rows.map(({ job, runtime }) => {
    const label = [statusLabel(job.status), job.prompt_title, runtime].filter(Boolean).join(" · ");
    return `<option value="${html(job.job_id)}">${html(label)}</option>`;
  }).join("");
  const list = rows.map(({ job, runtime }) => `<button type="button" data-job="${html(job.job_id)}" aria-current="${job.job_id === jobId}" title="${html(job.prompt_preview || job.prompt_title)}">
    <strong>${html(job.prompt_title)}</strong>
    ${runtime ? `<small><code class="queue-runtime">${html(runtime)}</code></small>` : ""}
    <small><span class="queue-status" data-status="${html(job.status)}">${html(statusLabel(job.status))}</span>${job.cwd_name ? ` · ${html(job.cwd_name)}` : ""} · ${html(duration(job.elapsed_seconds))}</small>
  </button>`).join("");
  const focus = (document.activeElement as HTMLElement | null)?.dataset.job;
  if (queueMarkup !== list) {
    queueMarkup = list;
    ui.queue.innerHTML = list || empty("当前筛选下暂无任务");
    if (focus) Array.from(ui.queue.querySelectorAll<HTMLButtonElement>("button")).find((button) => button.dataset.job === focus)?.focus({ preventScroll: true });
  }
  if (selectMarkup !== options) {
    selectMarkup = options;
    ui.select.innerHTML = options || "<option>暂无任务</option>";
  }
  if (jobId) ui.select.value = jobId;
  ui.select.disabled = !jobs.length;
  ui.filter.value = statusFilter;
  ui.count.textContent = String(jobs.length);
}

function eventMarkup(event: MonitorEvent): string {
  const key = event.item_type || event.type;
  const kind = event.error || event.type === "error" || event.type === "turn.failed" || event.status === "failed" || (event.exit_code ?? 0) !== 0
    ? "error" : ["agent_message", "assistant_message"].includes(key) ? "agent" : event.command ? "command" : "";
  const extra = [event.item_type ? event.type : "", event.status, event.exit_code != null ? `退出码 ${event.exit_code}` : ""].filter(Boolean).join(" · ");
  const changes = (event.changes ?? []).map((change) => `<li><code>${html(change.path)}</code> <span class="subtle">${html(change.kind)}</span></li>`).join("");
  return `<li class="event" data-kind="${kind}">
    <header class="event-head"><code class="event-index">#${html(event.index)}</code><strong>${html(eventNames[key] ?? key)}</strong>
    <span class="subtle">${html(extra)}</span></header>
    ${event.command ? code(event.command) : ""}
    ${event.output_preview ? `<details data-event="${html(event.index)}"><summary>查看命令输出</summary>${code(event.output_preview)}</details>` : ""}
    ${changes ? `<ul class="changed">${changes}</ul>` : ""}
    ${event.text ? code(event.text, kind === "error" ? "error-text" : "") : ""}
    ${event.error && event.text !== event.error ? code(event.error, "error-text") : ""}
  </li>`;
}

function metadata(key: string, value: string): string {
  return value ? `<div><dt>${key}</dt><dd>${value}</dd></div>` : "";
}

function sessionButton(sessionId?: string): string {
  if (!sessionId) return "";
  return `<button data-action="copy-session" type="button" title="复制会话 ID" aria-label="复制会话 ID"><code>${html(sessionId)}</code></button>`;
}

function timeline(view: ActiveJob): string {
  const { meta, events } = view;
  const displayed = reverse ? [...events].reverse() : events;
  return `<section class="section">
    <dl class="metadata">${metadata("模式", html(meta.mode))}${metadata("沙盒", html(meta.sandbox))}
    ${metadata("模型", runtimeValue(meta.model, meta.model_source))}
    ${metadata("推理强度", runtimeValue(meta.reasoning_effort, meta.reasoning_effort_source, effortSuffix(meta.reasoning_effort || "")))}
    ${metadata("任务类型", html(taskLabel(meta.task_type)))}
    ${metadata("目录", meta.cwd ? `<code class="workspace-path" title="${html(meta.cwd)}">${html(meta.cwd)}</code>` : "")}
    ${metadata("耗时", '<span id="elapsed"></span>')}
    ${metadata("事件", number.format(view.event_count))}${metadata("会话 ID", sessionButton(meta.codex_session_id))}</dl>
    <div class="section-head"><h3>事件时间线 <span class="subtle">${events.length < view.event_count ? `显示最近 ${events.length} 条` : ""}</span></h3>
    <button data-action="order" type="button">${reverse ? "倒序 · 切换正序" : "正序 · 切换倒序"}</button></div>
    ${events.length ? `<ol class="events">${displayed.map(eventMarkup).join("")}</ol>` : empty("暂无事件记录")}
  </section>`;
}

function documentSection(title: string, text: string, total?: number, truncated?: boolean, copy = false): string {
  const count = total == null ? (text ? "正在读取完整内容" : "") : `${number.format(total)} 字符${truncated ? " · 面板已截断，可在「日志与文件」打开原文件" : ""}`;
  return `<section class="section"><div class="section-head"><h3>${title}</h3>
    <div class="actions"><span class="subtle${truncated ? " notice" : ""}">${count}</span>
    ${copy && text ? `<button data-action="copy-prompt" type="button">${truncated || total == null ? "复制显示内容" : "复制全文"}</button>` : ""}</div></div>
    ${text ? code(text, "document") : empty(`暂无${title}`)}</section>`;
}

function result(view: ActiveJob): string {
  const caps = app.getHostCapabilities();
  const tokens = [["Input", "input_tokens"], ["Cached", "cached_input_tokens"], ["Output", "output_tokens"], ["Reasoning", "reasoning_output_tokens"]];
  const usage = tokens.map(([label, key]) => `<div><dt>${label}</dt><dd>${view.usage?.[key] == null ? "—" : number.format(view.usage[key])}</dd></div>`).join("");
  return `<section class="section"><div class="section-head"><h3>Token 消耗</h3>${sessionButton(view.meta.codex_session_id)}</div>
    <dl class="tokens">${usage}</dl></section>
    ${documentSection("执行结果", view.last_message, view.last_message_total_chars, view.last_message_truncated)}
    ${caps?.message || caps?.updateModelContext ? `<div class="section actions">
      ${caps.message ? '<button data-action="review" type="button">请 Antigravity 复核结果</button>' : ""}
      ${caps.updateModelContext ? '<button data-action="context" type="button">附加摘要到下条消息</button>' : ""}
    </div>` : ""}`;
}

function diff(git?: Git | null): string {
  if (!git) return empty(error ? "Git 快照读取失败" : "正在读取 Git 快照");
  const warning = git.error ? code(git.error, "error-text") : "";
  if (!git.is_git_repo) return warning || empty("任务目录未检测到 Git 工作区");
  const patch = (git.diff_patch ?? "").split("\n").map((line) => {
    const kind = line.startsWith("@@") ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "remove" : "";
    return `<span class="diff-line ${kind}">${html(line)}</span>`;
  }).join("");
  return `<section class="section"><div class="section-head"><h3>Git 工作区</h3><code class="subtle">${html(git.branch || "—")}</code></div>${warning}
    ${git.status_short || git.diff_patch || git.diff_truncated ? `<div class="section"><h3>状态 <code class="subtle">git status --short</code></h3>
      ${git.status_short_truncated ? '<p class="subtle notice">状态输出已截断</p>' : ""}${git.status_short ? code(git.status_short) : empty("工作区状态为空")}</div>
      <div class="section"><h3>统计 <code class="subtle">git diff --stat</code></h3>
      ${git.diff_stat_truncated ? '<p class="subtle notice">统计输出已截断</p>' : ""}${git.diff_stat ? code(git.diff_stat) : empty("暂无差异统计")}</div>
      <div class="section"><h3>补丁 <code class="subtle">git diff</code></h3>
      ${git.diff_truncated ? `<p class="subtle notice">差异已截断，共 ${number.format(git.diff_total_chars ?? 0)} 字符</p>` : ""}
      ${git.diff_patch ? `<pre class="codeblock" aria-label="Git 补丁">${patch}</pre>` : empty("暂无未暂存的差异")}</div>` : empty(warning ? "暂无可读的变更数据" : "工作区无变更")}
  </section>`;
}

function logs(view: ActiveJob): string {
  const files = (Object.keys(artifactNames) as Artifact[]).filter((key) => view.artifacts[key]).map((key) =>
    `<li><div><strong>${artifactNames[key]}</strong><code>${html(view.artifacts[key])}</code></div><div class="actions">
      <button data-action="open-file" data-file="${key}" type="button">在侧边栏打开</button>
      <button data-action="copy-path" data-file="${key}" type="button">复制路径</button>
    </div></li>`).join("");
  return `<section class="section"><div class="section-head"><h3>stderr 尾部</h3><span class="subtle">最多 80 行</span></div>
    ${view.stderr_tail ? code(view.stderr_tail) : empty(full ? "暂无 stderr 日志" : "正在读取 stderr 日志")}</section>
    <section class="section"><div class="section-head"><h3>任务产物</h3></div><ul class="files">${files}</ul></section>`;
}

function renderPanel() {
  for (const button of ui.tabs.querySelectorAll<HTMLButtonElement>("[data-tab]")) {
    const selected = button.dataset.tab === tab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
  }
  ui.panel.setAttribute("aria-labelledby", `tab-${tab}`);
  const sections = {
    timeline: () => timeline(active!),
    prompt: () => documentSection("提示词原文", active!.prompt, active!.prompt_total_chars, active!.prompt_truncated, true),
    result: () => result(active!),
    diff: () => diff(active!.git),
    logs: () => logs(active!),
  };
  const markup = active ? sections[tab]() : empty(!ready ? "在 Antigravity 中打开面板后可查看任务" : error ? "任务读取失败" : inFlight ? "正在加载任务" : "当前筛选下暂无任务");
  if (panelMarkup !== markup) {
    const opened = new Set(Array.from(ui.panel.querySelectorAll<HTMLDetailsElement>("details[open]")).map((item) => item.dataset.event));
    const focused = document.activeElement as HTMLButtonElement | null;
    const focusedAction = ui.panel.contains(focused) ? focused?.dataset.action : undefined;
    panelMarkup = markup;
    ui.panel.innerHTML = markup;
    for (const item of ui.panel.querySelectorAll<HTMLDetailsElement>("details")) item.open = opened.has(item.dataset.event);
    if (focusedAction) Array.from(ui.panel.querySelectorAll<HTMLButtonElement>("[data-action]")).find((node) =>
      node.dataset.action === focusedAction && node.dataset.file === focused?.dataset.file)?.focus({ preventScroll: true });
  }
  const elapsed = ui.panel.querySelector("#elapsed");
  if (elapsed && active) elapsed.textContent = duration(active.elapsed_seconds);
}

function render() {
  renderControls();
  renderQueue();
  renderPanel();
}

function notice(message: string, failure = false) {
  window.clearTimeout(toastTimer);
  ui.toast.textContent = message;
  ui.toast.dataset.error = String(failure);
  ui.toast.hidden = false;
  toastTimer = window.setTimeout(() => { ui.toast.hidden = true; }, 3400);
}

function describe(err: unknown): string {
  return (err instanceof Error ? err.message : String(err)).slice(0, 300);
}

function toolData(output: ToolOutput): unknown {
  const text = output.content?.find((part) => part.type === "text")?.text;
  let data = output.structuredContent;
  if (data == null && text) {
    try { data = JSON.parse(text); } catch { if (output.isError) throw new Error(text.slice(0, 300)); }
  }
  if (output.isError) {
    const message = (data as { error?: string } | undefined)?.error;
    throw new Error(message || "MCP 工具调用失败");
  }
  return data;
}

function readSnapshot(output: ToolOutput): Snapshot {
  const data = toolData(output) as Snapshot | undefined;
  if (!data || !Array.isArray(data.jobs) || typeof data.server_time !== "string") throw new Error("服务返回的快照格式无效");
  return data;
}

function applySnapshot(data: Snapshot, initial: boolean) {
  if (jobId !== data.selected_job_id) {
    confirmJob = null;
    ui.panel.scrollTop = 0;
  }
  jobs = data.jobs;
  jobId = data.selected_job_id;
  full = !initial;
  if (initial && data.active_summary) {
    const { recent_events, prompt_preview, last_message_preview, ...summary } = data.active_summary;
    active = { ...summary, events: recent_events, prompt: prompt_preview, last_message: last_message_preview };
  } else {
    active = data.active_job ?? null;
  }
  if (!isRunning()) confirmJob = null;
  if (initial && isTab(data.initial_tab)) tab = data.initial_tab;
  const date = new Date(data.server_time);
  lastSync = Number.isNaN(date.getTime()) ? "" : time.format(date);
  error = "";
  render();
}

function clearPoll() {
  window.clearTimeout(pollTimer);
  pollTimer = undefined;
}

function schedulePoll() {
  clearPoll();
  if (ready && !disposed && !cancelling && !inFlight && auto && isRunning()) {
    pollTimer = window.setTimeout(requestSnapshot, 3000);
  }
}

function requestSnapshot() {
  clearPoll();
  if (!ready || disposed) return;
  if (inFlight || cancelling) {
    queued = true;
    return;
  }
  void refreshSnapshot();
}

async function refreshSnapshot() {
  inFlight = true;
  queued = false;
  const requestRevision = revision;
  const requestedDiff = tab === "diff" || !full || !active;
  renderControls();
  try {
    const response = await app.callServerTool({ name: "codex_monitor_snapshot", arguments: {
      ...(jobId ? { job_id: jobId } : {}), limit, status: statusFilter, tail_events: 120, include_git_diff: requestedDiff,
    } });
    if (!disposed && requestRevision === revision) applySnapshot(readSnapshot(response), false);
  } catch (err) {
    if (!disposed && requestRevision === revision) error = `刷新失败 · ${describe(err)}`;
  } finally {
    inFlight = false;
    if (!disposed) {
      render();
      if (queued && !cancelling) requestSnapshot();
      else schedulePoll();
    }
  }
}

function selectJob(next: string | null) {
  jobId = next;
  active = null;
  confirmJob = null;
  error = "";
  revision += 1;
  ui.panel.scrollTop = 0;
  requestSnapshot();
  render();
}

function selectTab(next: Tab) {
  if (next === tab) return;
  tab = next;
  ui.panel.scrollTop = 0;
  renderPanel();
  if (tab === "diff" && jobId && !active?.git) requestSnapshot();
}

async function cancelJob() {
  const target = confirmJob;
  if (cancelling || !target || target !== jobId || !isRunning()) return;
  clearPoll();
  cancelling = true;
  renderControls();
  try {
    toolData(await app.callServerTool({ name: "codex_job_cancel", arguments: { job_id: target } }));
    notice("取消请求已处理");
  } catch (err) {
    notice(`取消失败 · ${describe(err)}`, true);
  } finally {
    cancelling = false;
    confirmJob = null;
    requestSnapshot();
    renderControls();
  }
}

async function copyText(text: string, success: string) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    notice(success);
    return;
  } catch {
    const input = document.createElement("textarea");
    input.value = text;
    input.readOnly = true;
    input.className = "copy-buffer";
    document.body.append(input);
    input.select();
    let copied = false;
    try { copied = document.execCommand("copy"); } catch { /* Sandboxed hosts may disallow this API. */ }
    input.remove();
    if (copied) {
      notice(success);
      return;
    }
  }
  ui.copyText.value = text;
  if (!ui.manual.open) ui.manual.showModal();
  ui.copyText.focus();
  ui.copyText.select();
}

async function openFile(filePath: string) {
  try {
    const response = await app.request({
      method: "com.google.antigravity/toggle-aux-pane",
      params: { tabType: "fileView", uri: "file://" + encodeURI(filePath).replace(/#/g, "%23").replace(/\?/g, "%3F") },
    } as unknown as Parameters<App["request"]>[0], z.object({ isError: z.boolean().optional() }).passthrough());
    if (response.isError) throw new Error("宿主未打开文件");
    notice("已请求在侧边栏打开");
  } catch {
    await copyText(filePath, "侧边栏未打开，已复制路径");
  }
}

function reviewSummary(view: ActiveJob): string {
  const title = jobs.find((job) => job.job_id === view.meta.job_id)?.prompt_title ?? "Codex 任务";
  const { meta, artifacts } = view;
  return [`${title}（${meta.job_id}）`, `状态：${statusLabel(meta.status)}`, meta.cwd && `工作目录：${meta.cwd}`,
    `模型：${meta.model || "默认配置"}`, `推理强度：${meta.reasoning_effort || "默认配置"}${effortSuffix(meta.reasoning_effort || "")}`,
    meta.codex_session_id && `会话 ID：${meta.codex_session_id}`, artifacts.prompt && `提示词：${artifacts.prompt}`,
    artifacts.last_message && `结果文件：${artifacts.last_message}`, view.last_message && `执行结果摘要\n${view.last_message.slice(0, 1200)}`,
  ].filter(Boolean).join("\n");
}

async function conversation(action: "review" | "context", button: HTMLButtonElement, view: ActiveJob) {
  const capabilities = app.getHostCapabilities();
  if (action === "review" ? !capabilities?.message : !capabilities?.updateModelContext) return;
  button.disabled = true;
  const text = reviewSummary(view);
  try {
    if (action === "review") {
      const response = await app.sendMessage({ role: "user", content: [{ type: "text", text: `请根据提示词和任务产物独立只读复核此 Codex 任务。\n\n${text}` }] });
      if (response.isError) throw new Error("宿主未接收复核请求");
      notice("已发送复核请求");
    } else {
      await app.updateModelContext({ content: [{ type: "text", text }] });
      notice("已附加任务摘要");
    }
  } catch (err) {
    notice(`操作失败 · ${describe(err)}`, true);
  } finally {
    button.disabled = false;
  }
}

ui.refresh.addEventListener("click", requestSnapshot);
ui.auto.addEventListener("click", () => { auto = !auto; renderControls(); schedulePoll(); });
ui.cancel.addEventListener("click", () => { confirmJob = jobId; renderControls(); ui.confirmCancel.focus(); });
ui.dismiss.addEventListener("click", () => { confirmJob = null; renderControls(); ui.cancel.focus(); });
ui.confirmCancel.addEventListener("click", () => void cancelJob());
element("close-copy").addEventListener("click", () => ui.manual.close());
ui.manual.addEventListener("close", () => { ui.copyText.value = ""; });
ui.filter.addEventListener("change", () => { statusFilter = ui.filter.value; jobs = []; selectJob(null); });
ui.select.addEventListener("change", () => selectJob(ui.select.value));
ui.queue.addEventListener("click", (event) => {
  const next = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-job]")?.dataset.job;
  if (next && next !== jobId) selectJob(next);
});
ui.tabs.addEventListener("click", (event) => {
  const next = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-tab]")?.dataset.tab;
  if (isTab(next)) selectTab(next);
});
ui.tabs.addEventListener("keydown", (event) => {
  const moves: Record<string, Tab> = {
    ArrowLeft: tabs[(tabs.indexOf(tab) + tabs.length - 1) % tabs.length],
    ArrowRight: tabs[(tabs.indexOf(tab) + 1) % tabs.length], Home: tabs[0], End: tabs[tabs.length - 1],
  };
  const next = moves[event.key];
  if (!next) return;
  event.preventDefault();
  selectTab(next);
  element(`tab-${next}`).focus();
});
ui.panel.addEventListener("click", (event) => {
  const button = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-action]");
  if (!button || !active) return;
  const artifact = button.dataset.file as Artifact | undefined;
  const path = artifact && active.artifacts[artifact];
  switch (button.dataset.action) {
    case "order": reverse = !reverse; renderPanel(); break;
    case "copy-session": void copyText(active.meta.codex_session_id ?? "", "已复制会话 ID"); break;
    case "copy-prompt": void copyText(active.prompt, "已复制提示词"); break;
    case "copy-path": if (path) void copyText(path, "已复制路径"); break;
    case "open-file": if (path) void openFile(path); break;
    case "review": void conversation("review", button, active); break;
    case "context": void conversation("context", button, active); break;
  }
});

app.ontoolinput = ({ arguments: args }) => {
  clearPoll();
  revision += 1;
  limit = typeof args?.limit === "number" && args.limit >= 1 && args.limit <= 50 && Number.isInteger(args.limit) ? args.limit : 30;
  statusFilter = "all";
  jobId = typeof args?.job_id === "string" ? args.job_id : null;
  if (isTab(args?.tab)) tab = args.tab;
  confirmJob = null;
  active = null;
  ui.panel.scrollTop = 0;
  render();
};
app.ontoolresult = (response) => {
  revision += 1;
  try {
    statusFilter = "all";
    applySnapshot(readSnapshot(response), true);
    requestSnapshot();
  } catch (err) {
    error = `打开监控失败 · ${describe(err)}`;
    render();
    schedulePoll();
  }
};
app.ontoolcancelled = ({ reason }) => {
  notice(reason ? `面板调用已取消 · ${reason}` : "面板调用已取消");
  requestSnapshot();
};
app.onhostcontextchanged = (ctx) => applyContext(app.getHostContext() ?? ctx);
app.onteardown = async () => { disposed = true; clearPoll(); return {}; };
app.onclose = () => { disposed = true; ready = false; clearPoll(); renderControls(); };

async function connect() {
  render();
  if (window.parent === window) return;
  try {
    await app.connect();
    ready = true;
    applyContext(app.getHostContext());
    requestSnapshot();
  } catch (err) {
    error = `连接失败 · ${describe(err)}`;
    render();
  }
}

void connect();
