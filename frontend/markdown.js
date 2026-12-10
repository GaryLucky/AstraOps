/* AstraOps Web Console — Zero-dependency offline Markdown & Tool-block renderer */
(function () {
  "use strict";

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderInline(text) {
    let out = escapeHtml(text);
    // Inline code spans first (protect inner characters)
    const codeTokens = [];
    out = out.replace(/`([^`\n]+)`/g, (_, code) => {
      const idx = codeTokens.length;
      codeTokens.push(`<code class="md-inline-code">${code}</code>`);
      return `\u0000CODE${idx}\u0000`;
    });

    // Links [label](url)
    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+|file:\/\/\/[^\s)]+)\)/g, (_, label, url) => {
      return `<a href="${url}" target="_blank" rel="noopener" class="md-link">${label}</a>`;
    });

    // Bold + Italic
    out = out.replace(/\*\*\*([^*]+)\*\*\*/g, "<strong><em>$1</em></strong>");
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    out = out.replace(/~~([^~]+)~~/g, "<del>$1</del>");

    // Restore inline code spans
    out = out.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeTokens[Number(i)] || "");
    return out;
  }

  function parseTableRow(line) {
    let trimmed = line.trim();
    if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
    if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
    return trimmed.split("|").map((c) => c.trim());
  }

  function isTableSeparator(line) {
    const t = line.trim();
    return /^\|?[\s:]*-{2,}[\s:]*(\|[\s:]*-{2,}[\s:]*)+\|?$/.test(t);
  }

  function renderMarkdown(rawText, opts) {
    const options = opts || {};
    if (!rawText) return "";

    const lines = String(rawText).replace(/\r\n/g, "\n").split("\n");
    const html = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();

      // Blank line
      if (!trimmed) {
        i++;
        continue;
      }

      // Fenced code block ```lang
      const fenceMatch = line.match(/^ {0,3}(`{3,}|~{3,})([\w.+-]*)\s*$/);
      if (fenceMatch) {
        const fenceChar = fenceMatch[1][0];
        const fenceLen = fenceMatch[1].length;
        const lang = fenceMatch[2] || "text";
        const codeLines = [];
        i++;
        while (i < lines.length) {
          const closeMatch = lines[i].match(/^ {0,3}(`{3,}|~{3,})\s*$/);
          if (closeMatch && closeMatch[1][0] === fenceChar && closeMatch[1].length >= fenceLen) {
            i++;
            break;
          }
          codeLines.push(lines[i]);
          i++;
        }
        const rawCode = codeLines.join("\n");
        const encoded = encodeURIComponent(rawCode);
        html.push(
          `<div class="md-code-wrap">` +
            `<div class="md-code-head">` +
              `<span class="md-code-lang">${escapeHtml(lang)}</span>` +
              `<button type="button" class="md-copy-btn" data-copy="${encoded}">复制代码</button>` +
            `</div>` +
            `<pre class="md-pre"><code>${escapeHtml(rawCode)}</code></pre>` +
          `</div>`
        );
        continue;
      }

      // Transcript inline tool_use marker: [tool_use name {...}]
      const toolUseMatch = trimmed.match(/^\[tool_use\s+([\w.-]+)\s+([\s\S]+)\]$/);
      if (toolUseMatch) {
        html.push(
          `<details class="inline-tool-pill">` +
            `<summary><span class="pill-dot tool"></span><span class="mono">▶ ${escapeHtml(toolUseMatch[1])}</span><span class="pill-tag allow">TOOL CALL</span></summary>` +
            `<pre class="pill-body">${escapeHtml(toolUseMatch[2])}</pre>` +
          `</details>`
        );
        i++;
        continue;
      }

      // Horizontal rule
      if (/^(---+|___+|\*\*\*+)$/.test(trimmed)) {
        html.push(`<hr class="md-hr" />`);
        i++;
        continue;
      }

      // Headings # .. ####
      const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        const level = hMatch[1].length;
        html.push(`<h${level} class="md-h${level}">${renderInline(hMatch[2].trim())}</h${level}>`);
        i++;
        continue;
      }

      // GFM Table
      if (trimmed.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
        const headers = parseTableRow(lines[i]);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].trim().includes("|") && lines[i].trim() !== "") {
          bodyRows.push(parseTableRow(lines[i]));
          i++;
        }
        const thHtml = headers.map((h) => `<th>${renderInline(h)}</th>`).join("");
        const trHtml = bodyRows
          .map(
            (row) =>
              `<tr>${headers.map((_, idx) => `<td>${renderInline(row[idx] ?? "")}</td>`).join("")}</tr>`
          )
          .join("");
        html.push(
          `<div class="md-table-wrap"><table class="md-table"><thead><tr>${thHtml}</tr></thead><tbody>${trHtml}</tbody></table></div>`
        );
        continue;
      }

      // Blockquote
      if (trimmed.startsWith(">")) {
        const qLines = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          qLines.push(lines[i].trim().replace(/^>\s?/, ""));
          i++;
        }
        html.push(`<blockquote class="md-quote">${qLines.map(renderInline).join("<br/>")}</blockquote>`);
        continue;
      }

      // Unordered list
      if (/^\s*[-*+]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          const itemTxt = lines[i].replace(/^\s*[-*+]\s+/, "");
          const cbMatch = itemTxt.match(/^\[( |x|X)\]\s+(.+)$/);
          if (cbMatch) {
            const checked = cbMatch[1].toLowerCase() === "x";
            items.push(
              `<li class="md-task-item"><span class="md-checkbox ${checked ? "checked" : ""}">${checked ? "✓" : ""}</span>${renderInline(cbMatch[2])}</li>`
            );
          } else {
            items.push(`<li>${renderInline(itemTxt)}</li>`);
          }
          i++;
        }
        html.push(`<ul class="md-ul">${items.join("")}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const firstNum = (line.match(/^\s*(\d+)\./) || [null, "1"])[1];
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(`<li>${renderInline(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
          i++;
        }
        html.push(`<ol class="md-ol" start="${escapeHtml(firstNum)}">${items.join("")}</ol>`);
        continue;
      }

      // Paragraph
      const pLines = [];
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !lines[i].match(/^ {0,3}(`{3,}|~{3,})/) &&
        !lines[i].match(/^#{1,4}\s+/) &&
        !lines[i].trim().startsWith(">") &&
        !/^\s*[-*+]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !(lines[i].trim().includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
      ) {
        pLines.push(renderInline(lines[i]));
        i++;
      }
      html.push(`<p class="md-p">${pLines.join("<br/>")}</p>`);
    }

    let finalHtml = html.join("\n");
    if (options.streamingCursor) {
      finalHtml += `<span class="stream-caret">▍</span>`;
    }
    return finalHtml;
  }

  window.AstraMarkdown = {
    escapeHtml,
    renderMarkdown,
  };
})();
