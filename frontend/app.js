/* AstraOps Studio — Main Frontend State, Live Streaming Simulator, Workspace Watcher & API Connector */
(function () {
  "use strict";

  const { escapeHtml, renderMarkdown } = window.AstraMarkdown;
  const Loader = window.AstraWorkspaceLoader;

  const ENGINES_CATALOG = [
    { id: 0, key: "infra", name: "0. Infra 基座", desc: "跨平台 msvcrt/fcntl 文件锁 · 原子 JSON · WAL SQLite Checkpointer · 多模型工厂" },
    { id: 1, key: "bus", name: "1. AstraBus 总线引擎", desc: "EventBus (Pub/Sub + 拦截链) · IngressBus (ack/nack 唤醒队列) · MailboxBus (持久化信箱)" },
    { id: 2, key: "memory", name: "2. Memory 记忆引擎", desc: "Markdown+Frontmatter 落盘 · 临时作用域过滤 · 超阈值合并回滚 · 同步 BaseStore" },
    { id: 3, key: "workflow", name: "3. Workflow 扇出引擎", desc: "受信任注册表 · LangGraph Send 动态并发 · 语义键 JSONL Journal 断点续跑" },
    { id: 4, key: "goal", name: "4. Goal 独立裁判引擎", desc: "无工具独立 LLM 评估器 · allow/block/defer/achieved/failed/limit 六态决策" },
    { id: 5, key: "skills", name: "5. Skills 技能引擎", desc: "扫描 skills/*/SKILL.md · 目录摘要注入与 load_skill 两阶段按需加载" },
    { id: 6, key: "cron", name: "6. Cron 定时调度引擎", desc: "5 字段 Cron 表达式解析校验 · 持久化 .scheduled_tasks.json · 投递 IngressBus" },
    { id: 7, key: "compaction", name: "7. Compaction 5 级压缩", desc: "大输出落盘预览 → 预算 → Snip → Micro → Transcript 归档与摘要 (保护工具配对)" },
    { id: 8, key: "hooks_policy", name: "8. Policy 安全门禁", desc: "高危命令黑名单 · 工作区路径逃逸拦截 · MCP allow_tools 白名单与 confirm 审批" },
    { id: 9, key: "mcp", name: "9. MCP 协议引擎", desc: "真实 JSON-RPC 2.0 Stdio 子进程通信 · 工具分页发现 · 名称归一化与冲突检测" },
    { id: 10, key: "background", name: "10. Background 后台引擎", desc: "跨平台进程组异步命令执行 · 触发主图 defer 挂起 · 完成后投递 IngressBus 唤醒" },
    { id: 11, key: "task_worktree", name: "11. Task DAG & Worktree", desc: "持久化任务图与依赖环检测 · 任务绑定独立 Git Worktree · EventBus 事件解耦" },
    { id: 12, key: "team", name: "12. Team 多智能体引擎", desc: "基于 create_agent 的独立 Teammate 线程 · MailboxBus 通信与计划审批网关" },
    { id: 13, key: "main_graph", name: "13. MainAgentGraph 主图", desc: "8 节点核心闭环 + Subagent 轻量子代理 + Token 级流式输出" },
  ];

  const state = {
    mode: "sandbox", // 'sandbox' | 'workspace' | 'api'
    apiBase: "http://127.0.0.1:8000",
    streaming: true,
    busy: false,
    activeView: "chat",
    memFilter: "all",
    activeThreadId: "default",
    dirHandle: null,
    watchTimer: null,
    lastWorkspaceFingerprint: "",
    diskTracesByThread: {},
    localSessions: {},
    localMessagesByThread: {},
    localTracesByThread: {},
    localTokenDeltaByThread: {},
    localTasks: [],
    contextChars: 4820,
    sessions: {
      default: {
        id: "default",
        status: "allow",
        tokens: 7494,
        goal: null,
        messages: [
          {
            id: "welcome_u",
            role: "user",
            content: "介绍一下当前 AstraOps 运行时的核心架构与前端可用能力。",
          },
          {
            id: "welcome_a",
            role: "assistant",
            meta: { turns: 1, tokens: 1280, durationMs: 640 },
            toolCalls: [
              {
                name: "glob",
                argsText: '{"pattern": "backend/agent/src/**/*.py"}',
                resultText: "backend/agent/src/host/runtime.py\nbackend/agent/src/graphs/main_graph.py\nbackend/agent/src/engines/bus/__init__.py\n... (20 modules)",
                durationMs: 12,
                status: "ALLOW",
              },
            ],
            content:
              "## AstraOps 控制台已就绪\n\n当前前端零侵入挂载在 `frontend/` 目录下（**未修改任何后端代码**），支持三种工作模式：\n\n| 模式 | 数据来源 | 适用场景 |\n|---|---|---|\n| **⚡ 交互沙箱演示** | 前端内置 13 引擎状态机模拟 | 即点即试流式 Markdown、`/goal` 独立裁判回环、`interrupt()` 权限审批、Workflow `Send` 并发 |\n| **📂 绑定本地 Workspace** | 直接读取并实时监听 `workspace/` | 零后端改动，实时可视化你在 CLI 中跑出的 `.agent/traces`、`.transcripts`、`.memory`、`.tasks` |\n| **🔌 Backend API** | 连接未来扩展的 HTTP/SSE 服务 | 前后端全双工在线执行 |\n\n```python\n# 你可以在上方点击「📂 绑定本地 Workspace」选择 AstraOps/workspace 目录\n# 即可直接加载你刚刚用 DeepSeek 跑出的真实记忆与 300+ 条调用链事件！\n```",
          },
        ],
      },
    },
    traces: [
      { seq: 1, topic: "user.prompt_submit", source: "host", ts: Date.now() / 1000 - 2, payload: { query: "介绍一下当前 AstraOps 运行时的核心架构" } },
      { seq: 2, topic: "graph.ingest", source: "main_graph", ts: Date.now() / 1000 - 1.9, payload: { count: 0, kinds: [] } },
      { seq: 3, topic: "graph.context", source: "main_graph", ts: Date.now() / 1000 - 1.8, payload: { messages: 2, chars: 4820, compacted: false } },
      { seq: 4, topic: "llm.request", source: "main_graph", ts: Date.now() / 1000 - 1.6, payload: { turn: 1, tools_count: 28, messages_count: 3 } },
      { seq: 5, topic: "policy.decision", source: "permission_gate", ts: Date.now() / 1000 - 1.1, payload: { tool: "glob", action: "allow", reason: "" } },
      { seq: 6, topic: "tool.executed", source: "main_graph", ts: Date.now() / 1000 - 1.0, payload: { tool: "glob", duration_ms: 12, preview: "backend/agent/src/host/runtime.py..." } },
      { seq: 7, topic: "llm.response", source: "main_graph", ts: Date.now() / 1000 - 0.3, payload: { duration_ms: 640, tokens: 1280, tool_calls: [] } },
      { seq: 8, topic: "graph.turn_end", source: "main_graph", ts: Date.now() / 1000 - 0.1, payload: { status: "allow", turns: 1, tokens: 1280 } },
    ],
    busIngress: [
      { id: "ing_demo01", kind: "cron.fired", status: "acked", content: "[Scheduled] Check test suite status" },
    ],
    busMailbox: [
      { from: "auditor-1", to: "lead", type: "message", content: "Completed security scan on task_a102; 0 critical issues." },
    ],
    memories: [
      { filename: "astraops-architecture.md", name: "AstraOps 架构总览：基座 + 13 引擎", type: "project", description: "基于 LangChain 1.x + LangGraph 1.x 的模块化运行时", body: "包含 infra 基座、AstraBus 三通道总线、Memory、Workflow Send 子图、Goal 独立裁判等 13 个解耦引擎。" },
      { filename: "user-preference-mono.md", name: "终端与正文输出偏好", type: "user", description: "模型正文保持无彩色清爽排版，系统调用链保留语义高亮", body: "模型 Markdown 输出仅保留标题、粗体、表格和代码块排版结构，不涂彩色语法背景。" },
      { filename: "sync-disk-resilience.md", name: "同步盘文件句柄退避策略", type: "feedback", description: "BaiduSyncdisk 下高频追加 JSONL 需采用 append_line_resilient", body: "通过短退避重试和订阅者异常隔离避免同步软件短暂锁句柄导致主图中断。" },
    ],
    tasks: [
      { id: "task_10a8f101", subject: "拆解四大引擎为 13 个独立子引擎", description: "剥离教学壳，独立切出 AstraBus 总线引擎", status: "completed", owner: "lead", blockedBy: [], worktree: null },
      { id: "task_20b9c202", subject: "构建前端 HTML 控制台 (frontend/)", description: "支持流式 Markdown、拓扑动画与本地 Workspace 实时映射", status: "in_progress", owner: "frontend-agent", blockedBy: ["task_10a8f101"], worktree: "ui-console" },
      { id: "task_30c7d303", subject: "挂载可选 FastAPI / SSE 接口适配器", description: "在保持核心引擎不动的前提下暴露 HTTP 流式接口", status: "pending", owner: null, blockedBy: ["task_20b9c202"], worktree: null },
    ],
    crons: [
      { id: "cron_9f12a0", cron: "*/30 * * * *", prompt: "巡检后台测试状态并汇总异常", durable: true },
    ],
    skills: [
      { name: "agent-builder", description: "构建最小化与模块化自治 Agent 的设计规范与模板" },
      { name: "code-review", description: "覆盖正确性、安全性、性能与可维护性的对抗式代码审查流程" },
      { name: "mcp-builder", description: "开发并连接 JSON-RPC 2.0 Stdio MCP 工具服务器" },
      { name: "pdf", description: "PDF 文档文本提取、结构解析与合并生成技能" },
    ],
    mcps: [
      { server: "local-stdio-demo", tool: "mcp__demo__safe_echo", policy: "ALLOW" },
      { server: "local-stdio-demo", tool: "mcp__demo__deploy_prod", policy: "CONFIRM (interrupt)" },
    ],
    workflowDims: [
      { dim: "correctness", status: "idle", finding: "未运行", verified: null },
      { dim: "security", status: "idle", finding: "未运行", verified: null },
      { dim: "performance", status: "idle", finding: "未运行", verified: null },
      { dim: "style", status: "idle", finding: "未运行", verified: null },
    ],
    pendingInterruptResolver: null,
  };

  const $ = (id) => document.getElementById(id);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function currentSession() {
    if (!state.sessions[state.activeThreadId]) {
      state.sessions[state.activeThreadId] = {
        id: state.activeThreadId,
        status: "idle",
        tokens: 0,
        goal: null,
        messages: [],
      };
    }
    return state.sessions[state.activeThreadId];
  }

  function appendLocalMessage(sess, msg) {
    sess.messages.push(msg);
    if (!state.localMessagesByThread[sess.id]) {
      state.localMessagesByThread[sess.id] = [];
    }
    state.localMessagesByThread[sess.id].push(msg);
  }

  function addLocalTokens(sess, delta) {
    sess.tokens = (sess.tokens || 0) + delta;
    state.localTokenDeltaByThread[sess.id] = (state.localTokenDeltaByThread[sess.id] || 0) + delta;
  }

  function syncActiveSessionTraces() {
    const tid = state.activeThreadId;
    const diskEvs = state.diskTracesByThread[tid];
    const localEvs = state.localTracesByThread[tid] || [];
    if (diskEvs || state.localSessions[tid]) {
      state.traces = [...(diskEvs || []), ...localEvs];
    }
  }

  function pushTrace(topic, source, payload) {
    const ev = {
      seq: state.traces.length + 1,
      ts: Date.now() / 1000,
      topic,
      source,
      payload: payload || {},
    };
    state.traces.push(ev);
    const tid = state.activeThreadId;
    if (!state.localTracesByThread[tid]) {
      state.localTracesByThread[tid] = [];
    }
    state.localTracesByThread[tid].push(ev);
    renderInspector();
    highlightGraphNodeByTopic(topic);
  }

  function highlightGraphNodeByTopic(topic) {
    const map = {
      "graph.ingest": "ingest_events",
      "graph.context": "prepare_context",
      "llm.request": "call_model",
      "llm.response": "call_model",
      "policy.decision": "permission_gate",
      "tool.start": "execute_tools",
      "tool.executed": "execute_tools",
      "goal.evaluating": "goal_evaluate",
      "goal.status": "goal_evaluate",
      "memory.stored": "extract_memory",
      "graph.turn_end": "extract_memory",
    };
    const target = map[topic];
    if (!target) return;
    document.querySelectorAll(".lg-node").forEach((el) => {
      if (el.dataset.node === target) {
        el.classList.add("active");
        el.classList.remove("done");
      } else if (el.classList.contains("active")) {
        el.classList.remove("active");
        el.classList.add("done");
      }
    });
  }

  /* ================= Rendering Functions ================= */

  function renderAll() {
    renderTopbarAndGoal();
    renderSessionsList();
    renderChat();
    renderInspector();
    renderEngineOverview();
    renderWorkflowGrid();
    renderTasksGrid();
    renderMemoryView();
    renderServicesView();
  }

  function renderTopbarAndGoal() {
    const sess = currentSession();
    $("topTokenCount").textContent = Number(sess.tokens || 0).toLocaleString();
    $("badgeMsgCount").textContent = String(sess.messages.length);
    $("badgeTaskCount").textContent = String(state.tasks.length);
    $("badgeMemCount").textContent = String(state.memories.length);
    $("badgeSvcCount").textContent = String(state.skills.length + state.crons.length + state.mcps.length);

    const dot = $("runtimeStatusDot");
    dot.className = "status-dot" + (state.busy ? " running" : sess.status === "interrupted" ? " interrupted" : "");

    const goalBadge = $("goalBadge");
    const goalTxt = $("goalConditionText");
    if (sess.goal && sess.goal.active) {
      goalBadge.className = "badge " + (sess.goal.status || "armed");
      goalBadge.textContent = (sess.goal.status || "ARMED").toUpperCase();
      goalTxt.textContent = sess.goal.condition;
    } else if (sess.goal && sess.goal.achieved) {
      goalBadge.className = "badge achieved";
      goalBadge.textContent = "ACHIEVED";
      goalTxt.textContent = `✔ ${sess.goal.condition}`;
    } else {
      goalBadge.className = "badge idle";
      goalBadge.textContent = "NO GOAL";
      goalTxt.textContent = "未设置活跃目标（点击下方按钮或在输入框使用 /goal 设置可验证条件）";
    }
  }

  function renderSessionsList() {
    const container = $("sessionList");
    const ids = Object.keys(state.sessions);
    container.innerHTML = ids
      .map((tid) => {
        const s = state.sessions[tid];
        const lastMsg = s.messages[s.messages.length - 1];
        const preview = lastMsg ? (lastMsg.content || "[工具调用]").replace(/\s+/g, " ").slice(0, 38) : "(空会话)";
        const stBadge = s.status || "idle";
        return (
          `<button type="button" class="session-item ${tid === state.activeThreadId ? "active" : ""}" data-tid="${escapeHtml(tid)}">` +
            `<div class="session-item-top">` +
              `<span class="mono">${escapeHtml(tid)}</span>` +
              `<span class="badge ${stBadge === "achieved" || stBadge === "allow" ? "achieved" : stBadge === "interrupted" ? "block" : "idle"}">${escapeHtml(stBadge)}</span>` +
            `</div>` +
            `<div class="session-item-sub">${s.messages.length} msgs · ${Number(s.tokens || 0).toLocaleString()} tok · ${escapeHtml(preview)}</div>` +
          `</button>`
        );
      })
      .join("");

    container.querySelectorAll(".session-item").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeThreadId = btn.dataset.tid;
        syncActiveSessionTraces();
        renderAll();
      });
    });
  }

  function renderChat() {
    const sess = currentSession();
    const box = $("chatScroll");
    if (!sess.messages.length) {
      box.innerHTML = `<div style="margin:auto;text-align:center;color:var(--text-muted);padding:40px;">当前会话 <code>${escapeHtml(sess.id)}</code> 暂无消息，在下方输入指令开始执行。</div>`;
      return;
    }

    box.innerHTML = sess.messages
      .map((m) => {
        if (m.role === "user") {
          return `<div class="msg-row msg-user"><div class="msg-user-bubble">${escapeHtml(m.content)}</div></div>`;
        }
        if (m.role === "interrupt") {
          const resolvedHtml = m.resolved
            ? `<div style="margin-top:8px;font-size:12px;color:var(--text-secondary);">已处理：<strong>${m.approved ? "✔ 用户批准执行" : "✖ 用户拒绝执行"}</strong></div>`
            : `<div style="display:flex;gap:8px;margin-top:10px;">` +
                `<button type="button" class="btn btn-success btn-approve-intr" data-mid="${escapeHtml(m.id)}">✔ 批准并继续 (Command resume=True)</button>` +
                `<button type="button" class="btn btn-danger btn-reject-intr" data-mid="${escapeHtml(m.id)}">✖ 拒绝执行 (resume=False)</button>` +
              `</div>`;
          return (
            `<div class="msg-row">` +
              `<div class="interrupt-card">` +
                `<div class="interrupt-title">🛡 Human-in-the-Loop 权限拦截 (LangGraph interrupt)</div>` +
                `<div style="font-size:12.5px;margin-bottom:6px;">工具：<code class="mono">${escapeHtml(m.tool)}</code> — ${escapeHtml(m.reason)}</div>` +
                `<pre class="md-pre" style="background:var(--bg-app);border-radius:6px;padding:8px 10px;">${escapeHtml(m.argsJson)}</pre>` +
                resolvedHtml +
              `</div>` +
            `</div>`
          );
        }
        if (m.role === "goal") {
          const cls = m.met ? "achieved" : "block";
          const title = m.met ? "🏆 独立 Goal 裁判结论：ACHIEVED（目标达成）" : m.failed ? "✖ 独立 Goal 裁判结论：FAILED" : "🔄 独立 Goal 裁判结论：BLOCK（证据不足，自动打回主循环续跑）";
          return (
            `<div class="msg-row">` +
              `<div class="goal-verdict-card ${cls}">` +
                `<div style="flex:1;">` +
                  `<div style="font-weight:700;font-size:12.5px;margin-bottom:3px;">${title}</div>` +
                  `<div style="font-size:12.5px;color:var(--text-prose);">${escapeHtml(m.reason)}</div>` +
                `</div>` +
              `</div>` +
            `</div>`
          );
        }

        // Assistant message
        const toolsHtml =
          m.toolCalls && m.toolCalls.length
            ? `<div class="tool-calls-stack">` +
              m.toolCalls
                .map((tc) => {
                  const dur = tc.durationMs != null ? ` · ${tc.durationMs}ms` : "";
                  const tagCls = tc.status === "DENY" ? "deny" : "allow";
                  return (
                    `<details class="inline-tool-pill">` +
                      `<summary>` +
                        `<span class="pill-dot"></span>` +
                        `<span class="mono">▶ ${escapeHtml(tc.name)}</span>` +
                        `<span style="color:var(--text-muted);font-size:11px;">${escapeHtml((tc.argsText || "").replace(/\s+/g, " ").slice(0, 52))}${dur}</span>` +
                        `<span class="pill-tag ${tagCls}">${escapeHtml(tc.status || "ALLOW")}</span>` +
                      `</summary>` +
                      `<pre class="pill-body">Args:\n${escapeHtml(tc.argsText || "{}")}\n\nResult:\n${escapeHtml(tc.resultText || "(running...)")}</pre>` +
                    `</details>`
                  );
                })
                .join("") +
              `</div>`
            : "";

        const metaRight = m.meta
          ? `${m.meta.durationMs ? m.meta.durationMs + "ms · " : ""}${m.meta.tokens ? "+" + Number(m.meta.tokens).toLocaleString() + " tok" : ""}`
          : m.streaming
          ? "● streaming..."
          : "";

        const mdHtml = m.content ? renderMarkdown(m.content, { streamingCursor: Boolean(m.streaming) }) : m.streaming ? `<span class="stream-caret">▍</span>` : "";

        return (
          `<div class="msg-row">` +
            `<div class="msg-assistant-card">` +
              `<div class="msg-assistant-head">` +
                `<span>✦ AstraOps</span>` +
                `<span class="mono">${escapeHtml(metaRight)}</span>` +
              `</div>` +
              toolsHtml +
              `<div class="md-prose">${mdHtml}</div>` +
            `</div>` +
          `</div>`
        );
      })
      .join("");

    box.scrollTop = box.scrollHeight;
  }

  function renderInspector() {
    const list = $("callchainList");
    const recent = state.traces.slice(-60);
    list.innerHTML = recent
      .map((ev, idx) => {
        const t = ev.topic || "";
        const cls = t.startsWith("llm.") ? "llm" : t.startsWith("tool.") ? "tool" : t.startsWith("policy.") ? "policy" : t.startsWith("goal.") ? "goal" : t === "graph.turn_end" ? "end" : "";
        const p = ev.payload || {};
        let summary = "";
        if (t === "user.prompt_submit") summary = String(p.query || "").slice(0, 70);
        else if (t === "graph.context") summary = `messages=${p.messages} · chars=${p.chars}${p.compacted ? " [COMPACTED]" : ""}`;
        else if (t === "llm.request") summary = `turn=#${p.turn} · tools=${p.tools_count}`;
        else if (t === "llm.response") summary = `${p.duration_ms || 0}ms · +${p.tokens || 0} tok ${p.tool_calls && p.tool_calls.length ? "-> [" + p.tool_calls.join(", ") + "]" : ""}`;
        else if (t === "policy.decision") summary = `${p.tool} ▸ ${String(p.action || "").toUpperCase()}`;
        else if (t === "tool.start") summary = `▶ ${p.tool}(${JSON.stringify(p.args || {}).slice(0, 55)})`;
        else if (t === "tool.executed") summary = `✔ ${p.tool} (${p.duration_ms ?? 0}ms): ${String(p.preview || "").slice(0, 60)}`;
        else if (t === "goal.status") summary = `${p.met ? "🏆 ACHIEVED" : p.active ? "🔄 BLOCK/ACTIVE" : "IDLE"}: ${String(p.reason || "").slice(0, 65)}`;
        else summary = JSON.stringify(p).slice(0, 75);

        return (
          `<div class="trace-item ${cls}" data-tindex="${state.traces.length - recent.length + idx}">` +
            `<div class="trace-item-head">` +
              `<span class="mono">${escapeHtml(t)}</span>` +
              `<span style="color:var(--text-muted);font-size:10.5px;">#${ev.seq || idx + 1}</span>` +
            `</div>` +
            `<div class="trace-item-sub">${escapeHtml(summary)}</div>` +
          `</div>`
        );
      })
      .join("");

    list.scrollTop = list.scrollHeight;

    list.querySelectorAll(".trace-item").forEach((el) => {
      el.addEventListener("click", () => {
        const item = state.traces[Number(el.dataset.tindex)];
        if (item) {
          $("payloadViewer").textContent = JSON.stringify(item, null, 2);
          switchInspectorTab("payload");
        }
      });
    });

    // AstraBus 3-channel tab
    const busHtml = [];
    for (const ing of state.busIngress.slice(-15)) {
      busHtml.push(
        `<div class="trace-item tool">` +
          `<div class="trace-item-head"><span class="mono">[IngressBus] ${escapeHtml(ing.kind)}</span><span class="badge ${ing.status === "acked" ? "allow" : "block"}">${escapeHtml(ing.status)}</span></div>` +
          `<div class="trace-item-sub">${escapeHtml(ing.content)}</div>` +
        `</div>`
      );
    }
    for (const mail of state.busMailbox.slice(-15)) {
      busHtml.push(
        `<div class="trace-item end">` +
          `<div class="trace-item-head"><span class="mono">[MailboxBus] ${escapeHtml(mail.from)} ➔ ${escapeHtml(mail.to || mail.recipient)}</span><span class="badge allow">${escapeHtml(mail.type || "message")}</span></div>` +
          `<div class="trace-item-sub">${escapeHtml(mail.content)}</div>` +
        `</div>`
      );
    }
    for (const ev of state.traces.slice(-10).reverse()) {
      busHtml.push(
        `<div class="trace-item llm">` +
          `<div class="trace-item-head"><span class="mono">[EventBus] ${escapeHtml(ev.topic)}</span><span style="font-size:10px;color:var(--text-muted);">${escapeHtml(ev.source)}</span></div>` +
          `<div class="trace-item-sub">${escapeHtml(JSON.stringify(ev.payload).slice(0, 80))}</div>` +
        `</div>`
      );
    }
    $("busChannelList").innerHTML = busHtml.join("");
  }

  function renderEngineOverview() {
    $("engineOverviewCards").innerHTML = ENGINES_CATALOG.map(
      (e) =>
        `<div class="engine-card">` +
          `<div class="engine-card-title"><span>${escapeHtml(e.name)}</span><span class="badge allow">READY</span></div>` +
          `<div style="font-size:12px;color:var(--text-secondary);">${escapeHtml(e.desc)}</div>` +
        `</div>`
    ).join("");
  }

  function renderWorkflowGrid() {
    $("workflowDimensionsGrid").innerHTML = state.workflowDims
      .map((d) => {
        const bCls = d.status === "verified" ? "achieved" : d.status === "auditing" ? "active" : "idle";
        return (
          `<div class="engine-card">` +
            `<div class="engine-card-title"><span class="mono">Send("audit_dim", "${escapeHtml(d.dim)}")</span><span class="badge ${bCls}">${escapeHtml(d.status)}</span></div>` +
            `<div style="font-size:12.5px;color:var(--text-prose);margin-top:6px;">${escapeHtml(d.finding)}</div>` +
            (d.verified ? `<div style="font-size:11.5px;color:var(--accent-emerald);margin-top:6px;">✔ 对抗验证器确认：${escapeHtml(d.verified)}</div>` : "") +
          `</div>`
        );
      })
      .join("");
  }

  function renderTasksGrid() {
    $("tasksGrid").innerHTML = state.tasks
      .map((t) => {
        const bCls = t.status === "completed" ? "achieved" : t.status === "in_progress" ? "active" : "idle";
        const deps = t.blockedBy && t.blockedBy.length ? `依赖: ${t.blockedBy.join(", ")}` : "无前置阻塞";
        const wt = t.worktree ? `<span class="badge block">worktree: wt/${escapeHtml(t.worktree)}</span>` : "";
        return (
          `<div class="engine-card">` +
            `<div class="engine-card-title"><span class="mono">${escapeHtml(t.id)}</span><span class="badge ${bCls}">${escapeHtml(t.status)}</span></div>` +
            `<div style="font-weight:600;margin-bottom:4px;">${escapeHtml(t.subject)}</div>` +
            `<div style="font-size:12px;color:var(--text-secondary);margin-bottom:8px;">${escapeHtml(t.description || "")}</div>` +
            `<div style="display:flex;flex-wrap:wrap;gap:6px;font-size:11px;color:var(--text-muted);">` +
              `<span>负责人: <strong>${escapeHtml(t.owner || "unclaimed")}</strong></span> · <span>${escapeHtml(deps)}</span> ${wt}` +
            `</div>` +
          `</div>`
        );
      })
      .join("");
  }

  function renderMemoryView() {
    const pct = Math.min(100, Math.round((state.contextChars / 50000) * 100));
    $("compactionUsageLabel").textContent = `${state.contextChars.toLocaleString()} / 50,000 chars (${pct}%)`;
    $("compactionMeterFill").style.width = `${pct}%`;

    const filtered = state.memories.filter((m) => state.memFilter === "all" || m.type === state.memFilter);
    $("memoryGrid").innerHTML = filtered.length
      ? filtered
          .map(
            (m) =>
              `<div class="engine-card">` +
                `<div class="engine-card-title"><span>${escapeHtml(m.name)}</span><span class="badge active">${escapeHtml(m.type)}</span></div>` +
                `<div style="font-size:11.5px;color:var(--text-muted);margin-bottom:6px;">${escapeHtml(m.description)}</div>` +
                `<div style="font-size:12.5px;color:var(--text-prose);max-height:130px;overflow-y:auto;">${escapeHtml(m.body)}</div>` +
              `</div>`
          )
          .join("")
      : `<div style="color:var(--text-muted);">该分类下暂无记忆条目。</div>`;
  }

  function renderServicesView() {
    const cards = [];
    for (const m of state.mcps) {
      cards.push(
        `<div class="engine-card">` +
          `<div class="engine-card-title"><span class="mono">${escapeHtml(m.tool)}</span><span class="badge ${m.policy.startsWith("ALLOW") ? "allow" : "confirm"}">${escapeHtml(m.policy)}</span></div>` +
          `<div style="font-size:12px;color:var(--text-secondary);">MCP Server: <code>${escapeHtml(m.server)}</code> (Stdio JSON-RPC 2.0)</div>` +
        `</div>`
      );
    }
    for (const c of state.crons) {
      cards.push(
        `<div class="engine-card">` +
          `<div class="engine-card-title"><span class="mono">⏰ ${escapeHtml(c.cron)}</span><span class="badge active">${c.durable ? "DURABLE" : "SESSION"}</span></div>` +
          `<div style="font-size:12.5px;color:var(--text-prose);">${escapeHtml(c.prompt)}</div>` +
        `</div>`
      );
    }
    for (const s of state.skills) {
      cards.push(
        `<div class="engine-card">` +
          `<div class="engine-card-title"><span class="mono">📘 skill: ${escapeHtml(s.name)}</span><span class="badge allow">SKILL.md</span></div>` +
          `<div style="font-size:12px;color:var(--text-secondary);">${escapeHtml(s.description)}</div>` +
        `</div>`
      );
    }
    $("servicesGrid").innerHTML = cards.join("");
  }

  /* ================= Interactive Sandbox Streaming Simulator ================= */

  async function streamMarkdownIntoMessage(msgObj, fullMarkdown) {
    if (!state.streaming) {
      msgObj.content = fullMarkdown;
      msgObj.streaming = false;
      renderChat();
      return;
    }
    msgObj.streaming = true;
    msgObj.content = "";
    const step = 6;
    for (let i = 0; i < fullMarkdown.length; i += step) {
      msgObj.content += fullMarkdown.slice(i, i + step);
      renderChat();
      await sleep(18);
    }
    msgObj.streaming = false;
    renderChat();
  }

  async function handlePromptSubmit(rawInput) {
    const text = String(rawInput || "").trim();
    if (!text || state.busy) return;
    const sess = currentSession();

    if (text === "/status") {
      appendLocalMessage(sess, { id: "u_" + Date.now(), role: "user", content: text });
      appendLocalMessage(sess, {
        id: "a_" + Date.now(),
        role: "assistant",
        content: `### 当前会话运行状态\n- **Thread ID**: \`${sess.id}\`\n- **数据源模式**: \`${state.mode}\`\n- **Status**: \`${sess.status}\`\n- **累计 Tokens**: \`${sess.tokens}\`\n- **Active Goal**: \`${sess.goal ? sess.goal.condition : "None"}\``,
      });
      renderAll();
      return;
    }

    // Backend API mode (ready for future FastAPI/SSE bridge)
    if (state.mode === "api") {
      await submitViaBackendApi(text, sess);
      return;
    }

    state.busy = true;
    let query = text;
    if (text.startsWith("/goal ")) {
      const cond = text.slice(6).trim();
      if (cond.toLowerCase() === "clear") {
        sess.goal = null;
        state.busy = false;
        renderAll();
        return;
      }
      sess.goal = { condition: cond, active: true, status: "armed" };
      pushTrace("goal.status", "goal", { condition: cond, active: true, met: false, reason: "goal set" });
      query = cond;
    }

    appendLocalMessage(sess, { id: "u_" + Date.now(), role: "user", content: text });
    renderAll();

    pushTrace("user.prompt_submit", "host", { query });
    await sleep(120);
    pushTrace("graph.ingest", "main_graph", { count: 0, kinds: [] });
    await sleep(120);
    state.contextChars += query.length * 4;
    pushTrace("graph.context", "main_graph", { messages: sess.messages.length, chars: state.contextChars, compacted: false });
    await sleep(150);

    // Scenario A: Destructive command triggers LangGraph interrupt()!
    if (/rm\s+-rf|删除|deploy_prod|审批/i.test(query)) {
      pushTrace("llm.request", "main_graph", { turn: 1, tools_count: 28, messages_count: sess.messages.length + 1 });
      await sleep(260);
      pushTrace("llm.response", "main_graph", { duration_ms: 480, tokens: 610, tool_calls: ["bash"] });
      pushTrace("policy.decision", "permission_gate", { tool: "bash", action: "confirm", reason: "Approval required for destructive command: rm -rf build_tmp/" });

      const intrMsg = {
        id: "intr_" + Date.now(),
        role: "interrupt",
        tool: "bash",
        reason: "命中高危命令规则，LangGraph 已在 permission_gate 节点触发 interrupt() 挂起等待人工确认",
        argsJson: JSON.stringify({ command: "rm -rf build_tmp/" }, null, 2),
        resolved: false,
        approved: false,
      };
      sess.status = "interrupted";
      appendLocalMessage(sess, intrMsg);
      renderAll();

      const approved = await new Promise((resolve) => {
        state.pendingInterruptResolver = (decision) => {
          intrMsg.resolved = true;
          intrMsg.approved = decision;
          state.pendingInterruptResolver = null;
          resolve(decision);
        };
      });

      sess.status = "running";
      const aiMsg = { id: "a_" + Date.now(), role: "assistant", content: "", toolCalls: [], meta: { turns: 2, tokens: 1120, durationMs: 530 } };
      if (approved) {
        pushTrace("tool.start", "main_graph", { tool: "bash", args: { command: "rm -rf build_tmp/" } });
        await sleep(200);
        pushTrace("tool.executed", "main_graph", { tool: "bash", duration_ms: 34, preview: "exit_code=0\nRemoved build_tmp/" });
        aiMsg.toolCalls.push({ name: "bash", argsText: '{"command": "rm -rf build_tmp/"}', resultText: "exit_code=0\n(directory removed)", durationMs: 34, status: "ALLOW" });
        appendLocalMessage(sess, aiMsg);
        await streamMarkdownIntoMessage(aiMsg, "收到你的批准信号（`Command(resume={\"approved\": true})`），已安全恢复图执行并清理了 `build_tmp/` 目录（`exit_code=0`）。");
      } else {
        aiMsg.toolCalls.push({ name: "bash", argsText: '{"command": "rm -rf build_tmp/"}', resultText: "Permission denied by user", durationMs: 0, status: "DENY" });
        appendLocalMessage(sess, aiMsg);
        await streamMarkdownIntoMessage(aiMsg, "你已拒绝该高危命令（`Command(resume={\"approved\": false})`）。`permission_gate` 已将拒绝回执注入 `ToolMessage`，未对文件系统产生任何副作用。");
      }
      addLocalTokens(sess, 1120);
      sess.status = "allow";
      pushTrace("graph.turn_end", "main_graph", { status: "allow", turns: 2, tokens: sess.tokens });
      state.busy = false;
      renderAll();
      return;
    }

    // Scenario B: Workflow Send fan-out demo
    if (/workflow|review-changes|审查/i.test(query)) {
      pushTrace("llm.request", "main_graph", { turn: 1, tools_count: 28, messages_count: sess.messages.length + 1 });
      await sleep(240);
      pushTrace("llm.response", "main_graph", { duration_ms: 520, tokens: 740, tool_calls: ["Workflow"] });
      pushTrace("policy.decision", "permission_gate", { tool: "Workflow", action: "allow", reason: "" });
      const aiMsg = {
        id: "a_" + Date.now(),
        role: "assistant",
        content: "",
        toolCalls: [{ name: "Workflow", argsText: '{"name": "review-changes", "args": {"changes": "SELECT * FROM users WHERE id = {uid}"}}', resultText: "Running 4-dimension Send fan-out...", durationMs: null, status: "ALLOW" }],
        meta: { turns: 2, tokens: 2340, durationMs: 1180 },
      };
      appendLocalMessage(sess, aiMsg);
      renderChat();
      await runWorkflowSendDemo();
      aiMsg.toolCalls[0].resultText = '{"status": "completed", "confirmed": [{"dimension": "security", "severity": "high", "title": "SQL injection via raw f-string"}]}';
      aiMsg.toolCalls[0].durationMs = 890;
      await streamMarkdownIntoMessage(
        aiMsg,
        "### Workflow `review-changes` 执行完毕\n\n通过 LangGraph `Send` 并发扇出 4 个审查维度并通过对抗验证器复核，确认以下真实问题：\n\n| 严重度 | 维度 | 问题摘要 | Journal 状态 |\n|---|---|---|---|\n| **HIGH** | `security` | 字符串拼接 `user_id` 导致高危 SQL 注入 | 已持久化落盘 |\n| **HIGH** | `correctness` | 未参数化转义输入导致特殊字符查询崩溃 | 已持久化落盘 |\n\n你可以切换到左侧 **「🔀 Workflow 扇出编排」** 视图查看各并发分支详情。"
      );
      addLocalTokens(sess, 2340);
      sess.status = "allow";
      pushTrace("graph.turn_end", "main_graph", { status: "allow", turns: 2, tokens: sess.tokens });
      state.busy = false;
      renderAll();
      return;
    }

    // Scenario C: Active /goal loop (Turn 1 writes code -> Evaluator BLOCKS -> Turn 2 runs pytest -> Evaluator ACHIEVED!)
    if (sess.goal && sess.goal.active) {
      pushTrace("llm.request", "main_graph", { turn: 1, tools_count: 28, messages_count: sess.messages.length + 1 });
      await sleep(250);
      pushTrace("llm.response", "main_graph", { duration_ms: 610, tokens: 890, tool_calls: ["write_file"] });
      pushTrace("policy.decision", "permission_gate", { tool: "write_file", action: "allow", reason: "" });
      pushTrace("tool.executed", "main_graph", { tool: "write_file", duration_ms: 9, preview: "Wrote 218 chars to calc.py" });

      const ai1 = {
        id: "a1_" + Date.now(),
        role: "assistant",
        content: "",
        toolCalls: [{ name: "write_file", argsText: '{"path": "calc.py", "content": "def add(a,b): return a+b..."}', resultText: "Wrote 218 chars to calc.py", durationMs: 9, status: "ALLOW" }],
        meta: { turns: 1, tokens: 890, durationMs: 610 },
      };
      appendLocalMessage(sess, ai1);
      await streamMarkdownIntoMessage(ai1, "已创建目标实现文件 `calc.py`。");

      // Independent Goal Evaluator checks transcript -> BLOCK!
      pushTrace("goal.evaluating", "main_graph", { condition: sess.goal.condition });
      await sleep(350);
      sess.goal.status = "block";
      const blockReason = "已看到 write_file 写入了文件，但对话中尚无运行测试并取得 exit_code=0 的实际验证证据。";
      pushTrace("goal.status", "goal", { condition: sess.goal.condition, active: true, met: false, reason: blockReason });
      appendLocalMessage(sess, { id: "g1_" + Date.now(), role: "goal", met: false, active: true, reason: blockReason });
      renderAll();
      await sleep(450);

      // Automatic loop turn 2: runs verification!
      pushTrace("llm.request", "main_graph", { turn: 2, tools_count: 28, messages_count: sess.messages.length + 1 });
      await sleep(280);
      pushTrace("llm.response", "main_graph", { duration_ms: 540, tokens: 960, tool_calls: ["bash"] });
      pushTrace("tool.executed", "main_graph", { tool: "bash", duration_ms: 142, preview: "exit_code=0\n4 passed in 0.08s" });

      const ai2 = {
        id: "a2_" + Date.now(),
        role: "assistant",
        content: "",
        toolCalls: [{ name: "bash", argsText: '{"command": "pytest -q"}', resultText: "exit_code=0\n.... [100%]\n4 passed in 0.08s", durationMs: 142, status: "ALLOW" }],
        meta: { turns: 2, tokens: 960, durationMs: 540 },
      };
      appendLocalMessage(sess, ai2);
      await streamMarkdownIntoMessage(ai2, "已补充执行验证命令 `pytest -q`，全部 4 项测试通过（`exit_code=0`）。");

      pushTrace("goal.evaluating", "main_graph", { condition: sess.goal.condition });
      await sleep(300);
      const okReason = "对话中包含 write_file 修改记录及 bash 执行 pytest 返回 exit_code=0 的完整证据，满足完成条件。";
      pushTrace("goal.status", "goal", { condition: sess.goal.condition, active: false, met: true, reason: okReason });
      appendLocalMessage(sess, { id: "g2_" + Date.now(), role: "goal", met: true, active: false, reason: okReason });
      sess.goal.active = false;
      sess.goal.achieved = true;
      sess.goal.status = "achieved";
      sess.status = "achieved";
      addLocalTokens(sess, 1850);
      pushTrace("graph.turn_end", "main_graph", { status: "achieved", turns: 2, tokens: sess.tokens });
      state.busy = false;
      renderAll();
      return;
    }

    // Scenario D: General streaming Markdown response
    pushTrace("llm.request", "main_graph", { turn: 1, tools_count: 28, messages_count: sess.messages.length + 1 });
    await sleep(250);
    const aiMsg = { id: "a_" + Date.now(), role: "assistant", content: "", toolCalls: [], meta: { turns: 1, tokens: 940, durationMs: 720 } };
    appendLocalMessage(sess, aiMsg);
    const replyMd =
      `已收到指令：**${query}**\n\n` +
      `- 当前处于 **${state.mode === "workspace" ? "Workspace 本地监听 + 前端交互沙箱混合模式" : "前端交互沙箱模式"}**（严格遵守不改动后端代码约束，当前网页内发出的消息保存在前端会话态中，不会被磁盘轮询覆盖）。\n` +
      `- 若需在网页直接驱动真实 DeepSeek 与工具链在线执行，后续只需在后端挂载一个轻量 HTTP/SSE 路由并切换到 **「🔌 Backend API」** 模式即可。\n\n` +
      "```bash\n# 终端侧运行真实 CLI 的变更仍会自动增量合并到当前网页视图：\npython main.py --workspace ./workspace\n```";
    await streamMarkdownIntoMessage(aiMsg, replyMd);
    pushTrace("llm.response", "main_graph", { duration_ms: 720, tokens: 940, tool_calls: [] });
    addLocalTokens(sess, 940);
    sess.status = "allow";
    pushTrace("graph.turn_end", "main_graph", { status: "allow", turns: 1, tokens: sess.tokens });
    state.busy = false;
    renderAll();
  }

  async function submitViaBackendApi(query, sess) {
    state.busy = true;
    appendLocalMessage(sess, { id: "u_" + Date.now(), role: "user", content: query });
    const aiMsg = { id: "a_" + Date.now(), role: "assistant", content: "", streaming: true, toolCalls: [] };
    appendLocalMessage(sess, aiMsg);
    renderAll();
    try {
      const resp = await fetch(`${state.apiBase}/api/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_id: sess.id, prompt: query }),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      aiMsg.streaming = false;
      aiMsg.content = data.reply_text || JSON.stringify(data, null, 2);
      sess.tokens = data.tokens || sess.tokens;
      sess.status = data.status || "allow";
    } catch (err) {
      aiMsg.streaming = false;
      aiMsg.content =
        `> **未能连接到 Backend HTTP 服务 (\`${state.apiBase}\`)**：\`${err.message}\`\n\n` +
        `由于当前严格遵守 **「不改动后端代码」** 约束，后端尚未启动 HTTP 端口。你可以：\n` +
        `1. 点击顶部 **「📂 绑定本地 Workspace」** 直接读取并实时监听 \`AstraOps/workspace\` 目录中的真实会话、记忆与调用链；\n` +
        `2. 或切回 **「⚡ 交互沙箱演示」** 体验完整交互流程。`;
    } finally {
      state.busy = false;
      renderAll();
    }
  }

  /* ================= Local Workspace Binding & Live Watcher ================= */

  function applyLoadedWorkspace(wsData, opts) {
    const options = opts || {};
    if (!options.force && wsData.fingerprint && wsData.fingerprint === state.lastWorkspaceFingerprint) {
      // Disk files haven't changed at all — skip re-render so local messages, scroll & open details stay untouched!
      return;
    }
    state.lastWorkspaceFingerprint = wsData.fingerprint || "";
    state.diskTracesByThread = wsData.tracesByThread || {};

    if (wsData.memories && wsData.memories.length) {
      state.memories = wsData.memories;
    }
    if (wsData.tasks && wsData.tasks.length) {
      const diskIds = new Set(wsData.tasks.map((t) => t.id));
      state.tasks = [...wsData.tasks, ...state.localTasks.filter((lt) => !diskIds.has(lt.id))];
    } else if (state.localTasks.length) {
      state.tasks = [...state.localTasks];
    }
    if (wsData.crons && wsData.crons.length) {
      state.crons = wsData.crons;
    }
    if (wsData.mailboxes && wsData.mailboxes.length) {
      state.busMailbox = wsData.mailboxes;
    }

    // Start from browser-created local sessions so `+ 新建` sessions never get wiped
    const mergedSessions = {};
    for (const [lid, lsess] of Object.entries(state.localSessions)) {
      mergedSessions[lid] = lsess;
    }

    const threadIds = Object.keys(wsData.tracesByThread || {});
    if (threadIds.length) {
      for (const tid of threadIds) {
        const evs = wsData.tracesByThread[tid] || [];
        const lastEnd = [...evs].reverse().find((e) => e.topic === "graph.turn_end");
        const lastCtx = [...evs].reverse().find((e) => e.topic === "graph.context");
        if (lastCtx && lastCtx.payload && lastCtx.payload.chars) {
          state.contextChars = Number(lastCtx.payload.chars);
        }
        let baseMsgs = [];
        if (tid === "default" && wsData.transcripts && wsData.transcripts.length) {
          baseMsgs = Loader.parseTranscriptToMessages(wsData.transcripts[0].records);
        } else {
          baseMsgs = Loader.reconstructMessagesFromTrace(evs);
        }
        if (wsData.docs && wsData.docs.length && baseMsgs.length === 0) {
          baseMsgs.push({
            id: "doc_preview",
            role: "assistant",
            content: `### 已加载工作区文档 (${wsData.docs.map((d) => "`" + d.filename + "`").join(", ")})\n\n` + wsData.docs[0].content.slice(0, 2500),
          });
        }
        const localAppended = state.localMessagesByThread[tid] || [];
        const prevSess = state.sessions[tid];
        const baseTokens = (lastEnd && lastEnd.payload && lastEnd.payload.tokens) || 0;
        const localTokenDelta = state.localTokenDeltaByThread[tid] || 0;
        mergedSessions[tid] = {
          id: tid,
          status: (prevSess && prevSess.goal && prevSess.goal.achieved ? "achieved" : null) || (lastEnd && lastEnd.payload && lastEnd.payload.status) || "allow",
          tokens: baseTokens + localTokenDelta,
          goal: prevSess ? prevSess.goal : null,
          messages: [...baseMsgs, ...localAppended],
        };
      }
      state.sessions = mergedSessions;
      if (!state.sessions[state.activeThreadId]) {
        state.activeThreadId = threadIds[0];
      }
      syncActiveSessionTraces();
    } else if (wsData.transcripts && wsData.transcripts.length) {
      const baseMsgs = Loader.parseTranscriptToMessages(wsData.transcripts[0].records);
      const localAppended = state.localMessagesByThread.default || [];
      mergedSessions.default = {
        id: "default",
        status: "allow",
        tokens: state.localTokenDeltaByThread.default || 0,
        goal: state.sessions.default ? state.sessions.default.goal : null,
        messages: [...baseMsgs, ...localAppended],
      };
      state.sessions = mergedSessions;
      if (!state.sessions[state.activeThreadId]) {
        state.activeThreadId = "default";
      }
      syncActiveSessionTraces();
    }

    renderAll();
  }

  async function bindLocalWorkspace() {
    if (window.showDirectoryPicker) {
      try {
        const handle = await window.showDirectoryPicker({ mode: "read" });
        state.dirHandle = handle;
        state.mode = "workspace";
        setActiveModeButton("workspace");
        const data = await Loader.readAllFromDirectoryHandle(handle);
        applyLoadedWorkspace(data, { force: true });

        $("liveWatchBadge").style.display = "inline-flex";
        $("liveWatchText").textContent = `增量同步: ${data.rootLabel}`;
        if (state.watchTimer) clearInterval(state.watchTimer);
        state.watchTimer = setInterval(async () => {
          if (state.mode !== "workspace" || !state.dirHandle || state.busy || state.pendingInterruptResolver) {
            return;
          }
          try {
            const fresh = await Loader.readAllFromDirectoryHandle(state.dirHandle);
            applyLoadedWorkspace(fresh, { force: false });
          } catch (_) {}
        }, 1800);
        return;
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }
    }
    $("fallbackDirInput").click();
  }

  async function runWorkflowSendDemo() {
    const findingsMap = {
      correctness: "f-string 直接拼接 user_id，遇到引号或特殊输入会导致 SQL 语法异常",
      security: "高危 SQL 注入漏洞：攻击者可通过 user_id='1 OR 1=1' 绕过鉴权读取全表",
      performance: "未预编译参数化语句导致数据库无法复用执行计划缓存",
      style: "数据访问层未做类型标注与参数化占位符封装",
    };
    state.workflowDims.forEach((d) => {
      d.status = "auditing";
      d.finding = "Send 并发子代理审查中...";
      d.verified = null;
    });
    renderWorkflowGrid();
    pushTrace("workflow.phase", "workflow", { title: "Review (Send x4 parallel)" });
    await sleep(420);

    state.workflowDims.forEach((d) => {
      d.status = "verifying";
      d.finding = findingsMap[d.dim];
    });
    renderWorkflowGrid();
    pushTrace("workflow.phase", "workflow", { title: "Verify (Adversarial Send)" });
    await sleep(420);

    state.workflowDims.forEach((d) => {
      d.status = "verified";
      d.verified = "isReal=true (已复现并写入 .agent/workflows/*.journal.jsonl)";
    });
    pushTrace("workflow.completed", "workflow", { status: "completed", usage: { agents: 8, tokens: 1597 } });
    renderWorkflowGrid();
  }

  function setActiveModeButton(mode) {
    document.querySelectorAll(".mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === mode);
    });
  }

  function switchInspectorTab(tabName) {
    document.querySelectorAll(".insp-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.itab === tabName);
    });
    ["callchain", "bus", "payload"].forEach((t) => {
      $("itab-" + t).style.display = t === tabName ? "block" : "none";
    });
  }

  /* ================= Event Listeners ================= */

  function bindEvents() {
    // Navigation views
    document.querySelectorAll("#mainNavList .nav-item").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeView = btn.dataset.view;
        document.querySelectorAll("#mainNavList .nav-item").forEach((b) => b.classList.toggle("active", b === btn));
        document.querySelectorAll(".view-pane").forEach((p) => p.classList.toggle("active", p.id === "view-" + state.activeView));
      });
    });

    // Mode switchers
    $("btnModeSandbox").addEventListener("click", () => {
      state.mode = "sandbox";
      $("liveWatchBadge").style.display = "none";
      setActiveModeButton("sandbox");
    });
    $("btnBindWorkspace").addEventListener("click", bindLocalWorkspace);
    $("fallbackDirInput").addEventListener("change", async (e) => {
      if (e.target.files && e.target.files.length) {
        state.mode = "workspace";
        setActiveModeButton("workspace");
        const data = await Loader.readFromFileList(e.target.files);
        applyLoadedWorkspace(data, { force: true });
        $("liveWatchBadge").style.display = "inline-flex";
        $("liveWatchText").textContent = `已加载: ${data.rootLabel}`;
      }
    });
    $("btnModeApi").addEventListener("click", () => {
      $("apiModal").classList.add("open");
    });

    // Theme & Right Drawer
    $("btnToggleTheme").addEventListener("click", () => {
      const root = document.documentElement;
      root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
    });
    $("btnToggleInspector").addEventListener("click", () => {
      $("workspaceGrid").classList.toggle("right-collapsed");
    });

    // Inspector tabs
    document.querySelectorAll(".insp-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchInspectorTab(btn.dataset.itab));
    });
    $("btnClearTrace").addEventListener("click", () => {
      state.traces = [];
      renderInspector();
    });

    // Composer & Quick Chips
    $("btnSendPrompt").addEventListener("click", () => {
      const val = $("composerInput").value;
      $("composerInput").value = "";
      handlePromptSubmit(val);
    });
    $("composerInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        $("btnSendPrompt").click();
      }
    });
    document.querySelectorAll(".chip-btn[data-prompt]").forEach((chip) => {
      chip.addEventListener("click", () => {
        document.querySelector('.nav-item[data-view="chat"]').click();
        handlePromptSubmit(chip.dataset.prompt);
      });
    });
    $("chipStreamToggle").addEventListener("click", () => {
      state.streaming = !state.streaming;
      $("chipStreamToggle").textContent = `✨ 流式输出: ${state.streaming ? "ON" : "OFF"}`;
    });

    // Delegated clicks inside chat (Copy code & HITL Approve/Reject)
    $("chatScroll").addEventListener("click", (e) => {
      const copyBtn = e.target.closest(".md-copy-btn");
      if (copyBtn) {
        const raw = decodeURIComponent(copyBtn.dataset.copy || "");
        navigator.clipboard?.writeText(raw);
        copyBtn.textContent = "已复制 ✓";
        setTimeout(() => (copyBtn.textContent = "复制代码"), 1400);
        return;
      }
      if (e.target.closest(".btn-approve-intr") && state.pendingInterruptResolver) {
        state.pendingInterruptResolver(true);
      } else if (e.target.closest(".btn-reject-intr") && state.pendingInterruptResolver) {
        state.pendingInterruptResolver(false);
      }
    });

    // Sessions & Goal
    $("btnNewSession").addEventListener("click", () => {
      const id = "session_" + Math.random().toString(16).slice(2, 6);
      const freshSession = { id, status: "idle", tokens: 0, goal: null, messages: [], origin: "local" };
      state.localSessions[id] = freshSession;
      state.sessions[id] = freshSession;
      state.localTracesByThread[id] = [];
      state.activeThreadId = id;
      syncActiveSessionTraces();
      document.querySelector('.nav-item[data-view="chat"]').click();
      renderAll();
    });
    $("btnOpenGoalModal").addEventListener("click", () => $("goalModal").classList.add("open"));
    $("btnCancelGoalModal").addEventListener("click", () => $("goalModal").classList.remove("open"));
    $("btnConfirmGoalModal").addEventListener("click", () => {
      const cond = $("goalModalInput").value.trim();
      $("goalModal").classList.remove("open");
      if (cond) {
        $("goalModalInput").value = "";
        document.querySelector('.nav-item[data-view="chat"]').click();
        handlePromptSubmit("/goal " + cond);
      }
    });
    $("btnClearGoal").addEventListener("click", () => {
      currentSession().goal = null;
      renderTopbarAndGoal();
    });

    // API Modal
    $("btnCancelApiModal").addEventListener("click", () => $("apiModal").classList.remove("open"));
    $("btnSaveApiModal").addEventListener("click", () => {
      state.apiBase = $("apiBaseInput").value.trim().replace(/\/+$/, "") || "http://127.0.0.1:8000";
      state.mode = "api";
      $("liveWatchBadge").style.display = "none";
      setActiveModeButton("api");
      $("apiModal").classList.remove("open");
    });

    // Graph & Workflow & Tasks & Memory filters
    $("btnReplayGraphAnim").addEventListener("click", async () => {
      const seq = ["graph.ingest", "graph.context", "llm.request", "policy.decision", "tool.start", "llm.request", "goal.evaluating", "graph.turn_end"];
      for (const topic of seq) {
        highlightGraphNodeByTopic(topic);
        await sleep(380);
      }
    });
    $("btnRunWorkflowDemo").addEventListener("click", runWorkflowSendDemo);
    $("btnAddDemoTask").addEventListener("click", () => {
      const id = "task_" + Math.random().toString(16).slice(2, 10);
      const newTask = {
        id,
        subject: `新任务节点 #${state.tasks.length + 1}`,
        description: "在独立 Git Worktree 中完成模块开发并提交测试证据",
        status: "pending",
        owner: null,
        blockedBy: state.tasks.length ? [state.tasks[state.tasks.length - 1].id] : [],
        worktree: null,
      };
      state.localTasks.push(newTask);
      state.tasks.push(newTask);
      renderTasksGrid();
      renderTopbarAndGoal();
    });
    document.querySelectorAll("#memFilterBar .btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.memFilter = btn.dataset.memtype;
        document.querySelectorAll("#memFilterBar .btn").forEach((b) => b.classList.toggle("active", b === btn));
        renderMemoryView();
      });
    });
  }

  bindEvents();
  renderAll();
})();
