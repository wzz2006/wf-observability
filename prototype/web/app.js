const state = {
  runs: [],
  profiles: [],
  snapshot: null,
  liveSnapshot: null,
  events: [],
  selectedRunId: null,
  selectedTaskId: null,
  activeTab: "overview",
  eventSource: null,
  pollTimer: null,
  refreshTimer: null,
  replayAt: null,
  currentSeq: 0,
  streamState: "closed",
  preferredRunId: new URLSearchParams(window.location.search).get("run"),
  preferredTab:
    new URLSearchParams(window.location.search).get("tab") || "overview",
};

const terminalStatuses = new Set(["SUCCEEDED", "FAILED", "CANCELED"]);
const statusLabels = {
  CREATED: "已创建",
  QUEUED: "排队中",
  RUNNING: "运行中",
  PAUSING: "暂停中",
  PAUSED: "已暂停",
  CANCELING: "取消中",
  CANCELED: "已取消",
  SUCCEEDED: "已完成",
  FAILED: "失败",
  INTERRUPTED: "已中断",
  PENDING: "待执行",
  READY: "就绪",
  WAITING_APPROVAL: "待审批",
  BLOCKED: "已阻塞",
  SKIPPED: "已跳过",
  STARTED: "运行中",
  TIMED_OUT: "已超时",
  ABANDONED: "已放弃",
  APPROVED: "已通过",
  REJECTED: "已驳回",
  PENDING_APPROVAL: "待审批",
  REQUESTED: "已请求",
  DENIED: "已拒绝",
  VALID: "校验通过",
};

const scenarioLabels = {
  success: "正常执行",
  retry: "失败重试",
  approval: "人工审批",
};

const elements = {};

document.addEventListener("DOMContentLoaded", () => {
  cacheElements();
  bindStaticEvents();
  initialize().catch((error) => {
    showToast(error.message, true);
    setStreamState("degraded", "初始化失败");
  });
});

function cacheElements() {
  for (const id of [
    "profileSelect",
    "scenarioSelect",
    "createRunButton",
    "refreshRunsButton",
    "runsList",
    "runBreadcrumb",
    "runTitle",
    "runStatus",
    "runMeta",
    "runActions",
    "metricsStrip",
    "overviewPanel",
    "timelinePanel",
    "postmortemPanel",
    "flowViewport",
    "flowBoard",
    "edgeLayer",
    "emptyState",
    "inspector",
    "streamState",
    "replayBanner",
    "replaySeq",
    "exitReplayButton",
    "eventTimeline",
    "reloadEventsButton",
    "replayRange",
    "replayRangeLabel",
    "postmortemContent",
    "toast",
  ]) {
    elements[id] = document.getElementById(id);
  }
}

function bindStaticEvents() {
  elements.createRunButton.addEventListener("click", createRun);
  elements.profileSelect.addEventListener("change", updateScenarioAvailability);
  elements.refreshRunsButton.addEventListener("click", () => refreshRuns());
  elements.reloadEventsButton.addEventListener("click", () => loadEvents(true));
  elements.exitReplayButton.addEventListener("click", exitReplay);
  elements.replayRange.addEventListener("input", () => {
    elements.replayRangeLabel.textContent = `seq ${elements.replayRange.value}`;
  });
  elements.replayRange.addEventListener("change", () => {
    loadReplay(Number(elements.replayRange.value)).catch(handleError);
  });

  document.querySelectorAll(".tab").forEach((button) => {
    button.addEventListener("click", () => switchTab(button.dataset.tab));
  });

  elements.runActions.addEventListener("click", (event) => {
    const button = event.target.closest("[data-run-action]");
    if (!button) return;
    performRunAction(button.dataset.runAction).catch(handleError);
  });

  elements.flowBoard.addEventListener("click", (event) => {
    const card = event.target.closest("[data-task-id]");
    if (!card) return;
    state.selectedTaskId = card.dataset.taskId;
    renderFlow();
  });

  elements.inspector.addEventListener("click", (event) => {
    const taskButton = event.target.closest("[data-task-action]");
    if (taskButton) {
      performTaskAction(
        taskButton.dataset.taskId,
        taskButton.dataset.taskAction,
      ).catch(handleError);
      return;
    }
    const exportButton = event.target.closest("[data-export-report]");
    if (exportButton) {
      exportReport();
    }
  });

  elements.postmortemContent.addEventListener("click", (event) => {
    if (event.target.closest("[data-export-report]")) {
      exportReport();
    }
  });

  window.addEventListener("resize", updateEdges);
  if ("ResizeObserver" in window) {
    new ResizeObserver(updateEdges).observe(elements.flowBoard);
  }
}

