/* AstraOps Workspace Loader — Parses real `.agent/traces`, `.transcripts`, `.memory`, `.tasks`, `.scheduled_tasks.json`, and `skills` */
(function () {
  "use strict";

  function parseFrontmatter(mdText) {
    const text = String(mdText || "").replace(/\r\n/g, "\n");
    if (!text.startsWith("---\n")) {
      return { meta: {}, body: text.trim() };
    }
    const endIdx = text.indexOf("\n---", 4);
    if (endIdx === -1) {
      return { meta: {}, body: text.trim() };
    }
    const yamlBlock = text.slice(4, endIdx);
    const body = text.slice(endIdx + 4).trim();
    const meta = {};
    let currentKey = null;
    for (const rawLine of yamlBlock.split("\n")) {
      const kv = rawLine.match(/^([A-Za-z0-9_-]+):\s*(.*)$/);
      if (kv) {
        currentKey = kv[1];
        meta[currentKey] = kv[2].replace(/^['"]|['"]$/g, "").trim();
      } else if (currentKey && /^\s+/.test(rawLine)) {
        meta[currentKey] = (meta[currentKey] + " " + rawLine.trim()).trim();
      }
    }
    return { meta, body };
  }

  function parseJsonl(text) {
    const items = [];
    for (const line of String(text || "").split(/\r?\n/)) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      try {
        items.push(JSON.parse(trimmed));
      } catch (_) {
        // skip partial line being written
      }
    }
    return items;
  }

  function parseTranscriptToMessages(records) {
    const messages = [];
    for (const rec of records) {
      const type = rec.type || rec.role || "human";
      const content = String(rec.content || "");
      if (type === "human" || type === "user") {
        if (content.startsWith("<reminder>")) continue;
        messages.push({
          id: rec.id || "m_" + messages.length,
          role: "user",
          content,
        });
      } else if (type === "ai" || type === "assistant") {
        // Extract embedded [tool_use name {...}] lines if present
        const toolCalls = [];
        const cleanLines = [];
        for (const ln of content.split("\n")) {
          const m = ln.trim().match(/^\[tool_use\s+([\w.-]+)\s+([\s\S]+)\]$/);
          if (m) {
            toolCalls.push({ name: m[1], argsText: m[2], resultText: "", status: "ALLOW" });
          } else {
            cleanLines.push(ln);
          }
        }
        messages.push({
          id: rec.id || "m_" + messages.length,
          role: "assistant",
          content: cleanLines.join("\n").trim(),
          toolCalls,
        });
      } else if (type === "tool") {
        // Attach tool result to preceding assistant message's open toolCall if possible
        const prevAi = [...messages].reverse().find((m) => m.role === "assistant" && m.toolCalls && m.toolCalls.length);
        const match = content.match(/^\[tool_result\s+\(([^)]+)\)\s*([\s\S]*)\]$/);
        const toolName = match ? match[1] : "tool";
        const body = match ? match[2] : content;
        if (prevAi) {
          const slot = prevAi.toolCalls.find((tc) => !tc.resultText && tc.name === toolName) || prevAi.toolCalls.find((tc) => !tc.resultText);
          if (slot) {
            slot.resultText = body;
            if (body.includes("Permission denied")) slot.status = "DENY";
            continue;
          }
        }
        messages.push({
          id: rec.id || "m_" + messages.length,
          role: "assistant",
          content: "",
          toolCalls: [{ name: toolName, argsText: "{}", resultText: body, status: body.includes("Permission denied") ? "DENY" : "ALLOW" }],
        });
      }
    }
    return messages;
  }

  function reconstructMessagesFromTrace(traceEvents) {
    const msgs = [];
    let currentAi = null;
    for (const ev of traceEvents) {
      const p = ev.payload || {};
      if (ev.topic === "user.prompt_submit") {
        currentAi = null;
        msgs.push({
          id: "tr_u_" + ev.seq + "_" + ev.ts,
          role: "user",
          content: String(p.query || ""),
        });
      } else if (ev.topic === "tool.start") {
        if (!currentAi) {
          currentAi = { id: "tr_a_" + ev.ts, role: "assistant", content: "", toolCalls: [], meta: {} };
          msgs.push(currentAi);
        }
        currentAi.toolCalls.push({
          name: p.tool || "tool",
          argsText: JSON.stringify(p.args || {}, null, 2),
          resultText: "",
          durationMs: null,
          status: "ALLOW",
        });
      } else if (ev.topic === "policy.decision" && p.action === "deny") {
        if (!currentAi) {
          currentAi = { id: "tr_a_" + ev.ts, role: "assistant", content: "", toolCalls: [], meta: {} };
          msgs.push(currentAi);
        }
        currentAi.toolCalls.push({
          name: p.tool || "tool",
          argsText: "",
          resultText: p.reason || "Permission denied",
          durationMs: 0,
          status: "DENY",
        });
      } else if (ev.topic === "tool.executed") {
        if (currentAi && currentAi.toolCalls.length) {
          const pending = [...currentAi.toolCalls].reverse().find((t) => t.name === p.tool && !t.resultText) || currentAi.toolCalls[currentAi.toolCalls.length - 1];
          pending.resultText = String(p.preview || "");
          pending.durationMs = p.duration_ms ?? null;
        }
      } else if (ev.topic === "llm.response") {
        const preview = String(p.text_preview || "").trim();
        if (!(p.tool_calls && p.tool_calls.length) && preview) {
          if (!currentAi) {
            currentAi = { id: "tr_a_" + ev.ts, role: "assistant", content: "", toolCalls: [], meta: {} };
            msgs.push(currentAi);
          }
          currentAi.content = preview + (preview.length >= 155 ? "\n\n*(摘自 Trace 摘要预览；若工作区生成了 `.transcripts` 则自动展示完整全文)*" : "");
          currentAi.meta = { durationMs: p.duration_ms, tokens: p.tokens };
        }
      } else if (ev.topic === "goal.status" && p.reason !== "goal set") {
        msgs.push({
          id: "tr_g_" + ev.ts,
          role: "goal",
          met: Boolean(p.met),
          failed: Boolean(p.failed),
          active: Boolean(p.active),
          condition: p.condition || "",
          reason: p.reason || "",
        });
      }
    }
    return msgs;
  }

  async function readAllFromDirectoryHandle(dirHandle) {
    const filesMap = new Map();
    const metaParts = [];

    async function walk(handle, prefix) {
      for await (const [name, entry] of handle.entries()) {
        if (name === ".git" || name === "__pycache__" || name === "node_modules" || name === ".pytest_cache") {
          continue;
        }
        const relPath = prefix ? `${prefix}/${name}` : name;
        if (entry.kind === "file") {
          if (/\.(jsonl|json|md|txt)$/i.test(name)) {
            try {
              const file = await entry.getFile();
              if (file.size <= 5 * 1024 * 1024) {
                metaParts.push(`${relPath}:${file.size}:${file.lastModified}`);
                filesMap.set(relPath, await file.text());
              }
            } catch (_) {}
          }
        } else if (entry.kind === "directory" && prefix.split("/").length < 4) {
          await walk(entry, relPath);
        }
      }
    }

    await walk(dirHandle, "");
    metaParts.sort();
    const parsed = parseWorkspaceFileMap(filesMap, dirHandle.name);
    parsed.fingerprint = metaParts.join("|");
    return parsed;
  }

  async function readFromFileList(fileList) {
    const filesMap = new Map();
    const metaParts = [];
    let rootName = "workspace";
    for (const file of Array.from(fileList)) {
      const rawRel = (file.webkitRelativePath || file.name).replace(/\\/g, "/");
      const parts = rawRel.split("/");
      if (parts.length > 1) rootName = parts[0];
      const rel = parts.length > 1 ? parts.slice(1).join("/") : rawRel;
      if (/\.(jsonl|json|md|txt)$/i.test(rel) && file.size <= 5 * 1024 * 1024) {
        metaParts.push(`${rel}:${file.size}:${file.lastModified}`);
        filesMap.set(rel, await file.text());
      }
    }
    metaParts.sort();
    const parsed = parseWorkspaceFileMap(filesMap, rootName);
    parsed.fingerprint = metaParts.join("|");
    return parsed;
  }

  function parseWorkspaceFileMap(filesMap, rootLabel) {
    // Normalize if user picked AstraOps project root instead of AstraOps/workspace
    const hasNestedWorkspace = Array.from(filesMap.keys()).some((k) => k.startsWith("workspace/.agent/") || k.startsWith("workspace/.memory/"));
    const normMap = new Map();
    for (const [k, v] of filesMap.entries()) {
      if (hasNestedWorkspace && k.startsWith("workspace/")) {
        normMap.set(k.slice("workspace/".length), v);
      } else {
        normMap.set(k, v);
      }
    }

    const memories = [];
    const tracesByThread = {};
    const transcripts = [];
    const tasks = [];
    const crons = [];
    const mailboxes = [];
    const workflows = [];
    const docs = [];

    for (const [path, content] of normMap.entries()) {
      if (path.startsWith(".memory/") && path.endsWith(".md") && !path.endsWith("MEMORY.md")) {
        const filename = path.split("/").pop();
        const parsed = parseFrontmatter(content);
        memories.push({
          filename,
          name: parsed.meta.name || filename.replace(/\.md$/, ""),
          type: parsed.meta.type || "project",
          description: parsed.meta.description || "",
          body: parsed.body,
        });
      } else if (path.startsWith(".agent/traces/") && path.endsWith(".jsonl")) {
        const fname = path.split("/").pop();
        const tid = fname.replace(/^trace_/, "").replace(/\.jsonl$/, "") || "default";
        tracesByThread[tid] = parseJsonl(content);
      } else if (path.startsWith(".transcripts/") && path.endsWith(".jsonl")) {
        transcripts.push({
          filename: path.split("/").pop(),
          records: parseJsonl(content),
        });
      } else if (path.startsWith(".tasks/") && path.endsWith(".json")) {
        try {
          tasks.push(JSON.parse(content));
        } catch (_) {}
      } else if (path === ".scheduled_tasks.json") {
        try {
          const arr = JSON.parse(content);
          if (Array.isArray(arr)) crons.push(...arr);
        } catch (_) {}
      } else if (path.startsWith(".mailboxes/") && path.endsWith(".jsonl")) {
        const recipient = path.split("/").pop().replace(/\.jsonl$/, "");
        for (const m of parseJsonl(content)) {
          mailboxes.push({ recipient, ...m });
        }
      } else if (path.startsWith(".agent/workflows/") && path.endsWith(".json") && !path.endsWith(".output.json")) {
        try {
          workflows.push(JSON.parse(content));
        } catch (_) {}
      } else if (!path.startsWith(".") && path.endsWith(".md") && !path.includes("/")) {
        docs.push({ filename: path, content });
      }
    }

    transcripts.sort((a, b) => b.filename.localeCompare(a.filename));

    return {
      rootLabel: hasNestedWorkspace ? `${rootLabel}/workspace` : rootLabel,
      memories,
      tracesByThread,
      transcripts,
      tasks,
      crons,
      mailboxes,
      workflows,
      docs,
      parseTranscriptToMessages,
      reconstructMessagesFromTrace,
    };
  }

  window.AstraWorkspaceLoader = {
    parseFrontmatter,
    parseJsonl,
    parseTranscriptToMessages,
    reconstructMessagesFromTrace,
    readAllFromDirectoryHandle,
    readFromFileList,
  };
})();
