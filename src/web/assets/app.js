"use strict";

/*
 * Native local task console.
 *
 * Every dynamic value is inserted with textContent / createTextNode.  Code,
 * Trace payloads, file names and model output are never interpreted as HTML.
 * Approval and apply are always explicit human actions in this file; nothing
 * here auto-approves, auto-applies or resumes a task.
 */

const STATUS_LABELS = {
  queued: "排队中",
  running: "执行中",
  cancelling: "取消中",
  cancelled: "已取消",
  completed: "已完成",
  needs_review: "等待审批",
  blocked: "受阻",
  budget_exhausted: "预算耗尽",
  failed: "失败",
  timed_out: "已超时",
  interrupted: "已中断",
  inconsistent: "状态不一致",
  pending: "等待审批",
  stale: "已过期",
  not_applicable: "不可应用",
  rejected: "已拒绝",
  approved: "已批准",
  applied: "已应用",
};

const STAGE_LABELS = {
  queued: "排队中",
  running: "执行中",
  awaiting_review: "等待人工审批",
  finished: "已结束",
  interrupted: "已中断",
};

const RECOVERY_LABELS = {
  none: "",
  retryable: "可安全重试",
  retry: "重试中",
  manual_review: "需要人工处理",
  inconsistent: "状态不一致",
};

const KIND_LABELS = {
  task_submitted: "任务已提交",
  run_started: "执行已开始",
  run_finished: "执行已结束",
  task_recovered: "任务恢复分类",
  task_cancelled: "任务已取消",
  cancel_requested: "已请求取消",
  task_resumed: "任务安全重试",
  repair_event: "修复事件",
  approval_pending: "补丁等待审批",
  approval_approved: "补丁已批准",
  approval_rejected: "补丁已拒绝",
  approval_applied: "补丁已应用",
  approval_stale: "补丁已过期",
  approval_inconsistent: "补丁状态不一致",
  approval_not_applicable: "补丁不可应用",
};

const ROLE_LABELS = {
  coordinator: "协调者",
  planner: "规划者",
  explorer: "探索者",
  engineer: "工程师",
  reviewer: "审查者",
  system: "系统",
};

const TERMINAL_STATUSES = new Set([
  "cancelled", "completed", "needs_review", "blocked", "budget_exhausted",
  "failed", "timed_out", "rejected", "applied", "inconsistent",
]);

const ERROR_STATUSES = new Set([
  "failed", "timed_out", "blocked", "budget_exhausted", "interrupted",
  "inconsistent",
]);

const STATUS_EVENT_KINDS = new Set([
  "task_submitted", "run_started", "run_finished", "task_recovered",
  "task_cancelled", "cancel_requested", "task_resumed",
]);

const RETRYABLE_STATUSES = new Set(["interrupted", "timed_out"]);

const state = {
  tasks: [],
  total: 0,
  offset: 0,
  limit: 30,
  selectedId: null,
  detail: null,
  progress: null,
  listRequest: 0,
  listLoading: false,
  events: [],
  eventSeqs: new Set(),
  lastSeq: 0,
  olderCursor: null,
  hasOlder: false,
  loadingOlder: false,
  sse: null,
  streamEnded: false,
  streamErrors: 0,
  autoScroll: true,
  approvalBusy: false,
  projects: [],
  projectsLoadedAt: 0,
  projectLoading: false,
  submitBusy: false,
  budgetTimer: null,
  detailRefreshTimer: null,
  listRefreshTimer: null,
  confirmResolver: null,
};

const $ = (id) => document.getElementById(id);

class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.data = data;
  }
}

async function api(path, options = {}) {
  const request = {
    method: options.method || "GET",
    headers: { Accept: "application/json" },
    cache: "no-store",
  };
  if (options.body !== undefined) {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, request);
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch (_error) {
      data = null;
    }
  }
  if (!response.ok) {
    let detail = data && data.detail;
    if (Array.isArray(detail)) {
      detail = detail.map((item) => item.msg || JSON.stringify(item)).join("; ");
    }
    const message = typeof detail === "string"
      ? detail
      : `请求失败（HTTP ${response.status}）`;
    throw new ApiError(message, response.status, data);
  }
  return data;
}

function cssToken(value) {
  return String(value || "").toLowerCase().replace(/[^a-z0-9_-]/g, "");
}

function setText(node, value) {
  if (node) {
    node.textContent = value === null || value === undefined ? "" : String(value);
  }
}

function clearNode(node) {
  if (node) {
    node.replaceChildren();
  }
}

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined) {
    node.textContent = text === null || text === undefined ? "" : String(text);
  }
  return node;
}

function appendText(parent, tag, className, text) {
  const node = make(tag, className, text);
  parent.appendChild(node);
  return node;
}

function truncate(value, length = 180) {
  const text = String(value === null || value === undefined ? "" : value)
    .replace(/\s+/g, " ").trim();
  return text.length > length ? `${text.slice(0, length - 1)}…` : text;
}

function formatDateTime(value) {
  if (!value) {
    return "—";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return String(value);
  }
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
    hour12: false,
  }).format(date);
}

function formatClock(value) {
  if (!value) {
    return "—";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "—";
  }
  return new Intl.DateTimeFormat("zh-CN", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  }).format(date);
}

function formatDuration(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value)) {
    return "—";
  }
  const total = Math.max(0, Math.round(value));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const rest = total % 60;
  if (hours) {
    return `${hours}时${minutes}分`;
  }
  if (minutes) {
    return `${minutes}分${rest}秒`;
  }
  return `${rest}秒`;
}

function shortHash(value, length = 12) {
  const text = String(value || "");
  return text.length > length ? text.slice(0, length) : text || "—";
}

function projectLabel(path) {
  const parts = String(path || "").split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : ".";
}

function statusLabel(status) {
  return STATUS_LABELS[status] || status || "未知";
}

function roleLabel(role) {
  return ROLE_LABELS[role] || role || "system";
}

function setBadge(node, status, label) {
  if (!node) {
    return;
  }
  node.className = `badge ${cssToken(status)}`;
  node.textContent = label || statusLabel(status);
}

function toast(message, kind = "info", timeout = 5200) {
  const region = $("toast-region");
  if (!region) {
    return;
  }
  const item = make("div", `toast ${cssToken(kind)}`, message);
  region.appendChild(item);
  window.setTimeout(() => {
    item.remove();
  }, timeout);
}

function errorMessage(error) {
  if (!error) {
    return "未知错误";
  }
  return error.message ? String(error.message) : String(error);
}

function randomToken(length = 16) {
  if (window.crypto && typeof window.crypto.getRandomValues === "function") {
    const bytes = new Uint8Array(length);
    window.crypto.getRandomValues(bytes);
    return Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
  }
  let value = "";
  while (value.length < length) {
    value += Math.random().toString(16).slice(2);
  }
  return value.slice(0, length);
}

/* ------------------------------------------------------------------ health */

async function loadHealth() {
  const pill = $("service-status");
  const text = $("service-status-text");
  try {
    const data = await api("/health");
    const service = data && data.task_service;
    if (!service) {
      pill.className = "connection-pill offline";
      setText(text, "任务服务未初始化");
      return;
    }
    pill.className = "connection-pill online";
    setText(text, service.worker_running ? "服务在线 · Worker 运行中" : "服务在线 · Worker 未运行");
    pill.title = "任务服务与 SQLite 可用；项目目录受 AGENT_PROJECT_ROOT 限制";
  } catch (error) {
    pill.className = "connection-pill offline";
    setText(text, "服务不可达");
    pill.title = errorMessage(error);
  }
}

/* --------------------------------------------------------------- task list */