async function initialize() {
  await loadProfiles();
  await refreshRuns();
  if (
    state.preferredTab !== state.activeTab &&
    ["timeline", "postmortem"].includes(state.preferredTab)
  ) {
    switchTab(state.preferredTab);
  }
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  });
  const contentType = response.headers.get("content-type") || "";
  const body = contentType.includes("application/json")
    ? await response.json()
    : await response.text();
  if (!response.ok) {
    const message =
      body && typeof body === "object" && body.error
        ? body.error.message
        : String(body || `HTTP ${response.status}`);
    throw new Error(message);
  }
  return body;
}

async function loadProfiles() {
  const data = await api("/api/v1/workflows/profiles");
  state.profiles = data.profiles || [];
  elements.profileSelect.innerHTML = state.profiles
    .map(
      (profile) =>
        `<option value="${escapeHtml(profile.id)}">${escapeHtml(profile.display_name)} · ${escapeHtml(profile.version)}</option>`,
    )
    .join("");
  updateScenarioAvailability();
}

function updateScenarioAvailability() {
  const profile = state.profiles.find(
    (item) => item.id === elements.profileSelect.value,
  );
  const approvalOption = elements.scenarioSelect.querySelector(
    'option[value="approval"]',
  );
  const available = Boolean(profile?.approvals?.length);
  approvalOption.disabled = !available;
  approvalOption.textContent = available
    ? "人工审批"
    : "人工审批（当前配置未启用）";
  if (!available && elements.scenarioSelect.value === "approval") {
    elements.scenarioSelect.value = "success";
  }
}

async function refreshRuns(options = {}) {
  const data = await api("/api/v1/runs");
  state.runs = data.runs || [];
  renderRuns();
  const requested = options.selectId;
  const target =
    requested ||
    state.preferredRunId ||
    state.selectedRunId ||
    (state.runs.length ? state.runs[0].id : null);
  if (target && target !== state.selectedRunId) {
    await selectRun(target);
  } else if (target && !state.snapshot) {
    await selectRun(target);
  }
}

function renderRuns() {
  if (!state.runs.length) {
    elements.runsList.innerHTML =
      '<div class="inspector-empty">还没有 Run。启动一个演示 Run 开始观察。</div>';
    return;
  }
  elements.runsList.innerHTML = state.runs
    .map((run) => {
      const profile =
        state.profiles.find((item) => item.id === run.profile_id)?.display_name ||
        run.profile_id;
      return `
        <button class="run-item ${run.id === state.selectedRunId ? "active" : ""}"
                data-run-id="${escapeHtml(run.id)}">
          <div class="run-item-top">
            <span class="run-item-title">${escapeHtml(shortRunId(run.id))}</span>
            <span class="status-badge status-${statusClass(run.status)}">${escapeHtml(statusLabel(run.status))}</span>
          </div>
          <div class="run-item-profile">${escapeHtml(profile)}</div>
          <div class="run-item-bottom">
            <span class="run-item-meta">${escapeHtml(formatTime(run.created_at))}</span>
            <span class="mini-progress"><span style="width:${clamp(run.progress, 0, 100)}%"></span></span>
          </div>
        </button>
      `;
    })
    .join("");
  elements.runsList.querySelectorAll("[data-run-id]").forEach((button) => {
    button.addEventListener("click", () => {
      selectRun(button.dataset.runId).catch(handleError);
    });
  });
}

async function selectRun(runId) {
  if (!runId) return;
  closeStream();
  stopPolling();
  state.selectedRunId = runId;
  state.selectedTaskId = null;
  state.replayAt = null;
  state.events = [];
  const snapshot = await api(`/api/v1/runs/${encodeURIComponent(runId)}`);
  state.snapshot = snapshot;
  state.liveSnapshot = snapshot;
  state.currentSeq = snapshot.run.snapshot_seq;
  renderAll();
  await loadEvents();
  if (terminalStatuses.has(snapshot.run.status)) {
    setStreamState("closed", "已结束");
  } else {
    connectStream();
  }
  renderRuns();
  syncLocation();
  if (state.activeTab === "postmortem") {
    await loadPostmortem();
  }
}

function renderAll() {
  renderHeader();
  renderMetrics();
  renderFlow();
  renderTimeline();
  updateReplayControls();
}

