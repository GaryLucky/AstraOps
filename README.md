# AstraOps

Web v0.1 提供同源 FastAPI 工作台。启动方式见 [前端说明](frontend/README.md#fastapi-工作台-v01)，API 约定见 [接口契约](backend/API-v0.1.md)。

基于 **LangChain 1.x + LangGraph 1.x** 重构的 **13 子引擎模块化自治 Agent 运行时**（脱胎于 `aitrace` 四大引擎解耦方案）。

## 架构概览：1 个基座 + 13 个独立子引擎

| 编号 | 模块路径 | 职责与特性 |
|---:|---|---|
| 0 | `astraops.infra` | 跨平台锁（Windows `msvcrt` + POSIX `fcntl`）、原子 JSON、WAL 模式持久化 `DurableSqliteSaver`、多模型工厂与离线测试替身 `ScriptedChatModel` |
| 1 | `astraops.engines.bus` | **独立总线引擎 (`AstraBus`)**：`EventBus`（Pub/Sub + 有序拦截链）、`IngressBus`（持久化 `ack/nack` 统一唤醒队列）、`MailboxBus`（点对点持久化信箱与协议关联） |
| 2 | `astraops.engines.memory` | Markdown + YAML Frontmatter 长期记忆、持久/临时作用域过滤、LLM+关键词降级检索、超阈值合并与回滚，同步桥接 LangGraph `BaseStore` |
| 3 | `astraops.graphs.workflow_graph` | 受信任工作流注册表 + **LangGraph `Send` 动态扇出子图** + 语义键 JSONL Journal 断点续跑 + Token 预算与并发守卫 |
| 4 | `astraops.graphs.goal_node` | 独立无工具裁判 (`PromptGoalEvaluator`) + 事件溯源目标状态机 (`GoalEngine`) + `allow / block / defer / achieved / failed / limit` 决策 |
| 5 | `astraops.engines.skills` | `skills/*/SKILL.md` 扫描与两阶段按需注入 |
| 6 | `astraops.engines.cron` | 5 字段 Cron 表达式校验匹配与持久化定时任务，触发后直接投递 `IngressBus` |
| 7 | `astraops.engines.compaction` | 面向 `BaseMessage` 的 **5 级上下文压缩**（大结果落盘预览 → 预算 → snip → micro → 摘要归档 + `prompt_too_long` 应急压缩），配合 `ReplaceMessages` 原子更新 |
| 8 | `astraops.engines.hooks_policy` | 纯安全策略引擎（黑名单、工作区路径边界、MCP `allow_tools` 白名单），挂载到 `EventBus` 拦截器并与 `interrupt()` 联动 |
| 9 | `astraops.engines.mcp` | 真实 JSON-RPC 2.0 Stdio MCP 客户端 + 内存 MCP 适配器，自动生成带策略保护的 LangChain `StructuredTool` |
| 10 | `astraops.engines.background` | 跨平台可控进程组后台任务池，完成后通过 `IngressBus` 唤醒 `defer` 态主图 |
| 11 | `astraops.engines.task_worktree` | 持久化 Task DAG（环检测、阻塞检查）+ Git Worktree 隔离工作区（通过 `EventBus` 完全解耦，零 `globals()`） |
| 12 | `astraops.graphs.team_graph` | 基于 LangChain `create_agent` + `MailboxBus` 的多智能体 Teammate 协作与计划审批网关 |
| 13 | `astraops.graphs.main_graph` | LangGraph 主状态图（`ingest_events -> prepare_context -> call_model -> permission_gate (interrupt) -> execute_tools -> goal_evaluate -> extract_memory`）+ 轻量 `SubagentEngine` |

## 快速启动与测试（Conda `astraops` 环境 + DeepSeek）

当前已创建独立 Conda 环境 `astraops`（Python 3.12）并完成可编辑安装与 `.env`（`deepseek-chat`）配置：

```powershell
# 1. 激活 Conda 环境
conda activate astraops

# 2. 运行全套离线自动化验收测试（11 项全绿）
$env:LANGSMITH_TRACING = "false"
pytest -v

# 3. 单次任务或 /goal 目标模式（自动加载项目根目录 .env 中的 DeepSeek 配置）
astraops --workspace /path/to/target_project --env e:\BaiduSyncdisk\github\AstraOps\.env "/goal 你的可验证目标"

# 4. 进入交互式 REPL（支持 /goal · /status · /continue · interrupt 权限确认 · 后台/定时自动唤醒）
astraops --workspace /path/to/target_project --env e:\BaiduSyncdisk\github\AstraOps\.env
```
