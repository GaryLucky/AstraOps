# AstraOps Web Console (`frontend/`)

本目录包含 [FastAPI 工作台 v0.1](#fastapi-工作台-v01) 和可离线使用的本地文件控制台。两者均使用静态 HTML、CSS 和 JavaScript，无需前端构建。

## 本地文件控制台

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

## FastAPI 工作台 v0.1

在仓库根目录安装 Web 依赖并启动本机服务。下面的安装命令包含 DeepSeek 适配器，使用其他模型时安装对应的可选依赖。

```powershell
python -m pip install -e ".[web,deepseek]"
python -m uvicorn astraops_web.main:app --host 127.0.0.1 --port 8765 --no-proxy-headers
```

打开 [AstraOps 工作台](http://127.0.0.1:8765/)，可新建会话、查看已保存的对话、发送消息和处理工具审批。网页使用后端提供的同源 API，无需前端构建步骤。模型配置沿用仓库根目录的 `.env`。源码启动默认打开 `workspace/`，可用环境变量 `ASTRAOPS_WEB_WORKSPACE` 指定其他工作区。若 CLI 已占用目标工作区，关闭该 CLI 或为 Web 选择独立工作区。

[接口契约](../backend/API-v0.1.md) · [本机交互文档](http://127.0.0.1:8765/docs)