function renderHeader() {
  const snapshot = state.snapshot;
  if (!snapshot) {
    elements.runBreadcrumb.textContent = "选择一条运行记录";
    elements.runTitle.textContent = "Workflow Run";
    elements.runStatus.className = "status-badge status-neutral";
    elements.runStatus.textContent = "未选择";
    elements.runMeta.textContent = "从左侧选择 Run 或创建一个新 Run。";
    elements.runActions.innerHTML = "";
    return;
  }
  const run = snapshot.run;
  const profile =
    state.profiles.find((item) => item.id === run.profile_id)?.display_name ||
    run.profile_id;
  const scenario = snapshot.tasks.length ? deriveScenario(run.id) : "";
  elements.runBreadcrumb.textContent = `运行记录 / ${profile}${scenario ? ` / ${scenario}` : ""}`;
  elements.runTitle.textContent = shortRunId(run.id);
  elements.runStatus.className = `status-badge status-${statusClass(run.status)}`;
  elements.runStatus.textContent = statusLabel(run.status);
  elements.runMeta.textContent = `Plan ${run.plan_revision_id} · Profile ${run.profile_version} · seq ${run.snapshot_seq} · ${run.correlation_id}`;

  const actions = [];
  if (snapshot.allowed_actions.includes("pause")) {
    actions.push(actionButton("pause", "暂停"));
  }
  if (snapshot.allowed_actions.includes("resume")) {
    actions.push(actionButton("resume", "继续"));
  }
  if (
    snapshot.allowed_actions.includes("cancel") &&
    !terminalStatuses.has(run.status)
  ) {
    actions.push(actionButton("cancel", "取消", "button-danger"));
  }
  elements.runActions.innerHTML = actions.join("");
}

function actionButton(action, label, extraClass = "button-secondary") {
  return `<button class="button ${extraClass}" data-run-action="${escapeHtml(action)}">${escapeHtml(label)}</button>`;
}

function deriveScenario(runId) {
  const runSummary = state.runs.find((run) => run.id === runId);
  if (!runSummary) return "";
  if (state.snapshot?.approvals?.length) return "人工审批";
  if (state.snapshot?.attempts?.some((attempt) => attempt.attempt_no > 1)) {
    return "失败重试";
  }
  return "正常完成";
}

function renderMetrics() {
  const snapshot = state.snapshot;
  if (!snapshot) {
    elements.metricsStrip.innerHTML = "";
    return;
  }
  const run = snapshot.run;
  const counters = snapshot.counters;
  const progress = counters.total
    ? Math.round(
        (100 * (counters.completed + counters.failed + counters.blocked)) /
          counters.total,
      )
    : 0;
  const elapsed = elapsedMs(run.started_at, run.ended_at);
  elements.metricsStrip.innerHTML = [
    metricCard("执行进度", `${progress}%`, `${counters.completed}/${counters.total} 个任务完成`),
    metricCard("运行耗时", formatDuration(elapsed), run.started_at ? `开始于 ${formatTime(run.started_at)}` : "尚未启动"),
    metricCard("Attempt", String(snapshot.attempts.length), `${counters.failed} 个失败 · ${counters.retrying} 个重试中`),
    metricCard("工具调用", String(snapshot.tools.length), `${snapshot.artifacts.length} 份产物 · ${snapshot.approvals.filter((item) => item.status === "PENDING").length} 个待审批`),
  ].join("");
}

function metricCard(label, value, detail) {
  return `
    <article class="metric-card">
      <div class="metric-label">${escapeHtml(label)}</div>
      <div class="metric-value">${escapeHtml(value)}</div>
      <div class="metric-detail">${escapeHtml(detail)}</div>
    </article>
  `;
}

function renderFlow() {
  const snapshot = state.snapshot;
  if (!snapshot) {
    elements.emptyState.classList.remove("hidden");
    elements.flowBoard.querySelectorAll(".stage-column").forEach((node) => node.remove());
    elements.edgeLayer.innerHTML = "";
    renderInspector();
    return;
  }
  elements.emptyState.classList.add("hidden");
  const profile = state.profiles.find(
    (item) => item.id === snapshot.run.profile_id,
  );
  const stages = (profile?.stages || []).slice().sort((a, b) => a.order - b.order);
  const knownStageIds = new Set(stages.map((stage) => stage.id));
  for (const task of snapshot.tasks) {
    if (!knownStageIds.has(task.stage_id)) {
      stages.push({ id: task.stage_id, name: task.stage_id, order: stages.length });
      knownStageIds.add(task.stage_id);
    }
  }

  if (!state.selectedTaskId || !snapshot.tasks.some((task) => task.task_id === state.selectedTaskId)) {
    state.selectedTaskId =
      snapshot.tasks.find((task) =>
        ["RUNNING", "WAITING_APPROVAL", "FAILED", "BLOCKED"].includes(task.status),
      )?.task_id || snapshot.tasks[0]?.task_id || null;
  }

  elements.flowBoard.querySelectorAll(".stage-column").forEach((node) => node.remove());
  const columns = stages
    .map((stage, index) => {
      const tasks = snapshot.tasks.filter((task) => task.stage_id === stage.id);
      return `
        <section class="stage-column" data-stage-id="${escapeHtml(stage.id)}">
          <div class="stage-heading">
            <span class="stage-index">${String(index + 1).padStart(2, "0")}</span>
            <span>${escapeHtml(stage.name)}</span>
          </div>
          <div class="stage-tasks">
            ${tasks.map(taskCard).join("")}
          </div>
        </section>
      `;
    })
    .join("");
  elements.flowBoard.insertAdjacentHTML("beforeend", columns);
  elements.replayBanner.classList.toggle("hidden", state.replayAt === null);
  requestAnimationFrame(updateEdges);
  renderInspector();
}