async function loadTasks(reset = false, quiet = false) {
  if (state.listLoading && !reset) {
    return;
  }
  state.listLoading = true;
  const requestId = ++state.listRequest;
  if (reset) {
    state.offset = 0;
  }
  const params = new URLSearchParams({
    limit: String(state.limit),
    offset: String(reset ? 0 : state.offset),
  });
  const selectedStatus = $("status-filter") ? $("status-filter").value : "";
  if (selectedStatus) {
    params.set("status", selectedStatus);
  }
  try {
    const data = await api(`/tasks?${params.toString()}`);
    if (requestId !== state.listRequest) {
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    if (reset) {
      state.tasks = items;
    } else {
      const existing = new Set(state.tasks.map((task) => task.task_id));
      state.tasks = state.tasks.concat(items.filter((task) => !existing.has(task.task_id)));
    }
    state.total = Number(data.total || 0);
    state.offset = state.tasks.length;
    renderTaskList();
  } catch (error) {
    if (!quiet) {
      toast(`读取任务列表失败：${errorMessage(error)}`, "error", 8000);
    }
  } finally {
    state.listLoading = false;
  }
}

function renderTaskList() {
  const list = $("task-list");
  clearNode(list);
  const fragment = document.createDocumentFragment();
  for (const task of state.tasks) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "task-card";
    card.dataset.taskId = task.task_id;
    if (task.task_id === state.selectedId) {
      card.classList.add("selected");
    }
    card.setAttribute("aria-label", `任务 ${task.task_id}，状态 ${statusLabel(task.status)}`);

    const top = make("div", "task-card-top");
    top.appendChild(make("span", "task-card-title", task.objective || "（无目标）"));
    const badge = make("span", "badge", statusLabel(task.status));
    badge.className = `badge ${cssToken(task.status)}`;
    top.appendChild(badge);
    card.appendChild(top);

    const meta = make("div", "task-card-meta");
    const project = make("span", "", projectLabel(task.project_path));
    project.title = task.project_path || "";
    meta.appendChild(project);
    meta.appendChild(make("span", "", formatClock(task.updated_at || task.created_at)));
    card.appendChild(meta);

    card.addEventListener("click", () => {
      if (state.selectedId === task.task_id) {
        return;
      }
      window.location.hash = `#/task/${encodeURIComponent(task.task_id)}`;
    });
    fragment.appendChild(card);
  }
  list.appendChild(fragment);

  const empty = $("list-empty");
  empty.hidden = state.tasks.length > 0;
  const count = $("list-count");
  setText(count, state.tasks.length
    ? `已显示 ${state.tasks.length} / ${state.total} 个任务`
    : "");
  $("load-more").hidden = state.tasks.length >= state.total;
}

/* ---------------------------------------------------------------- routing */

function route() {
  const hash = window.location.hash || "";
  const match = /^#\/task\/([^/]+)$/.exec(hash);
  if (match) {
    let taskId = match[1];
    try {
      taskId = decodeURIComponent(taskId);
    } catch (_error) {
      taskId = match[1];
    }
    openTask(taskId);
    return;
  }
  showWelcome();
}

function showWelcome() {
  if (state.selectedId) {
    state.selectedId = null;
    closeStream();
    resetEventState();
  }
  state.detail = null;
  state.progress = null;
  clearInterval(state.budgetTimer);
  state.budgetTimer = null;
  $("task-view").hidden = true;
  $("loading-task").hidden = true;
  $("welcome").hidden = false;
  document.title = "TestRepair Agent · 本地任务控制台";
  renderTaskList();
}

function updateSelectedCard() {
  const cards = document.querySelectorAll(".task-card");
  cards.forEach((card) => {
    card.classList.toggle("selected", card.dataset.taskId === state.selectedId);
  });
}

async function openTask(taskId, force = false) {
  if (!taskId) {
    showWelcome();
    return;
  }
  if (!force && state.selectedId === taskId && state.detail) {
    return;
  }
  if (state.selectedId !== taskId || force) {
    closeStream();
    resetEventState();
    state.selectedId = taskId;
    state.detail = null;
    state.progress = null;
  }
  updateSelectedCard();
  $("welcome").hidden = true;
  $("task-view").hidden = true;
  $("loading-task").hidden = false;
  document.title = `加载任务 · TestRepair Agent`;
  try {
    const [detail, progress] = await Promise.all([
      api(`/tasks/${encodeURIComponent(taskId)}`),
      api(`/tasks/${encodeURIComponent(taskId)}/progress`),
    ]);
    if (state.selectedId !== taskId) {
      return;
    }
    state.detail = detail;
    state.progress = progress;
    $("loading-task").hidden = true;
    $("task-view").hidden = false;
    renderTask();
    await loadInitialTrace(taskId, Number(progress.latest_event_sequence || 0));
    if (state.selectedId !== taskId) {
      return;
    }
    openStream(taskId, state.lastSeq);
  } catch (error) {
    if (state.selectedId !== taskId) {
      return;
    }
    $("loading-task").hidden = true;
    state.selectedId = null;
    state.detail = null;
    state.progress = null;
    $("welcome").hidden = false;
    toast(`加载任务失败：${errorMessage(error)}`, "error", 8000);
    window.history.replaceState(null, "", "#/tasks");
    renderTaskList();
  }
}

async function refreshDetail(quiet = false) {
  const taskId = state.selectedId;
  if (!taskId) {
    return;
  }
  try {
    const [detail, progress] = await Promise.all([
      api(`/tasks/${encodeURIComponent(taskId)}`),
      api(`/tasks/${encodeURIComponent(taskId)}/progress`),
    ]);
    if (state.selectedId !== taskId) {
      return;
    }
    state.detail = detail;
    state.progress = progress;
    renderTask();
  } catch (error) {
    if (!quiet) {
      toast(`刷新任务失败：${errorMessage(error)}`, "error", 7000);
    }
  }
}

function scheduleDetailRefresh() {
  clearTimeout(state.detailRefreshTimer);
  state.detailRefreshTimer = window.setTimeout(() => {
    refreshDetail(true);
  }, 320);
}

function scheduleListRefresh() {
  clearTimeout(state.listRefreshTimer);
  state.listRefreshTimer = window.setTimeout(() => {
    loadTasks(false, true);
  }, 700);
}

/* ------------------------------------------------------------- task render */

function renderTask() {
  const detail = state.detail;
  if (!detail) {
    return;
  }
  renderHeader(detail);
  renderActions(detail);
  renderSummary(detail);
  renderAttention(detail);
  renderError(detail);
  renderResult(detail);
  renderApprovals(detail);
  renderAttempts(detail);
  renderTimeline();
  renderBudget();
  startBudgetTicker();
}

function renderHeader(detail) {
  const title = `${projectLabel(detail.project_path)} · ${truncate(detail.objective || "修复任务", 52)}`;
  setText($("task-title"), title);
  setBadge($("task-status"), detail.status);
  const recovery = $("task-recovery");
  const recoveryLabel = detail.recovery_state && detail.recovery_state !== "none"
    ? (RECOVERY_LABELS[detail.recovery_state] || detail.recovery_state)
    : "";
  if (recoveryLabel) {
    recovery.hidden = false;
    setText(recovery, recoveryLabel);
    recovery.className = "badge subtle";
  } else {
    recovery.hidden = true;
  }
  setText($("task-id-line"),
    `${detail.task_id} · 创建于 ${formatDateTime(detail.created_at)} · 更新于 ${formatDateTime(detail.updated_at)}`);
  document.title = `${truncate(detail.objective || detail.task_id, 36)} · TestRepair Agent`;
}

