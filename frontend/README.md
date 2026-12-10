# AstraOps Web Console (`frontend/`)

本目录为 **AstraOps**（1 基座 + 13 子引擎 LangChain/LangGraph 运行时）的纯静态 HTML 前端控制台，**零外部 CDN 依赖、零构建步骤、对 `backend/` 零侵入修改**。

## 启动方式

### 方式 1：直接双击打开（支持 `file://` 离线运行）
直接在资源管理器或浏览器中打开 `frontend/index.html`，无需任何本地服务器即可体验完整界面与沙箱演示，也可直接点击顶部 **「📂 绑定本地 Workspace」** 选择 `AstraOps/workspace` 目录加载真实数据。

### 方式 2：通过 VS Code Live Server 或 Python 静态服务打开（推荐）
```powershell
cd e:\BaiduSyncdisk\github\AstraOps\frontend
python -m http.server 5173
```
浏览器访问 `http://127.0.0.1:5173`：
- 点击顶部 **「📂 绑定本地 Workspace」** 选择 `e:\BaiduSyncdisk\github\AstraOps\workspace`（或项目根目录）：
  - 自动解析 `.agent/traces/trace_*.jsonl` 全链路事件与耗时/Token 指标；
  - 自动解析 `.transcripts/transcript_*.jsonl` 历史完整对话与工具调用卡片；
  - 自动解析 `.memory/*.md` YAML Frontmatter 长期记忆卡片；
  - 自动解析 `.tasks/task_*.json`、`.scheduled_tasks.json`、`.mailboxes/*.jsonl`；
  - **支持 1.8 秒自动轮询刷新**——一边在终端运行 `python main.py`，一边在浏览器实时观测调用链瀑布流与记忆更新！

## 预留 Backend HTTP API 契约（供后续后端接入 FastAPI）

切换顶部 **「🔌 Backend API」** 模式后，前端默认请求：
- `POST /api/chat`：请求体 `{ "thread_id": "default", "prompt": "..." }`，返回 `TurnOutcome` JSON（`status`, `reply_text`, `tokens`, `turns`, `pending_interrupts`）。