function taskCard(task) {
  const attempts = state.snapshot.attempts.filter(
    (attempt) => attempt.task_id === task.task_id,
  );
  const tools = state.snapshot.tools.filter((tool) => tool.task_id === task.task_id);
  const artifacts = state.snapshot.artifacts.filter(
    (artifact) => artifact.producer_task_id === task.task_id,
  );
  return `
    <button class="task-card status-${statusClass(task.status)} ${task.task_id === state.selectedTaskId ? "selected" : ""}"
            data-task-id="${escapeHtml(task.task_id)}">
      <div class="task-card-top">
        <span class="task-title">${escapeHtml(task.name)}</span>
        <i class="task-status-dot status-${statusClass(task.status)}"></i>
      </div>
      <div class="task-id">${escapeHtml(task.task_id)}</div>
      <div class="task-stats">
        <span>Attempt <strong>${attempts.length}</strong></span>
        <span>工具 <strong>${tools.length}</strong></span>
        <span>产物 <strong>${artifacts.length}</strong></span>
      </div>
      ${task.error ? `<div class="task-error">${escapeHtml(task.error.message || task.error.code)}</div>` : ""}
    </button>
  `;
}

function updateEdges() {
  const snapshot = state.snapshot;
  if (!snapshot) return;
  const boardRect = elements.flowBoard.getBoundingClientRect();
  const width = Math.max(elements.flowBoard.scrollWidth, boardRect.width);
  const height = Math.max(elements.flowBoard.scrollHeight, boardRect.height);
  elements.edgeLayer.setAttribute("viewBox", `0 0 ${width} ${height}`);
  elements.edgeLayer.setAttribute("width", String(width));
  elements.edgeLayer.setAttribute("height", String(height));
  const paths = [];
  for (const task of snapshot.tasks) {
    const target = elements.flowBoard.querySelector(
      `[data-task-id="${cssEscape(task.task_id)}"]`,
    );
    if (!target) continue;
    const targetRect = target.getBoundingClientRect();
    for (const dependencyId of task.dependencies) {
      const source = elements.flowBoard.querySelector(
        `[data-task-id="${cssEscape(dependencyId)}"]`,
      );
      if (!source) continue;
      const sourceRect = source.getBoundingClientRect();
      const x1 = sourceRect.right - boardRect.left;
      const y1 = sourceRect.top - boardRect.top + sourceRect.height / 2;
      const x2 = targetRect.left - boardRect.left;
      const y2 = targetRect.top - boardRect.top + targetRect.height / 2;
      const bend = Math.max(42, (x2 - x1) * 0.5);
      const active = ["RUNNING", "WAITING_APPROVAL"].includes(task.status);
      paths.push(
        `<path class="edge ${active ? "active" : ""}" d="M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}" />`,
      );
    }
  }
  elements.edgeLayer.innerHTML = paths.join("");
}