function actionButton(label, className, handler) {
  const button = make("button", `button ${className}`, label);
  button.type = "button";
  button.addEventListener("click", handler);
  return button;
}

function renderActions(detail) {
  const actions = $("task-actions");
  clearNode(actions);
  actions.appendChild(actionButton("刷新", "ghost small", async () => {
    await Promise.all([refreshDetail(), loadTasks(false, true), loadHealth()]);
  }));
  if (["queued", "running", "cancelling"].includes(detail.status)) {
    const label = detail.status === "cancelling" ? "取消中…" : "取消任务";
    const button = actionButton(label, "danger small", () => cancelTask(detail.task_id));
    button.disabled = detail.status === "cancelling";
    actions.appendChild(button);
  }
  if (RETRYABLE_STATUSES.has(detail.status)) {
    actions.appendChild(actionButton("安全重试", "primary small", () => safeRetry(detail.task_id)));
  }
}

function renderSummary(detail) {
  const progress = state.progress || {};
  const progressBody = progress.progress || detail.progress || {};
  const stage = progressBody.stage || detail.status;
  setText($("phase"), STAGE_LABELS[stage] || stage || statusLabel(detail.status));
  const latest = state.events.length ? state.events[state.events.length - 1] : null;
  if (latest) {
    setText($("phase-detail"), `${roleLabel(latest.role)} · ${eventTitle(latest)} · ${formatClock(latest.created_at)}`);
  } else if (detail.latest_run) {
    setText($("phase-detail"), `Run ${shortHash(detail.latest_run.run_id, 10)} · ${statusLabel(detail.latest_run.status)}`);
  } else {
    setText($("phase-detail"), "等待 Worker 认领");
  }

  setText($("project-name"), projectLabel(detail.project_path));
  setText($("project-path"), detail.project_path || "—");
  $("project-path").title = detail.project_path || "";
  setText($("engine-name"), detail.engine || "—");
  const run = detail.latest_run;
  setText($("run-label"), run
    ? `Run ${shortHash(run.run_id, 10)} · ${statusLabel(run.status)}`
    : "尚无 Run");
}

function renderAttention(detail) {
  const banner = $("attention-banner");
  clearNode(banner);
  banner.hidden = true;
  banner.className = "banner";
  if (detail.status === "inconsistent") {
    banner.hidden = false;
    banner.classList.add("danger");
    banner.appendChild(make("strong", "", "任务状态不一致，已停止自动处理"));
    banner.appendChild(make("p", "",
      "数据库、项目文件或候选补丁证据不再匹配。系统不会对 inconsistent 状态执行危险自动恢复，也不会自动应用补丁。请人工检查项目 revision、审批记录与文件状态。"));
    return;
  }
  if (RETRYABLE_STATUSES.has(detail.status)) {
    banner.hidden = false;
    banner.appendChild(make("strong", "", "任务已中断，可进行安全重试"));
    banner.appendChild(make("p", "",
      "安全重试会从原项目状态完整重新执行任务，并再次校验项目 revision；它不会恢复模型对话、工具调用或候选 Workspace 的断点。"));
    const actions = make("div", "banner-actions");
    actions.appendChild(actionButton("安全重试", "primary small", () => safeRetry(detail.task_id)));
    banner.appendChild(actions);
    return;
  }
  if (detail.needs_attention === "patch_decision") {
    banner.hidden = false;
    banner.classList.add("info");
    banner.appendChild(make("strong", "", "候选补丁等待人工决定"));
    banner.appendChild(make("p", "",
      "补丁不会自动批准或写入项目。请在下方查看 Diff，确认后手动批准并再次确认应用。"));
  }
}

function renderError(detail) {
  const card = $("error-card");
  const run = detail.latest_run;
  let message = detail.error || (run && run.error) || "";
  if (!message && ERROR_STATUSES.has(detail.status) && run && run.termination_reason) {
    message = run.termination_reason;
  }
  if (detail.status === "inconsistent" && !message) {
    message = "任务证据不一致，需要人工处理。";
  }
  if (!message) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  setText($("error-text"), message);
  const hint = $("error-hint");
  if (detail.status === "inconsistent") {
    hint.hidden = false;
    setText(hint, "没有自动重试或自动应用入口。请人工核对项目文件、Approval 与数据库记录。");
  } else if (RETRYABLE_STATUSES.has(detail.status)) {
    hint.hidden = false;
    setText(hint, "可以点击“安全重试”，但那是完整重新执行，不是断点续跑。");
  } else {
    hint.hidden = true;
  }
}

function renderResult(detail) {
  const run = detail.latest_run;
  setBadge($("run-status"), run ? run.status : "unknown", run ? statusLabel(run.status) : "无 Run");
  setText($("objective-text"), detail.objective || "—");
  setText($("termination-text"), (run && (run.termination_reason || run.error)) || "—");
  setText($("project-revision"), shortHash(detail.project_revision, 16));
  const candidate = (run && run.candidate_revision)
    || (detail.approvals.length ? detail.approvals[detail.approvals.length - 1].candidate_revision : null);
  setText($("candidate-revision"), candidate ? shortHash(candidate, 16) : "—");

  const checks = run && run.verification && Array.isArray(run.verification.current_checks)
    ? run.verification.current_checks : [];
  const checkList = $("test-checks");
  clearNode(checkList);
  if (!checks.length) {
    checkList.appendChild(make("p", "muted small", "暂无结构化测试结果。测试事件仍会出现在执行时间线中。"));
  } else {
    for (const check of checks) {
      const row = make("div", "check-row");
      row.appendChild(make("span", "", check.kind || "check"));
      const target = make("span", "check-target", check.target || "—");
      target.title = check.target || "";
      row.appendChild(target);
      row.appendChild(make("span", "muted small",
        `${Number(check.tests_run || 0)} 个测试`));
      const success = check.success === true;
      const badge = make("span", `badge ${success ? "success" : "failure"}`,
        success ? "通过" : "失败");
      row.appendChild(badge);
      checkList.appendChild(row);
    }
  }

  const answer = run && run.result && typeof run.result.answer === "string"
    ? run.result.answer : "";
  $("answer-details").hidden = !answer;
  setText($("answer-text"), answer);
}

/* --------------------------------------------------------------- timeline */

function classifyEvent(event) {
  const kind = String(event.kind || "trace");
  const payload = event.payload && typeof event.payload === "object" ? event.payload : {};
  const status = payload.status;
  if (kind.startsWith("approval_")) {
    return "approval";
  }
  if (kind.toLowerCase().includes("error")) {
    return "error";
  }
  if ((kind === "run_finished" || kind === "task_recovered") && ERROR_STATUSES.has(status)) {
    return "error";
  }
  if (STATUS_EVENT_KINDS.has(kind)) {
    return "status";
  }
  return "trace";
}

function eventType(event) {
  return event._sseType || classifyEvent(event);
}

function eventTitle(event) {
  const payload = event.payload && typeof event.payload === "object" ? event.payload : {};
  if (typeof payload.step === "string" && payload.step.trim()) {
    return payload.step.trim();
  }
  if (typeof payload.event === "string" && payload.event.trim()) {
    return payload.event.trim();
  }
  return KIND_LABELS[event.kind] || event.kind || "事件";
}

