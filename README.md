# AstraOps

AstraOps 是一个基于 **LangChain 1.x + LangGraph 1.x** 的模块化 Agent 运行时，提供本地 Web 工作台和命令行入口。工作台使用 **Vue 3 + TypeScript**，通过 FastAPI 与 Agent 通信。

[本地启动](#快速启动) · [前端开发](frontend/README.md#本地开发) · [API 契约](backend/API-v0.1.md)

## 工作台预览

### 执行计划与调用过程

Agent 调用 `todo_write` 时，对话会显示每个步骤的状态、完成数量和进度条。展开「调用过程」可以查看模型调用、工具执行、审批和耗时。回复支持流式输出与 Markdown 渲染。

![AstraOps 工作台展示执行计划、调用过程入口和会话详情](docs/images/workbench-plan.png)

### 定时任务回到原会话

可以在对话中安排一次性或周期任务。任务到期后，后台将事件投递给对应会话，工作台会显示触发记录、调用过程和 Agent 回复。下图展示了一次两分钟后的问候。

![AstraOps 的一次性问候任务在原会话触发并显示回复](docs/images/scheduled-reply.png)

## 快速启动

后端需要 Python 3.11 及以上。前端需要 Node.js 20.19.x 或 22.12.0 及以上。以下命令在 PowerShell 中运行。

### 配置模型

在仓库根目录使用已准备好的 Python 环境安装 Web 和 DeepSeek 依赖。首次配置时，从示例创建 `.env`，然后在文件中填写 `DEEPSEEK_API_KEY`。

```powershell
python -m pip install -e ".[web,deepseek]"
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

### 启动 Web 工作台

在仓库根目录启动 FastAPI。

```powershell
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

另开一个终端，从仓库根目录启动前端。

```powershell
cd frontend
npm ci
npm run dev
```

打开 [AstraOps 工作台](http://127.0.0.1:5173/) 或 [FastAPI 接口文档](http://127.0.0.1:8000/docs)。Web 默认使用 `workspace/`。如果要同时运行 CLI 和 Web，可以用 CLI 的 `--workspace` 或后端的 `ASTRAOPS_WEB_WORKSPACE` 为两者指定不同工作区。

### 启动 CLI

在仓库根目录启动交互模式或执行一个明确目标。

```powershell
python main.py --workspace ./workspace
python main.py --workspace ./workspace "/goal 找出项目的测试入口并给出验证步骤"
```

可编辑安装后也可以使用 `astraops` 命令。Agent 代码位于 [backend/app/agent/](backend/app/agent/)，工作台源码位于 [frontend/src/](frontend/src/)。

## 架构概览

AstraOps 源自 `aitrace` 的四引擎方案，当前由一个基础设施层和 13 个子引擎组成。

| 编号 | 模块路径 | 职责与特性 |
|---:|---|---|
| 0 | `backend.app.infra` | 跨平台锁（Windows `msvcrt` + POSIX `fcntl`）、原子 JSON、WAL 模式持久化 `DurableSqliteSaver`、多模型工厂与离线测试替身 `ScriptedChatModel` |
| 1 | `backend.app.agent.engines.bus` | **独立总线引擎 (`AstraBus`)**：`EventBus`（Pub/Sub + 有序拦截链）、`IngressBus`（持久化 `ack/nack` 统一唤醒队列）、`MailboxBus`（点对点持久化信箱与协议关联） |
| 2 | `backend.app.agent.engines.memory` | Markdown + YAML Frontmatter 长期记忆、持久/临时作用域过滤、LLM+关键词降级检索、超阈值合并与回滚，同步桥接 LangGraph `BaseStore` |
| 3 | `backend.app.agent.graphs.workflow_graph` | 受信任工作流注册表 + **LangGraph `Send` 动态扇出子图** + 语义键 JSONL Journal 断点续跑 + Token 预算与并发守卫 |
| 4 | `backend.app.agent.graphs.goal_node` | 独立无工具裁判 (`PromptGoalEvaluator`) + 事件溯源目标状态机 (`GoalEngine`) + `allow / block / defer / achieved / failed / limit` 决策 |
| 5 | `backend.app.agent.engines.skills` | `skills/*/SKILL.md` 扫描与两阶段按需注入 |
| 6 | `backend.app.agent.engines.cron` | 5 字段 Cron 表达式校验匹配与持久化定时任务，触发后直接投递 `IngressBus` |
| 7 | `backend.app.agent.engines.compaction` | 面向 `BaseMessage` 的 **5 级上下文压缩**（大结果落盘预览 → 预算 → snip → micro → 摘要归档 + `prompt_too_long` 应急压缩），配合 `ReplaceMessages` 原子更新 |
| 8 | `backend.app.agent.engines.hooks_policy` | 纯安全策略引擎（黑名单、工作区路径边界、MCP `allow_tools` 白名单），挂载到 `EventBus` 拦截器并与 `interrupt()` 联动 |
| 9 | `backend.app.agent.engines.mcp` | 真实 JSON-RPC 2.0 Stdio MCP 客户端 + 内存 MCP 适配器，自动生成带策略保护的 LangChain `StructuredTool` |
| 10 | `backend.app.agent.engines.background` | 跨平台可控进程组后台任务池，完成后通过 `IngressBus` 唤醒 `defer` 态主图 |
| 11 | `backend.app.agent.engines.task_worktree` | 持久化 Task DAG（环检测、阻塞检查）+ Git Worktree 隔离工作区（通过 `EventBus` 完全解耦，零 `globals()`） |
| 12 | `backend.app.agent.graphs.team_graph` | 基于 LangChain `create_agent` + `MailboxBus` 的多智能体 Teammate 协作与计划审批网关 |
| 13 | `backend.app.agent.graphs.main_graph` | LangGraph 主状态图（`ingest_events -> prepare_context -> call_model -> permission_gate (interrupt) -> execute_tools -> goal_evaluate -> extract_memory`）+ 轻量 `SubagentEngine` |

## 测试与构建

```powershell
python -m pip install -e ".[web,deepseek,dev]"
$env:LANGSMITH_TRACING = "false"
python -m pytest -q

cd frontend
npm ci
npm run build
```