function renderInspector() {
  const snapshot = state.snapshot;
  const task = snapshot?.tasks.find(
    (item) => item.task_id === state.selectedTaskId,
  );
  if (!task) {
    elements.inspector.innerHTML = `
      <div class="inspector-empty">
        <div class="section-label">节点检查器</div>
        <p>点击流程节点查看 Attempt、工具调用、产物和审批记录。</p>
      </div>
    `;
    return;
  }
  const attempts = snapshot.attempts.filter(
    (attempt) => attempt.task_id === task.task_id,
  );
  const tools = snapshot.tools.filter((tool) => tool.task_id === task.task_id);
  const artifacts = snapshot.artifacts.filter(
    (artifact) => artifact.producer_task_id === task.task_id,
  );
  const approvals = snapshot.approvals.filter(
    (approval) => approval.task_id === task.task_id,
  );
  const pendingApproval = approvals.find((approval) => approval.status === "PENDING");
  const canRetry =
    ["FAILED", "BLOCKED"].includes(task.status) &&
    state.liveSnapshot?.allowed_actions.includes("retry_task");

  elements.inspector.innerHTML = `
    <div class="inspector-header">
      <div class="section-label">节点检查器</div>
      <div class="inspector-title-row">
        <div>
          <div class="inspector-title">${escapeHtml(task.name)}</div>
          <div class="inspector-id">${escapeHtml(task.task_id)}</div>
        </div>
        <span class="status-badge status-${statusClass(task.status)}">${escapeHtml(statusLabel(task.status))}</span>
      </div>
    </div>
    <div class="inspector-body">
      <section class="inspector-section">
        <h3>执行摘要</h3>
        <dl class="definition-list">
          <dt>阶段</dt><dd>${escapeHtml(task.stage_id)}</dd>
          <dt>依赖</dt><dd>${escapeHtml(task.dependencies.join(", ") || "无")}</dd>
          <dt>Attempt</dt><dd>${task.attempt_count}</dd>
          <dt>开始时间</dt><dd>${escapeHtml(formatTime(task.started_at))}</dd>
          <dt>耗时</dt><dd>${escapeHtml(formatDuration(elapsedMs(task.started_at, task.ended_at)))}</dd>
        </dl>
      </section>
      ${pendingApproval ? approvalPanel(task, pendingApproval) : ""}
      ${canRetry ? `
        <section class="inspector-section">
          <h3>恢复操作</h3>
          <button class="button button-primary button-wide"
                  data-task-action="retry"
                  data-task-id="${escapeHtml(task.task_id)}">重新创建 Attempt</button>
        </section>
      ` : ""}
      <section class="inspector-section">
        <h3>Attempt 历史</h3>
        ${attempts.length ? attempts.map(attemptCard).join("") : '<div class="list-card-detail">尚未创建 Attempt。</div>'}
      </section>
      <section class="inspector-section">
        <h3>工具调用</h3>
        ${tools.length ? tools.map(toolCard).join("") : '<div class="list-card-detail">没有工具调用记录。</div>'}
      </section>
      <section class="inspector-section">
        <h3>产物与审批</h3>
        ${artifacts.map(artifactCard).join("")}
        ${approvals.map(approvalCard).join("")}
        ${!artifacts.length && !approvals.length ? '<div class="list-card-detail">没有产物或审批记录。</div>' : ""}
      </section>
      ${task.error ? `
        <section class="inspector-section">
          <h3>诊断</h3>
          <div class="list-card">
            <div class="list-card-top"><span>${escapeHtml(task.error.code)}</span></div>
            <div class="list-card-detail">${escapeHtml(task.error.message)}${task.error.retryable ? " · 可重试" : ""}</div>
          </div>
        </section>
      ` : ""}
    </div>
  `;
}

function approvalPanel(task, approval) {
  return `
    <section class="inspector-section">
      <h3>人工门禁</h3>
      <div class="approval-box">
        <p>${escapeHtml(approval.reason || "该任务需要人工确认。")}</p>
        <div class="approval-actions">
          <button class="button button-primary"
                  data-task-action="approve"
                  data-task-id="${escapeHtml(task.task_id)}">通过</button>
          <button class="button button-danger"
                  data-task-action="reject"
                  data-task-id="${escapeHtml(task.task_id)}">驳回</button>
        </div>
      </div>
    </section>
  `;
}

function attemptCard(attempt) {
  return `
    <div class="list-card">
      <div class="list-card-top">
        <span>Attempt ${attempt.attempt_no}</span>
        <span class="status-badge status-${statusClass(attempt.status)}">${escapeHtml(statusLabel(attempt.status))}</span>
      </div>
      <div class="list-card-detail">
        ${escapeHtml(attempt.attempt_id)} · ${escapeHtml(formatDuration(attempt.duration_ms || 0))}
        ${attempt.error ? `<br>${escapeHtml(attempt.error.code)}: ${escapeHtml(attempt.error.message)}` : ""}
      </div>
    </div>
  `;
}

function toolCard(tool) {
  return `
    <div class="list-card">
      <div class="list-card-top">
        <span>${escapeHtml(tool.tool_name)}</span>
        <span class="status-badge status-${statusClass(tool.status)}">${escapeHtml(statusLabel(tool.status))}</span>
      </div>
      <div class="list-card-detail">
        ${escapeHtml(tool.tool_call_id)}${tool.duration_ms !== undefined ? ` · ${escapeHtml(formatDuration(tool.duration_ms))}` : ""}
      </div>
    </div>
  `;
}

function artifactCard(artifact) {
  return `
    <div class="list-card">
      <div class="list-card-top">
        <span>${escapeHtml(artifact.deliverable_id)}</span>
        <span class="status-badge status-${artifact.validation_status === "VALID" ? "succeeded" : "pending"}">${escapeHtml(statusLabel(artifact.validation_status))}</span>
      </div>
      <div class="list-card-detail">${escapeHtml(artifact.artifact_id)}<br>${escapeHtml(shortHash(artifact.content_hash))}</div>
    </div>
  `;
}

function approvalCard(approval) {
  return `
    <div class="list-card">
      <div class="list-card-top">
        <span>审批 ${escapeHtml(approval.approval_id)}</span>
        <span class="status-badge status-${statusClass(approval.status)}">${escapeHtml(statusLabel(approval.status))}</span>
      </div>
      <div class="list-card-detail">${escapeHtml(approval.reason || "无备注")}${approval.resolved_by ? ` · ${escapeHtml(approval.resolved_by)}` : ""}</div>
    </div>
  `;
}