function summarizePayload(payload) {
  if (!payload || typeof payload !== "object") {
    return "";
  }
  const pieces = [];
  const add = (value) => {
    if (value === null || value === undefined || value === "") {
      return;
    }
    if (Array.isArray(value)) {
      if (value.length) {
        pieces.push(value.slice(0, 6).join(", "));
      }
      return;
    }
    if (typeof value === "object") {
      pieces.push(truncate(JSON.stringify(value), 140));
      return;
    }
    pieces.push(String(value));
  };
  add(payload.message);
  add(payload.reason);
  add(payload.error);
  add(payload.to_agent);
  add(payload.verdict);
  add(payload.tool);
  add(payload.path);
  add(payload.decision);
  add(payload.status);
  add(payload.attempt_id);
  add(payload.test_run_ids);
  add(payload.failure_signatures);
  add(payload.new_failures);
  add(payload.model_call === undefined ? null : `模型调用 ${payload.model_call}`);
  add(payload.remaining_model_calls === undefined ? null : `剩余模型调用 ${payload.remaining_model_calls}`);
  add(payload.tests_run === undefined ? null : `测试 ${payload.tests_run} 个`);
  add(payload.detail);
  return truncate(pieces.filter(Boolean).join(" · "), 260);
}

function resetEventState() {
  state.events = [];
  state.eventSeqs = new Set();
  state.lastSeq = 0;
  state.olderCursor = null;
  state.hasOlder = false;
  state.loadingOlder = false;
  state.streamEnded = false;
  state.streamErrors = 0;
  clearNode($("timeline"));
  $("timeline-empty").hidden = false;
  $("load-older").hidden = true;
  setStreamState("idle", "未连接");
}

function mergeEvents(items) {
  const map = new Map(state.events.map((event) => [event.sequence, event]));
  for (const item of items || []) {
    if (item && Number.isFinite(Number(item.sequence))) {
      const sequence = Number(item.sequence);
      const existing = map.get(sequence);
      map.set(sequence, existing
        ? { ...existing, ...item, _sseType: existing._sseType || item._sseType }
        : item);
    }
  }
  state.events = Array.from(map.values()).sort((left, right) => left.sequence - right.sequence);
  state.eventSeqs = new Set(state.events.map((event) => event.sequence));
  if (state.events.length) {
    state.lastSeq = Math.max(state.lastSeq,
      state.events[state.events.length - 1].sequence);
    state.olderCursor = state.events[0].sequence;
  }
}

async function loadInitialTrace(taskId, latestSequence) {
  state.events = [];
  state.eventSeqs = new Set();
  state.lastSeq = latestSequence;
  state.olderCursor = null;
  state.hasOlder = false;
  if (latestSequence > 0) {
    const page = await api(
      `/tasks/${encodeURIComponent(taskId)}/trace?before=${latestSequence + 1}&limit=200`);
    mergeEvents(page.events);
    state.olderCursor = page.next_before;
    state.hasOlder = Boolean(page.next_before && page.next_before > 1);
  }
  renderTimeline();
  $("load-older").hidden = !state.hasOlder;
  if (state.autoScroll) {
    scrollTimelineToEnd();
  }
}

async function loadOlderEvents() {
  if (state.loadingOlder || !state.olderCursor || !state.selectedId) {
    return;
  }
  state.loadingOlder = true;
  const timeline = $("timeline");
  const previousHeight = timeline.scrollHeight;
  const previousTop = timeline.scrollTop;
  const taskId = state.selectedId;
  try {
    const page = await api(
      `/tasks/${encodeURIComponent(taskId)}/trace?before=${state.olderCursor}&limit=200`);
    if (state.selectedId !== taskId) {
      return;
    }
    mergeEvents(page.events);
    state.olderCursor = page.next_before || (state.events.length ? state.events[0].sequence : null);
    state.hasOlder = Boolean(page.events && page.events.length
      && state.olderCursor && state.olderCursor > 1);
    renderTimeline();
    $("load-older").hidden = !state.hasOlder;
    timeline.scrollTop = Math.max(0, timeline.scrollHeight - previousHeight + previousTop);
  } catch (error) {
    toast(`加载更早事件失败：${errorMessage(error)}`, "error", 7000);
  } finally {
    state.loadingOlder = false;
  }
}

function renderTimeline() {
  const timeline = $("timeline");
  const typeFilter = $("event-type-filter").value || "all";
  updateRoleFilter();
  const roleFilter = $("role-filter").value || "all";
  const visible = state.events.filter((event) => {
    if (typeFilter !== "all" && eventType(event) !== typeFilter) {
      return false;
    }
    if (roleFilter !== "all" && String(event.role || "system") !== roleFilter) {
      return false;
    }
    return true;
  });

  const fragment = document.createDocumentFragment();
  for (const event of visible) {
    fragment.appendChild(renderEvent(event));
  }
  timeline.replaceChildren(fragment);
  const empty = $("timeline-empty");
  empty.hidden = visible.length > 0;
  if (!visible.length) {
    const title = empty.querySelector("p");
    setText(title, state.events.length ? "当前筛选没有匹配事件" : "还没有事件");
  }
  setText($("timeline-count"),
    `${visible.length} / ${state.events.length} 条事件${state.hasOlder ? " · 可加载更早" : ""}`);
  $("load-older").hidden = !state.hasOlder;
}

function renderEvent(event) {
  const type = eventType(event);
  const payload = event.payload && typeof event.payload === "object" ? event.payload : {};
  const item = make("div", `event-item type-${cssToken(type)}`);
  item.dataset.sequence = String(event.sequence);

  item.appendChild(make("span", "event-seq", `#${event.sequence}`));

  const side = make("div", "event-side");
  side.appendChild(make("span", "event-time", formatClock(event.created_at)));
  const typeBadge = make("span", `badge ${cssToken(type)}`, type);
  side.appendChild(typeBadge);
  item.appendChild(side);

  const main = make("div", "event-main");
  const titleRow = make("div", "event-title-row");
  titleRow.appendChild(make("span", "event-title", eventTitle(event)));
  if (event.role) {
    const role = make("span", "badge role", roleLabel(event.role));
    role.title = event.role;
    titleRow.appendChild(role);
  }
  if (payload.status) {
    const status = make("span", `badge ${cssToken(payload.status)}`, statusLabel(payload.status));
    titleRow.appendChild(status);
  }
  main.appendChild(titleRow);

  const summary = summarizePayload(payload);
  if (summary) {
    main.appendChild(make("p", "event-summary", summary));
  }

  const details = document.createElement("details");
  const summaryNode = document.createElement("summary");
  summaryNode.textContent = "查看事件详情";
  details.appendChild(summaryNode);
  const pre = document.createElement("pre");
  pre.textContent = JSON.stringify({
    sequence: event.sequence,
    kind: event.kind,
    role: event.role,
    run_id: event.run_id,
    revision: event.revision,
    created_at: event.created_at,
    payload,
  }, null, 2);
  details.appendChild(pre);
  main.appendChild(details);
  item.appendChild(main);
  return item;
}

function updateRoleFilter() {
  const select = $("role-filter");
  const current = select.value || "all";
  const roles = Array.from(new Set(state.events.map((event) => String(event.role || "system"))))
    .sort();
  const values = ["all", ...roles];
  const existing = Array.from(select.options, (option) => option.value);
  if (existing.length !== values.length || values.some((value, index) => existing[index] !== value)) {
    select.replaceChildren();
    select.appendChild(new Option("全部角色", "all"));
    for (const role of roles) {
      select.appendChild(new Option(roleLabel(role), role));
    }
    select.value = values.includes(current) ? current : "all";
  }
}

function scrollTimelineToEnd() {
  const timeline = $("timeline");
  if (timeline) {
    timeline.scrollTop = timeline.scrollHeight;
  }
}

function setStreamState(kind, text) {
  const node = $("stream-state");
  node.className = `stream-state ${cssToken(kind)}`;
  setText($("stream-state-text"), text);
}

/* -------------------------------------------------------------------- SSE */

