import {api} from "./api.js";

const $ = (id) => document.getElementById(id);
const ui = {
  sessions: $("sessions"), prompt: $("prompt"), submit: $("send"), create: $("new-session"),
  refresh: $("refresh"), notice: $("notice"), empty: $("empty"), messages: $("messages"),
  approval: $("approval"), approve: $("approve"), deny: $("deny"),
};
const statuses = {
  idle: "就绪", allow: "已回复", achieved: "目标达成", failed: "目标未达成",
  defer: "等待后台结果", limit: "达到回合上限", error: "处理失败",
  interrupted: "等待审批", running: "处理中", command: "命令完成",
};
const state = {ready: false, busy: false, current: null, sessions: [], pollTimer: null};

function setNotice(message = "", error = false) {
  ui.notice.hidden = !message;
  ui.notice.textContent = message;
  ui.notice.classList.toggle("error", error);
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function renderSessions() {
  ui.sessions.replaceChildren();
  if (!state.sessions.length) {
    ui.sessions.append(node("p", state.ready ? "暂无保存的会话" : "连接后可查看会话", "placeholder"));
    return;
  }
  for (const session of state.sessions) {
    const button = node("button", session.title);
    button.type = "button";
    button.title = session.title;
    button.disabled = state.busy;
    if (session.thread_id === state.current?.thread_id) button.setAttribute("aria-current", "true");
    button.addEventListener("click", () => perform(async () => {
      selectSession(await api.detail(session.thread_id));
      closeSidebar();
    }));
    ui.sessions.append(button);
  }
}

function renderMessages() {
  const messages = state.current?.messages || [];
  ui.empty.hidden = Boolean(messages.length || state.current?.pending_approval);
  ui.messages.hidden = !messages.length;
  ui.messages.replaceChildren();
  for (const message of messages) {
    const article = node("article", undefined, "message " + message.role);
    article.append(node("h2", message.role === "user" ? "你" : "AstraOps"));
    const blocks = message.content.split(/^\x60\x60\x60[^\n]*\n?/m);
    blocks.forEach((block, index) => {
      if (!block.trim()) return;
      if (index % 2 === 0) {
        article.append(node("p", block.trim()));
      } else {
        const pre = node("pre");
        pre.append(node("code", block.trimEnd()));
        article.append(pre);
      }
    });
    ui.messages.append(article);
  }
  if (messages.length) {
    const conversation = $("conversation");
    conversation.scrollTop = conversation.scrollHeight;
  }
}

function renderControls() {
  const session = state.current;
  const pending = session?.pending_approval;
  const canSubmit = state.ready && !state.busy && !pending && session?.status !== "defer";
  ui.prompt.disabled = !canSubmit;
  ui.submit.disabled = !canSubmit || !ui.prompt.value.trim();
  ui.create.disabled = !state.ready || state.busy;
  ui.refresh.disabled = state.busy;
  ui.approve.disabled = ui.deny.disabled = state.busy || !pending;
  ui.approval.hidden = !pending;
  if (pending) {
    $("approval-title").textContent = "审批 " + pending.tool;
    $("approval-reason").textContent = pending.reason;
    $("approval-args").textContent = JSON.stringify(pending.args, null, 2);
  }
  $("detail-title").textContent = session?.title || "—";
  $("detail-status").textContent = statuses[session?.status] || "—";
  $("detail-messages").textContent = session?.message_count ?? "—";
  $("detail-tokens").textContent = session ? session.tokens.toLocaleString() : "—";
  $("detail-goal").textContent = session?.goal || "—";
  $("turn-status").textContent = state.busy ? "正在处理…" : (statuses[session?.status] || "");
}

function selectSession(session, promote = false) {
  state.current = session;
  const index = state.sessions.findIndex((item) => item.thread_id === session.thread_id);
  if (promote || index < 0) {
    state.sessions = [session, ...state.sessions.filter((item) => item.thread_id !== session.thread_id)];
  } else {
    state.sessions[index] = session;
  }
  renderSessions();
  renderMessages();
  renderControls();
}

function applyTurn(result, promote) {
  selectSession(result.session, promote);
  const outcome = result.outcome;
  if (outcome && ["command", "error"].includes(outcome.status)) {
    setNotice(outcome.reply_text, outcome.status === "error");
  }
}

function schedulePoll() {
  window.clearTimeout(state.pollTimer);
  if (!state.ready || state.busy || state.current?.status !== "defer") return;
  state.pollTimer = window.setTimeout(() => perform(async () => {
    applyTurn(await api.poll(state.current.thread_id), false);
  }, {silentBusy: true}), 2400);
}

async function perform(action, {silentBusy = false} = {}) {
  if (state.busy) return false;
  state.busy = true;
  window.clearTimeout(state.pollTimer);
  if (!silentBusy) setNotice();
  renderControls();
  renderSessions();
  try {
    await action();
    return true;
  } catch (error) {
    if (!(silentBusy && error.code === "WORKSPACE_BUSY")) {
      setNotice(error.message || "无法连接服务，请刷新后重试。", true);
    }
    if (["STALE_APPROVAL", "APPROVAL_REQUIRED"].includes(error.code) && state.current) {
      try { selectSession(await api.detail(state.current.thread_id)); } catch { /* The refresh control remains available. */ }
    }
    return false;
  } finally {
    state.busy = false;
    renderControls();
    renderSessions();
    schedulePoll();
  }
}

async function refresh() {
  state.ready = false;
  const health = await api.health();
  state.ready = health.status === "ok";
  $("workspace").textContent = health.workspace || "本地";
  $("model").textContent = health.model_id || "模型未配置";
  $("version").textContent = "v" + health.version;
  $("connection").textContent = state.ready ? "本机已连接" : "等待配置";
  $("connection-dot").className = state.ready ? "ready" : "unavailable";
  if (!state.ready) {
    state.current = null;
    state.sessions = [];
    renderMessages();
    setNotice("请在服务端配置模型和 API Key，重启服务后刷新。", true);
    return;
  }
  state.sessions = (await api.sessions()).sessions;
  const currentID = state.current?.thread_id;
  const selected = state.sessions.find((item) => item.thread_id === currentID) || state.sessions[0];
  if (selected) {
    selectSession(await api.detail(selected.thread_id));
  } else {
    state.current = null;
    renderMessages();
  }
}

function closeSidebar() {
  $("shell").classList.remove("show-sidebar");
  $("toggle-sidebar").setAttribute("aria-expanded", "false");
}

$("toggle-sidebar").addEventListener("click", () => {
  const open = $("shell").classList.toggle("show-sidebar");
  $("toggle-sidebar").setAttribute("aria-expanded", String(open));
});

ui.create.addEventListener("click", async () => {
  const created = await perform(async () => selectSession(await api.create(), true));
  if (created) {
    closeSidebar();
    ui.prompt.focus();
  }
});
ui.refresh.addEventListener("click", () => perform(refresh));
ui.prompt.addEventListener("input", renderControls);

document.querySelectorAll("[data-prompt]").forEach((button) => {
  button.addEventListener("click", () => {
    if (ui.prompt.disabled) return;
    ui.prompt.value = button.dataset.prompt;
    renderControls();
    ui.prompt.focus();
  });
});

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const prompt = ui.prompt.value.trim();
  if (!prompt || ui.submit.disabled) return;
  await perform(async () => {
    if (!state.current) selectSession(await api.create(), true);
    const result = await api.chat(state.current.thread_id, prompt);
    ui.prompt.value = "";
    applyTurn(result, true);
  });
});

ui.prompt.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});

for (const [button, approved] of [[ui.approve, true], [ui.deny, false]]) {
  button.addEventListener("click", () => perform(async () => {
    const {thread_id: threadId, pending_approval: pending} = state.current;
    applyTurn(await api.approve(threadId, pending.id, approved), true);
  }));
}

closeSidebar();
if (!(await perform(refresh)) && !state.ready) {
  $("connection").textContent = "连接失败";
  $("connection-dot").className = "unavailable";
}