async function createRun() {
  const button = elements.createRunButton;
  button.disabled = true;
  try {
    updateScenarioAvailability();
    const snapshot = await api("/api/v1/runs", {
      method: "POST",
      body: JSON.stringify({
        profile_id: elements.profileSelect.value,
        scenario: elements.scenarioSelect.value,
      }),
    });
    await refreshRuns({ selectId: snapshot.run.id });
    showToast(`已创建 ${shortRunId(snapshot.run.id)}`);
  } finally {
    button.disabled = false;
  }
}

async function performRunAction(action) {
  if (!state.selectedRunId) return;
  if (action === "cancel" && !window.confirm("确定取消当前 Run？")) return;
  await api(`/api/v1/runs/${encodeURIComponent(state.selectedRunId)}/actions`, {
    method: "POST",
    body: JSON.stringify({ action, reason: `UI ${action}` }),
  });
  showToast(`操作已提交：${action}`);
  scheduleRefresh(80);
}

async function performTaskAction(taskId, action) {
  if (!state.selectedRunId) return;
  let reason = `UI ${action}`;
  if (action === "reject") {
    reason = window.prompt("请输入驳回理由：", "验证证据不完整") || "人工驳回";
  }
  await api(
    `/api/v1/runs/${encodeURIComponent(state.selectedRunId)}/tasks/${encodeURIComponent(taskId)}/actions`,
    {
      method: "POST",
      body: JSON.stringify({ action, reason }),
    },
  );
  showToast(
    action === "retry"
      ? "已请求重新尝试"
      : action === "approve"
        ? "审批已通过"
        : "审批已驳回",
  );
  scheduleRefresh(80);
}

async function refreshSnapshot() {
  if (!state.selectedRunId) return;
  try {
    const snapshot = await api(
      `/api/v1/runs/${encodeURIComponent(state.selectedRunId)}`,
    );
    state.liveSnapshot = snapshot;
    state.currentSeq = snapshot.run.snapshot_seq;
    if (state.replayAt === null) {
      state.snapshot = snapshot;
      renderAll();
    }
    renderRuns();
    if (terminalStatuses.has(snapshot.run.status)) {
      closeStream();
      stopPolling();
      setStreamState("closed", "已结束");
    }
  } catch (error) {
    handleError(error);
  }
}

function scheduleRefresh(delay = 160) {
  window.clearTimeout(state.refreshTimer);
  state.refreshTimer = window.setTimeout(async () => {
    await refreshSnapshot();
    if (state.activeTab === "timeline") await loadEvents();
    if (state.activeTab === "postmortem") await loadPostmortem();
  }, delay);
}

function connectStream() {
  closeStream();
  if (!state.selectedRunId) return;
  setStreamState("running", "正在连接");
  const source = new EventSource(
    `/api/v1/runs/${encodeURIComponent(state.selectedRunId)}/stream?after_seq=${state.currentSeq}`,
  );
  state.eventSource = source;
  source.onopen = () => {
    setStreamState("running", "实时连接");
  };
  source.addEventListener("run-event", (event) => {
    try {
      const payload = JSON.parse(event.data);
      state.currentSeq = Math.max(state.currentSeq, payload.seq);
      if (state.replayAt === null) {
        scheduleRefresh(100);
      } else {
        refreshLiveSnapshotOnly();
      }
    } catch (error) {
      console.error(error);
    }
  });
  source.onerror = () => {
    if (source.readyState === EventSource.CLOSED) {
      closeStream();
      setStreamState("closed", "连接已结束");
    } else {
      setStreamState("degraded", "已降级，正在重连");
      startPolling();
    }
  };
}

async function refreshLiveSnapshotOnly() {
  if (!state.selectedRunId) return;
  try {
    state.liveSnapshot = await api(
      `/api/v1/runs/${encodeURIComponent(state.selectedRunId)}`,
    );
    state.currentSeq = state.liveSnapshot.run.snapshot_seq;
    elements.replayRange.max = String(state.liveSnapshot.run.snapshot_seq);
  } catch (error) {
    console.error(error);
  }
}

function closeStream() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
}

function startPolling() {
  if (state.pollTimer) return;
  state.pollTimer = window.setInterval(async () => {
    await refreshSnapshot();
    if (state.activeTab === "timeline") await loadEvents();
  }, 1400);
}