function openStream(taskId, after) {
  closeStream();
  if (!window.EventSource) {
    setStreamState("error", "浏览器不支持 EventSource");
    return;
  }
  state.streamEnded = false;
  state.streamErrors = 0;
  const url = `/tasks/${encodeURIComponent(taskId)}/events/stream?after=${Math.max(0, Number(after) || 0)}`;
  const source = new EventSource(url);
  state.sse = source;
  setStreamState("reconnecting", "连接中…");

  source.addEventListener("open", () => {
    if (state.sse !== source) {
      return;
    }
    state.streamErrors = 0;
    setStreamState("connected", "SSE 已连接");
  });

  for (const type of ["trace", "status", "approval", "error", "end"]) {
    source.addEventListener(type, (message) => {
      if (state.sse !== source) {
        return;
      }
      handleStreamEvent(taskId, type, message);
    });
  }

  source.addEventListener("error", () => {
    if (state.sse !== source || state.streamEnded) {
      return;
    }
    state.streamErrors += 1;
    if (state.streamErrors === 1) {
      setStreamState("reconnecting", "连接中断，正在重连…");
    }
  });
}

function closeStream() {
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
  if (state.streamEnded) {
    setStreamState("closed", "SSE 已结束");
  }
}

function handleStreamEvent(taskId, type, message) {
  let data;
  try {
    data = JSON.parse(message.data);
  } catch (_error) {
    return;
  }
  if (type === "end") {
    state.streamEnded = true;
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    setStreamState("closed", `SSE 已结束 · ${statusLabel(data && data.status)}`);
    const banner = data && data.error;
    if (banner) {
      toast(`任务结束：${data.error}`, "error", 7000);
    }
    scheduleDetailRefresh();
    scheduleListRefresh();
    return;
  }
  if (!data || !Number.isFinite(Number(data.sequence))) {
    return;
  }
  if (state.eventSeqs.has(Number(data.sequence))) {
    return;
  }
  data._sseType = type;
  mergeEvents([data]);
  renderTimeline();
  if (state.autoScroll) {
    scrollTimelineToEnd();
  }
  if (type === "status" || type === "approval" || type === "error") {
    scheduleDetailRefresh();
    scheduleListRefresh();
  }
  if (type === "error") {
    toast(`执行中出现错误事件 #${data.sequence}`, "error", 6000);
  }
}

/* --------------------------------------------------------------- approvals */

function renderApprovals(detail) {
  const list = $("approval-list");
  const empty = $("approval-empty");
  clearNode(list);
  const approvals = Array.isArray(detail.approvals) ? detail.approvals.slice().reverse() : [];
  empty.hidden = approvals.length > 0;
  if (!approvals.length) {
    return;
  }
  for (const approval of approvals) {
    list.appendChild(renderApproval(detail, approval));
  }
}

function renderApproval(detail, approval) {
  const card = make("article", "approval-card");
  const head = make("div", "approval-head");
  const headText = make("div");
  headText.appendChild(make("h4", "", approval.patch_id || "patch"));
  headText.appendChild(make("p", "",
    `候选 ${shortHash(approval.candidate_revision, 14)} · 更新 ${formatDateTime(approval.updated_at)}`));
  head.appendChild(headText);
  const meta = make("div", "approval-meta");
  meta.appendChild(make("span", `badge ${cssToken(approval.status)}`, statusLabel(approval.status)));
  const verdict = (approval.verification && approval.verification.independent_review
    && approval.verification.independent_review.verdict)
    || approval.reviewer_verdict || "—";
  meta.appendChild(make("span", "badge subtle", `Reviewer ${verdict}`));
  head.appendChild(meta);
  card.appendChild(head);

  const body = make("div", "approval-body");
  const metaGrid = make("dl", "meta-grid");
  const addMeta = (label, value) => {
    const wrap = make("div");
    wrap.appendChild(make("dt", "", label));
    wrap.appendChild(make("dd", "", value));
    metaGrid.appendChild(wrap);
  };
  addMeta("Patch ID", approval.patch_id || "—");
  addMeta("候选 revision", shortHash(approval.candidate_revision, 18));
  addMeta("补丁摘要", shortHash(approval.patch_digest, 18));
  addMeta("源文件指纹", `${Object.keys(approval.source_fingerprints || {}).length} 个文件`);
  addMeta("创建时间", formatDateTime(approval.created_at));
  addMeta("决定 / 应用", `${formatDateTime(approval.decided_at)} / ${formatDateTime(approval.applied_at)}`);
  body.appendChild(metaGrid);

  if (approval.reason) {
    body.appendChild(make("p", "approval-reason", approval.reason));
  }

  const files = Array.isArray(approval.files) ? approval.files.filter(Boolean) : [];
  if (files.length) {
    const chips = make("div", "file-chips");
    for (const file of files) {
      const chip = make("span", "file-chip", file);
      chip.title = file;
      chips.appendChild(chip);
    }
    body.appendChild(chips);
  }

  const verification = approval.verification && typeof approval.verification === "object"
    ? approval.verification : {};
  const review = verification.independent_review;
  const reviewText = [];
  if (review && review.verdict) {
    reviewText.push(`Reviewer verdict: ${review.verdict}`);
  }
  if (verification.candidate_scope) {
    reviewText.push(`scope clean: ${verification.candidate_scope.clean === false ? "false" : "true"}`);
  }
  if (verification.test_execution_backend) {
    reviewText.push(`test backend: ${verification.test_execution_backend}`);
  }
  if (verification.os_sandbox === false) {
    reviewText.push("OS sandbox: false（local-trusted）");
  }
  if (reviewText.length) {
    body.appendChild(make("p", "muted small", reviewText.join(" · ")));
  }

  if (approval.apply_result && Object.keys(approval.apply_result).length) {
    const applyDetails = document.createElement("details");
    applyDetails.className = "raw-details";
    const applySummary = document.createElement("summary");
    applySummary.textContent = "查看应用结果";
    applyDetails.appendChild(applySummary);
    const applyPre = document.createElement("pre");
    applyPre.textContent = JSON.stringify(approval.apply_result, null, 2);
    applyDetails.appendChild(applyPre);
    body.appendChild(applyDetails);
  }

  if (approval.diff) {
    const details = document.createElement("details");
    details.className = "raw-details";
    const isOpen = ["pending", "approved"].includes(approval.status)
      && approval === detail.approvals[detail.approvals.length - 1];
    details.open = isOpen;
    const summary = document.createElement("summary");
    summary.textContent = `查看只读 Diff（${files.length || "若干"} 个文件）`;
    details.appendChild(summary);
    details.appendChild(renderDiff(approval.diff));
    body.appendChild(details);
  }

  const actions = make("div", "approval-actions");
  if (approval.status === "pending") {
    actions.appendChild(actionButton("批准补丁", "primary small",
      () => approvePatch(detail.task_id, approval)));
    actions.appendChild(actionButton("拒绝", "danger small",
      () => rejectPatch(detail.task_id, approval)));
  } else if (approval.status === "approved") {
    actions.appendChild(actionButton("应用补丁", "primary small",
      () => applyPatch(detail.task_id, approval)));
    actions.appendChild(actionButton("拒绝", "danger small",
      () => rejectPatch(detail.task_id, approval)));
  } else {
    const note = make("span", "muted small", approvalNote(approval.status));
    actions.appendChild(note);
  }
  if (actions.childNodes.length) {
    body.appendChild(actions);
  }

  card.appendChild(body);
  return card;
}