function stopPolling() {
  if (state.pollTimer) {
    window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

function setStreamState(kind, label) {
  state.streamState = kind;
  elements.streamState.className = `stream-state ${kind}`;
  elements.streamState.innerHTML = `<span class="connection-dot"></span><span>${escapeHtml(label)}</span>`;
}

async function loadEvents(force = false) {
  if (!state.selectedRunId) return;
  if (!force && state.events.length && state.events.at(-1)?.seq === state.currentSeq) {
    renderTimeline();
    return;
  }
  const data = await api(
    `/api/v1/runs/${encodeURIComponent(state.selectedRunId)}/events?after_seq=0&limit=5000`,
  );
  state.events = data.events || [];
  renderTimeline();
}

function renderTimeline() {
  const events = state.events.slice().reverse();
  if (!events.length) {
    elements.eventTimeline.innerHTML =
      '<div class="inspector-empty">该 Run 尚无事件。</div>';
    return;
  }
  elements.eventTimeline.innerHTML = events
    .map((event) => {
      const payload = Object.keys(event.payload || {}).length
        ? `<div class="event-payload">${escapeHtml(JSON.stringify(event.payload, null, 2))}</div>`
        : "";
      return `
        <article class="event-item severity-${escapeHtml(event.severity)}">
          <div class="event-seq">#${event.seq}</div>
          <div class="event-rail"></div>
          <div class="event-body">
            <div class="event-type">${escapeHtml(event.type)}</div>
            <div class="event-context">
              <span>${escapeHtml(formatTime(event.occurred_at))}</span>
              <span>${escapeHtml(event.actor.kind)}:${escapeHtml(event.actor.id)}</span>
              ${event.task_id ? `<span>${escapeHtml(event.task_id)}</span>` : ""}
            </div>
            ${payload}
          </div>
        </article>
      `;
    })
    .join("");
  updateReplayControls();
}

function updateReplayControls() {
  const maxSeq = state.liveSnapshot?.run.snapshot_seq || state.currentSeq || 1;
  elements.replayRange.max = String(Math.max(1, maxSeq));
  const current = state.replayAt ?? maxSeq;
  elements.replayRange.value = String(Math.max(1, current));
  elements.replayRangeLabel.textContent = `seq ${elements.replayRange.value}`;
  elements.replayBanner.classList.toggle("hidden", state.replayAt === null);
  if (state.replayAt !== null) {
    elements.replaySeq.textContent = `seq ${state.replayAt}`;
  }
}

async function loadReplay(seq) {
  if (!state.selectedRunId) return;
  const snapshot = await api(
    `/api/v1/runs/${encodeURIComponent(state.selectedRunId)}?at_seq=${seq}`,
  );
  state.replayAt = seq;
  state.snapshot = snapshot;
  renderHeader();
  renderMetrics();
  renderFlow();
  updateReplayControls();
  showToast(`已重建 seq ${seq} 的历史快照`);
}

async function exitReplay() {
  if (!state.selectedRunId) return;
  state.replayAt = null;
  await refreshSnapshot();
  await loadEvents(true);
  renderAll();
}

function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".tab").forEach((button) => {
    button.classList.toggle("active", button.dataset.tab === tab);
  });
  elements.overviewPanel.classList.toggle("active", tab === "overview");
  elements.timelinePanel.classList.toggle("active", tab === "timeline");
  elements.postmortemPanel.classList.toggle("active", tab === "postmortem");
  if (tab === "timeline") {
    loadEvents(true).catch(handleError);
  } else if (tab === "postmortem") {
    loadPostmortem().catch(handleError);
  } else {
    requestAnimationFrame(updateEdges);
  }
  syncLocation();
}

function syncLocation() {
  const params = new URLSearchParams();
  if (state.selectedRunId) params.set("run", state.selectedRunId);
  if (state.activeTab !== "overview") params.set("tab", state.activeTab);
  const query = params.toString();
  window.history.replaceState(null, "", query ? `?${query}` : window.location.pathname);
}

async function loadPostmortem() {
  if (!state.selectedRunId) {
    elements.postmortemContent.innerHTML = `
      <div class="panel-card empty-state">
        <div class="empty-icon">◇</div>
        <h2>选择一条 Run 查看复盘</h2>
        <p>复盘报告由事件账本计算得出，不会重新执行副作用。</p>
      </div>
    `;
    return;
  }
  const report = await api(
    `/api/v1/runs/${encodeURIComponent(state.selectedRunId)}/report`,
  );
  state.report = report;
  elements.postmortemContent.innerHTML = renderReport(report);
}