function approvalNote(status) {
  const notes = {
    applied: "补丁已应用；不会自动重复写入。",
    rejected: "补丁已被拒绝，不能再次应用。",
    stale: "项目源码已变化，旧验证失效；需要人工处理。",
    inconsistent: "文件、数据库或补丁证据不一致；不会自动恢复。",
    not_applicable: "该候选不可应用。",
  };
  return notes[status] || "此状态没有可用操作。";
}

function renderDiff(text) {
  const view = make("div", "diff-view");
  const lines = String(text || "").split(/\r?\n/);
  if (lines.length && lines[lines.length - 1] === "") {
    lines.pop();
  }
  let oldLine = 0;
  let newLine = 0;
  let shown = 0;
  const limit = 5000;
  for (const raw of lines.slice(0, limit)) {
    const line = make("div", "diff-line");
    let oldNumber = "";
    let newNumber = "";
    let sign = "";
    let content = raw;
    if (raw.startsWith("@@")) {
      const match = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(raw);
      if (match) {
        oldLine = Number(match[1]);
        newLine = Number(match[2]);
      }
      line.classList.add("hunk");
      content = raw;
    } else if (raw.startsWith("diff ")
      || raw.startsWith("index ")
      || raw.startsWith("--- ")
      || raw.startsWith("+++ ")) {
      line.classList.add("meta");
    } else if (raw.startsWith("+")) {
      line.classList.add("added");
      sign = "+";
      newLine += 1;
      newNumber = String(newLine);
      content = raw.slice(1);
    } else if (raw.startsWith("-")) {
      line.classList.add("removed");
      sign = "-";
      oldLine += 1;
      oldNumber = String(oldLine);
      content = raw.slice(1);
    } else if (raw.startsWith(" ")) {
      oldLine += 1;
      newLine += 1;
      oldNumber = String(oldLine);
      newNumber = String(newLine);
      sign = " ";
      content = raw.slice(1);
    } else if (raw.startsWith("\\")) {
      line.classList.add("meta");
    }
    line.appendChild(make("span", "diff-no", oldNumber));
    line.appendChild(make("span", "diff-no", newNumber));
    line.appendChild(make("span", "diff-sign", sign));
    line.appendChild(make("span", "diff-text", content));
    view.appendChild(line);
    shown += 1;
  }
  if (lines.length > shown) {
    view.appendChild(make("div", "diff-line meta",
      `… Diff 已截断，剩余 ${lines.length - shown} 行`));
  }
  return view;
}

/* ----------------------------------------------------------------- actions */