function renderReport(report) {
  const actual = report.actual;
  const metrics = report.metrics;
  const profile = state.profiles.find(
    (item) => item.id === state.liveSnapshot?.run.profile_id,
  );
  return `
    <div class="report-hero">
      <div>
        <div class="section-label">Postmortem / Event-derived</div>
        <h2>${escapeHtml(profile?.display_name || state.liveSnapshot?.run.profile_id || "Workflow Run")}</h2>
        <p>${escapeHtml(report.run_id)} · ${report.event_range.count} 条事件 · seq ${report.event_range.first_seq}–${report.event_range.last_seq}</p>
      </div>
      <button class="button button-secondary" data-export-report>导出报告 JSON</button>
    </div>
    <div class="report-grid">
      <article class="report-card">
        <h3>执行结果</h3>
        ${reportStat("最终状态", statusLabel(actual.status))}
        ${reportStat("总耗时", formatDuration(actual.duration_ms))}
        ${reportStat("任务完成", `${actual.completed}/${actual.task_count}`)}
        ${reportStat("失败任务", actual.failed)}
        ${reportStat("重试次数", actual.retried)}
        ${reportStat("人工介入", actual.human_interventions)}
      </article>
      <article class="report-card">
        <h3>观测指标</h3>
        ${reportStat("执行耗时", formatDuration(metrics.execution_ms))}
        ${reportStat("审批等待", formatDuration(metrics.approval_wait_ms))}
        ${reportStat("Token 输入", metrics.token_input)}
        ${reportStat("Token 输出", metrics.token_output)}
        ${reportStat("预估成本", metrics.estimated_cost === null ? "未知" : metrics.estimated_cost)}
      </article>
      <article class="report-card">
        <h3>关键路径</h3>
        <div class="critical-path">
          ${report.critical_path
            .map(
              (taskId) =>
                `<span class="path-node">${escapeHtml(taskId)}</span>`,
            )
            .join('<span class="path-arrow">→</span>')}
        </div>
      </article>
    </div>
    <div class="report-grid">
      <article class="report-card">
        <h3>发现与优化建议</h3>
        ${report.findings
          .map(
            (finding) => `
              <div class="finding">
                <div class="finding-top">
                  <span>${escapeHtml(finding.id)}</span>
                  <span class="status-badge status-${finding.severity === "critical" ? "failed" : finding.severity === "warning" ? "waiting_approval" : "running"}">${escapeHtml(finding.severity)}</span>
                </div>
                <p>${escapeHtml(finding.summary)}</p>
                <p><strong>行动：</strong>${escapeHtml(finding.action)}</p>
              </div>
            `,
          )
          .join("")}
      </article>
      <article class="report-card">
        <h3>产物谱系</h3>
        ${
          report.artifact_lineage.length
            ? report.artifact_lineage
                .map(
                  (artifact) => `
                    <div class="report-stat">
                      <span>${escapeHtml(artifact.producer_task_id)} → ${escapeHtml(artifact.artifact_id)}</span>
                      <strong>${escapeHtml(shortHash(artifact.content_hash))}</strong>
                    </div>
                  `,
                )
                .join("")
            : '<div class="list-card-detail">该 Run 没有产物。</div>'
        }
      </article>
      <article class="report-card">
        <h3>计划版本</h3>
        ${reportStat("PlanRevision", report.plan.revision_id)}
        ${reportStat("Plan Hash", shortHash(report.plan.hash))}
        ${reportStat("生成时间", formatTime(report.generated_at))}
      </article>
    </div>
  `;
}

function reportStat(label, value) {
  return `<div class="report-stat"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`;
}

function exportReport() {
  if (!state.report) return;
  const blob = new Blob([`${JSON.stringify(state.report, null, 2)}\n`], {
    type: "application/json;charset=utf-8",
  });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `${state.report.run_id}-postmortem.json`;
  anchor.click();
  URL.revokeObjectURL(url);
}

function handleError(error) {
  console.error(error);
  showToast(error.message || String(error), true);
}

function showToast(message, isError = false) {
  elements.toast.textContent = message;
  elements.toast.classList.toggle("error", isError);
  elements.toast.classList.add("visible");
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => {
    elements.toast.classList.remove("visible");
  }, 2800);
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => {
    return {
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[character];
  });
}

function cssEscape(value) {
  if (window.CSS?.escape) return CSS.escape(value);
  return String(value).replace(/[^a-zA-Z0-9_-]/g, "\\$&");
}

function statusClass(status) {
  return String(status || "neutral").toLowerCase();
}

function statusLabel(status) {
  return statusLabels[status] || status;
}

function shortRunId(runId) {
  if (!runId) return "—";
  const parts = String(runId).split("_");
  return parts.length > 1 ? `Run ${parts.at(-1)}` : runId;
}

function shortHash(hash) {
  if (!hash) return "—";
  return `${String(hash).slice(0, 18)}…`;
}

function formatTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(date);
}

function elapsedMs(startedAt, endedAt) {
  if (!startedAt) return 0;
  const start = new Date(startedAt).getTime();
  const end = endedAt ? new Date(endedAt).getTime() : Date.now();
  if (Number.isNaN(start) || Number.isNaN(end)) return 0;
  return Math.max(0, end - start);
}

function formatDuration(ms) {
  const value = Number(ms) || 0;
  if (value < 1000) return `${value} ms`;
  if (value < 60_000) return `${(value / 1000).toFixed(1)} s`;
  const minutes = Math.floor(value / 60_000);
  const seconds = Math.round((value % 60_000) / 1000);
  return `${minutes}m ${seconds}s`;
}

function clamp(value, minimum, maximum) {
  return Math.max(minimum, Math.min(maximum, Number(value) || 0));
}