async function cancelTask(taskId) {
  const result = await askConfirm({
    title: "取消任务",
    message: "排队中的任务会立即取消；运行中的任务会在下一个安全边界协作停止。取消不会删除已经产生的 Trace、Attempt 或补丁记录。",
    confirmLabel: "确认取消",
    danger: true,
  });
  if (!result) {
    return;
  }
  try {
    const response = await api(`/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
    toast(response.message || "已请求取消", "success");
    await Promise.all([refreshDetail(true), loadTasks(false, true)]);
    scheduleDetailRefresh();
  } catch (error) {
    toast(`取消失败：${errorMessage(error)}`, "error", 8000);
  }
}

async function safeRetry(taskId) {
  const result = await askConfirm({
    title: "安全重试",
    message: "这将从原项目当前状态完整重新执行任务，不会恢复模型对话、工具调用或 Workspace 断点。执行前会再次校验项目 revision；若项目已变化，任务会进入不一致状态而不是覆盖文件。",
    confirmLabel: "确认安全重试",
  });
  if (!result) {
    return;
  }
  try {
    const response = await api(`/tasks/${encodeURIComponent(taskId)}/resume`, { method: "POST" });
    toast(response.message || "任务已重新排队", "success");
    await loadTasks(true, true);
    await openTask(taskId, true);
  } catch (error) {
    toast(`安全重试失败：${errorMessage(error)}`, "error", 9000);
    await refreshDetail(true);
  }
}

async function approvePatch(taskId, approval) {
  if (state.approvalBusy) {
    return;
  }
  const result = await askConfirm({
    title: "批准补丁",
    message: `确认批准补丁 ${approval.patch_id}？批准不会写入项目文件；应用仍需再次确认，并会重新校验源文件指纹与候选 revision。`,
    confirmLabel: "批准（尚不应用）",
  });
  if (!result) {
    return;
  }
  state.approvalBusy = true;
  try {
    await api(`/tasks/${encodeURIComponent(taskId)}/approval/approve`, {
      method: "POST", body: { patch_id: approval.patch_id },
    });
    toast("补丁已批准，尚未写入项目", "success");
    await refreshDetail(true);
    await loadTasks(false, true);
  } catch (error) {
    toast(`批准失败：${errorMessage(error)}`, "error", 9000);
    await refreshDetail(true);
  } finally {
    state.approvalBusy = false;
  }
}

async function rejectPatch(taskId, approval) {
  if (state.approvalBusy) {
    return;
  }
  const result = await askConfirm({
    title: "拒绝补丁",
    message: `确认拒绝补丁 ${approval.patch_id}？拒绝后该补丁不能再次应用，任务会停留在人工处理状态。`,
    confirmLabel: "确认拒绝",
    danger: true,
    reason: true,
  });
  if (!result) {
    return;
  }
  const body = { patch_id: approval.patch_id };
  if (result.reason) {
    body.reason = result.reason;
  }
  state.approvalBusy = true;
  try {
    await api(`/tasks/${encodeURIComponent(taskId)}/approval/reject`, { method: "POST", body });
    toast("补丁已拒绝", "success");
    await refreshDetail(true);
    await loadTasks(false, true);
  } catch (error) {
    toast(`拒绝失败：${errorMessage(error)}`, "error", 8000);
    await refreshDetail(true);
  } finally {
    state.approvalBusy = false;
  }
}

async function applyPatch(taskId, approval) {
  if (state.approvalBusy) {
    return;
  }
  const files = Array.isArray(approval.files) ? approval.files.filter(Boolean).join(", ") : "候选文件";
  const result = await askConfirm({
    title: "应用补丁到项目",
    message: `确认将补丁 ${approval.patch_id} 写入受控项目？\n\n文件：${files}\n候选 revision：${approval.candidate_revision}\n\n后端会重新校验源文件指纹、候选 revision 与 patch_id。若项目已变化，将拒绝应用并标记 stale，不会强制覆盖。`,
    confirmLabel: "确认应用",
    danger: true,
  });
  if (!result) {
    return;
  }
  state.approvalBusy = true;
  try {
    const response = await api(`/tasks/${encodeURIComponent(taskId)}/approval/apply`, {
      method: "POST", body: { patch_id: approval.patch_id },
    });
    toast(response.already_applied
      ? "项目已处于候选 revision；未重复写入文件"
      : "补丁已应用", "success", 7000);
    await refreshDetail(true);
    await loadTasks(false, true);
  } catch (error) {
    toast(`应用失败：${errorMessage(error)}`, "error", 10000);
    await refreshDetail(true);
  } finally {
    state.approvalBusy = false;
  }
}

/* ----------------------------------------------------------- budget/ticker */

function findRemainingBudget(events) {
  const result = {};
  const keys = ["remaining_model_calls", "remaining_tool_calls", "remaining_seconds"];
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const payload = events[index].payload;
    if (!payload || typeof payload !== "object") {
      continue;
    }
    for (const key of keys) {
      if (result[key] === undefined && Number.isFinite(Number(payload[key]))) {
        result[key] = Number(payload[key]);
      }
    }
    if (keys.every((key) => result[key] !== undefined)) {
      break;
    }
  }
  return result;
}

function renderBudget() {
  const detail = state.detail;
  if (!detail) {
    return;
  }
  const run = detail.latest_run;
  const timeout = Number(detail.timeout_seconds || 0);
  const budget = $("budget");
  const budgetDetail = $("budget-detail");
  const complete = TERMINAL_STATUSES.has(detail.status);
  if (!complete && run && run.started_at && timeout > 0) {
    const elapsed = (Date.now() - new Date(run.started_at).getTime()) / 1000;
    const remaining = timeout - elapsed;
    setText(budget, remaining > 0 ? `剩余 ${formatDuration(remaining)}` : "已到超时边界");
  } else if (run && run.started_at && run.finished_at) {
    const elapsed = (new Date(run.finished_at).getTime() - new Date(run.started_at).getTime()) / 1000;
    setText(budget, `用时 ${formatDuration(Number.isFinite(elapsed) ? elapsed : 0)}`);
  } else if (detail.status === "queued") {
    setText(budget, `超时上限 ${formatDuration(timeout)}`);
  } else {
    setText(budget, "—");
  }

  const metrics = (run && run.metrics) || {};
  const parts = [];
  if (metrics.model_calls !== undefined) {
    parts.push(`模型调用 ${metrics.model_calls}`);
  }
  if (metrics.tool_calls !== undefined) {
    parts.push(`工具调用 ${metrics.tool_calls}`);
  }
  const remaining = findRemainingBudget(state.events);
  if (remaining.remaining_model_calls !== undefined) {
    parts.push(`剩余模型调用 ${remaining.remaining_model_calls}`);
  }
  if (remaining.remaining_seconds !== undefined) {
    parts.push(`剩余执行 ${formatDuration(remaining.remaining_seconds)}`);
  }
  if (!parts.length) {
    parts.push(`任务超时 ${formatDuration(timeout)}`);
  }
  setText(budgetDetail, parts.join(" · "));
}

function startBudgetTicker() {
  clearInterval(state.budgetTimer);
  state.budgetTimer = null;
  if (!state.detail) {
    return;
  }
  if (TERMINAL_STATUSES.has(state.detail.status)) {
    renderBudget();
    return;
  }
  state.budgetTimer = window.setInterval(renderBudget, 1000);
}

/* -------------------------------------------------------------- attempts */

function renderAttempts(detail) {
  const list = $("attempt-list");
  const empty = $("attempts-empty");
  const attempts = Array.isArray(detail.attempts) ? detail.attempts : [];
  clearNode(list);
  empty.hidden = attempts.length > 0;
  setText($("attempts-count"), attempts.length ? `${attempts.length} 个 Attempt` : "");
  for (const attempt of attempts) {
    const card = make("article", "attempt-card");
    const head = make("div", "attempt-head");
    head.appendChild(make("strong", "", attempt.attempt_id || "attempt"));
    head.appendChild(make("span", `badge ${cssToken(attempt.status)}`, statusLabel(attempt.status)));
    if (attempt.diagnosis_id) {
      head.appendChild(make("span", "badge subtle", `诊断 ${shortHash(attempt.diagnosis_id, 10)}`));
    }
    card.appendChild(head);

    const meta = make("div", "attempt-meta");
    if (attempt.candidate_revision) {
      meta.appendChild(make("span", "", `候选 ${shortHash(attempt.candidate_revision, 12)}`));
    }
    if (attempt.patch_digest) {
      meta.appendChild(make("span", "", `补丁 ${shortHash(attempt.patch_digest, 12)}`));
    }
    if (Array.isArray(attempt.edits)) {
      meta.appendChild(make("span", "", `${attempt.edits.length} 处编辑`));
    }
    if (attempt.started_at) {
      meta.appendChild(make("span", "", `${formatClock(attempt.started_at)} → ${formatClock(attempt.ended_at)}`));
    }
    card.appendChild(meta);

    const testResult = attempt.test_result && typeof attempt.test_result === "object"
      ? attempt.test_result : {};
    const testParts = [];
    if (Array.isArray(testResult.test_run_ids) && testResult.test_run_ids.length) {
      testParts.push(`测试运行：${testResult.test_run_ids.join(", ")}`);
    }
    if (Array.isArray(testResult.covered_selectors) && testResult.covered_selectors.length) {
      testParts.push(`覆盖：${testResult.covered_selectors.slice(0, 8).join(", ")}`);
    }
    if (Array.isArray(testResult.failure_signatures) && testResult.failure_signatures.length) {
      testParts.push(`失败签名：${testResult.failure_signatures.slice(0, 5).join(", ")}`);
    }
    if (testParts.length) {
      card.appendChild(make("p", "muted small", testParts.join(" · ")));
    }
    if (attempt.failure_reason) {
      card.appendChild(make("p", "attempt-failure", attempt.failure_reason));
    }

    if (attempt.diff) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "查看 Attempt Diff";
      details.appendChild(summary);
      details.appendChild(renderDiff(attempt.diff));
      card.appendChild(details);
    }
    list.appendChild(card);
  }
}

/* ------------------------------------------------------------- project/task */

async function loadProjects(force = false) {
  if (state.projectLoading) {
    return;
  }
  if (!force && state.projects.length && Date.now() - state.projectsLoadedAt < 60000) {
    return;
  }
  state.projectLoading = true;
  const select = $("project-select");
  const submit = $("submit-task-btn");
  setText($("project-hint"), "正在读取 AGENT_PROJECT_ROOT…");
  try {
    const data = await api("/tasks/projects");
    state.projects = Array.isArray(data.items) ? data.items : [];
    state.projectsLoadedAt = Date.now();
    select.replaceChildren();
    if (!state.projects.length) {
      select.appendChild(new Option("未发现受控 Python 项目", ""));
      select.disabled = true;
      submit.disabled = true;
      setText($("project-hint"),
        `受控目录 ${data.root_name || ""} 中没有可识别的 Python 项目。请把项目放入受控目录后重试。`);
      return;
    }
    select.disabled = false;
    submit.disabled = false;
    for (const project of state.projects) {
      const label = `${project.name}（${project.path}） · ${project.python_file_count} 个 .py 文件${project.has_tests ? " · 有测试" : ""}`;
      select.appendChild(new Option(label, project.path));
    }
    renderProjectHint();
  } catch (error) {
    state.projects = [];
    select.replaceChildren(new Option("读取项目失败", ""));
    select.disabled = true;
    submit.disabled = true;
    setText($("project-hint"), `读取受控项目失败：${errorMessage(error)}`);
  } finally {
    state.projectLoading = false;
  }
}

function currentProject() {
  const select = $("project-select");
  return state.projects.find((project) => project.path === select.value) || null;
}

function renderProjectHint() {
  const project = currentProject();
  const hint = $("project-hint");
  if (!project) {
    setText(hint, "请选择一个受控目录中的 Python 项目。");
    return;
  }
  const markers = Array.isArray(project.markers) && project.markers.length
    ? ` · 标记：${project.markers.join(", ")}` : "";
  setText(hint,
    `${project.python_file_count} 个 Python 文件 · ${project.test_file_count} 个测试文件${markers}`);
}

function openTaskDialog() {
  const dialog = $("task-dialog");
  $("task-form-error").hidden = true;
  if (!dialog.open) {
    dialog.showModal();
  }
  loadProjects();
  window.setTimeout(() => $("objective-input").focus(), 30);
}

function closeTaskDialog() {
  const dialog = $("task-dialog");
  if (dialog.open) {
    dialog.close();
  }
}

function parseList(value) {
  return String(value || "").split(/[\n,]/).map((item) => item.trim()).filter(Boolean);
}

function setTaskFormError(message) {
  const node = $("task-form-error");
  node.hidden = !message;
  setText(node, message || "");
}

async function submitTask(event) {
  event.preventDefault();
  if (state.submitBusy) {
    return;
  }
  setTaskFormError("");
  const project = currentProject();
  const objective = $("objective-input").value.trim();
  if (!project) {
    setTaskFormError("请选择受控目录中的 Python 项目。");
    return;
  }
  if (!objective) {
    setTaskFormError("请填写修复目标。");
    return;
  }
  if (!$("trust-confirm").checked) {
    setTaskFormError("请先确认受控项目可信；本机测试使用 local-trusted 后端。");
    return;
  }
  const engine = $("engine-select").value;
  const timeout = Number($("timeout-input").value);
  if (!Number.isInteger(timeout) || timeout < 1 || timeout > 3600) {
    setTaskFormError("任务超时必须是 1–3600 的整数秒。");
    return;
  }
  const contractEnabled = $("contract-enabled").checked;
  const payload = {
    project_path: project.path,
    objective,
    engine,
  };
  if (Number.isFinite(timeout)) {
    payload.timeout_seconds = timeout;
  }
  const clientRequestId = `web-ui-${randomToken(16)}`;
  payload.client_request_id = clientRequestId;

  if (contractEnabled) {
    if (engine === "autonomous" || engine === "legacy") {
      setTaskFormError("RepairContract 仅支持 multiagent 引擎。请切换引擎或关闭契约。");
      return;
    }
    const targets = parseList($("target-tests").value);
    const regressions = parseList($("regression-tests").value);
    const allowed = parseList($("allowed-paths").value);
    if (!targets.length || !regressions.length) {
      setTaskFormError("启用 RepairContract 时必须填写目标测试和回归测试。");
      return;
    }
    const maxAttempts = Number($("max-attempts").value);
    const maxTestRuns = Number($("max-test-runs").value);
    const maxSeconds = Number($("max-contract-seconds").value);
    if (!Number.isInteger(maxAttempts) || maxAttempts < 1 || maxAttempts > 100) {
      setTaskFormError("最大 Attempts 必须是 1–100 的整数。");
      return;
    }
    if (!Number.isInteger(maxTestRuns) || maxTestRuns < 0 || maxTestRuns > 1000) {
      setTaskFormError("最大测试运行次数必须是非负整数。");
      return;
    }
    if (!Number.isInteger(maxSeconds) || maxSeconds < 0 || maxSeconds > 3600) {
      setTaskFormError("契约最大秒数必须是 0–3600 的整数。");
      return;
    }
    const taskId = `web-${randomToken(16)}`;
    payload.task_id = taskId;
    payload.repair_contract = {
      task_id: taskId,
      project_id: project.project_id,
      target_tests: targets,
      regression_tests: regressions,
      allowed_edit_paths: allowed,
      max_attempts: maxAttempts,
      execution_budget: {
        max_test_runs: maxTestRuns,
        max_seconds: maxSeconds,
      },
    };
  }

  state.submitBusy = true;
  const button = $("submit-task-btn");
  button.disabled = true;
  button.textContent = "提交中…";
  try {
    const response = await api("/tasks", { method: "POST", body: payload });
    closeTaskDialog();
    $("task-form").reset();
    $("contract-fields").hidden = true;
    $("objective-count").textContent = "0";
    toast(response.reused ? "已复用幂等任务" : "任务已提交，等待 Worker 执行", "success");
    await loadTasks(true, true);
    window.location.hash = `#/task/${encodeURIComponent(response.task_id)}`;
  } catch (error) {
    setTaskFormError(errorMessage(error));
  } finally {
    state.submitBusy = false;
    button.disabled = false;
    button.textContent = "提交任务";
  }
}

/* -------------------------------------------------------------- confirmation */

function askConfirm(options) {
  const dialog = $("confirm-dialog");
  if (state.confirmResolver) {
    const previous = state.confirmResolver;
    state.confirmResolver = null;
    previous(null);
  }
  setText($("confirm-title"), options.title || "确认操作");
  setText($("confirm-message"), options.message || "");
  setText($("confirm-ok"), options.confirmLabel || "确认");
  const ok = $("confirm-ok");
  ok.className = `button ${options.danger ? "danger" : "primary"}`;
  const reasonWrap = $("confirm-reason-wrap");
  reasonWrap.hidden = !options.reason;
  $("confirm-reason").value = "";
  $("confirm-error").hidden = true;
  return new Promise((resolve) => {
    state.confirmResolver = resolve;
    if (!dialog.open) {
      dialog.showModal();
    }
    window.setTimeout(() => {
      if (options.reason) {
        $("confirm-reason").focus();
      } else {
        ok.focus();
      }
    }, 30);
  });
}

function settleConfirm(value) {
  const dialog = $("confirm-dialog");
  const resolver = state.confirmResolver;
  state.confirmResolver = null;
  if (dialog.open) {
    dialog.close();
  }
  if (resolver) {
    resolver(value);
  }
}

function confirmAccept() {
  const reason = $("confirm-reason").value.trim();
  settleConfirm({ confirmed: true, reason: reason || undefined });
}

function confirmCancel() {
  settleConfirm(null);
}

/* ------------------------------------------------------------------- init */

function bindEvents() {
  $("new-task-btn").addEventListener("click", openTaskDialog);
  $("welcome-new-task").addEventListener("click", openTaskDialog);
  $("close-task-dialog").addEventListener("click", closeTaskDialog);
  $("cancel-task-dialog").addEventListener("click", closeTaskDialog);
  $("refresh-all").addEventListener("click", async () => {
    await Promise.all([loadHealth(), loadTasks(false, true), refreshDetail(true)]);
    toast("已刷新", "info", 2400);
  });
  $("status-filter").addEventListener("change", () => {
    loadTasks(true);
  });
  $("load-more").addEventListener("click", () => {
    loadTasks(false);
  });
  $("load-older").addEventListener("click", loadOlderEvents);
  $("event-type-filter").addEventListener("change", renderTimeline);
  $("role-filter").addEventListener("change", renderTimeline);
  $("auto-scroll").addEventListener("change", (event) => {
    state.autoScroll = event.target.checked;
    if (state.autoScroll) {
      scrollTimelineToEnd();
    }
  });
  $("project-select").addEventListener("change", renderProjectHint);
  $("contract-enabled").addEventListener("change", (event) => {
    $("contract-fields").hidden = !event.target.checked;
    if (event.target.checked && ["autonomous", "legacy"].includes($("engine-select").value)) {
      $("engine-select").value = "multiagent";
      toast("RepairContract 需要 multiagent，已切换引擎", "info", 4200);
    }
  });
  $("objective-input").addEventListener("input", () => {
    $("objective-count").textContent = String($("objective-input").value.length);
  });
  $("task-form").addEventListener("submit", submitTask);
  $("confirm-ok").addEventListener("click", confirmAccept);
  $("confirm-cancel").addEventListener("click", confirmCancel);
  $("confirm-close").addEventListener("click", confirmCancel);
  $("confirm-dialog").addEventListener("close", () => {
    if (state.confirmResolver) {
      const resolver = state.confirmResolver;
      state.confirmResolver = null;
      resolver(null);
    }
  });
  $("task-dialog").addEventListener("close", () => {
    setTaskFormError("");
  });
  window.addEventListener("hashchange", route);
  window.addEventListener("beforeunload", closeStream);
}

function init() {
  bindEvents();
  state.autoScroll = $("auto-scroll").checked;
  loadHealth();
  route();
  loadTasks(true, true);
  window.setInterval(() => {
    if (!document.hidden) {
      loadHealth();
    }
  }, 30000);
  window.setInterval(() => {
    if (!document.hidden) {
      loadTasks(false, true);
    }
  }, 9000);
}

init();
