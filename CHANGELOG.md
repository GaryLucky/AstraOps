# AstraOps 版本更新说明（CHANGELOG）

> 本文档基于对仓库 `E:\BaiduSyncdisk\github\AstraOps` 的实际代码与 Git 历史的审查生成。
> 审查时间：代码快照 HEAD = `c8e22f8`（工作区有未提交改动，详见「未发布变更」）。

---

## 版本总览

| 版本 | Git Commit | 类型 | 说明 |
|---|---|---|---|
| `0.1.0` | `c8e22f8` | feat: v0.1 | 全部核心代码首次落地（49 文件 / +8295 行） |
| `1.0`（文档里程碑） | `5d0056a` | feat: v1.0 | 仅新增 README 架构与使用文档（+41 行） |
| 未发布 | 工作区 | fix / chore | CLI 默认 `.env` 自动发现、根目录启动器 `main.py` |

**当前包版本**：`pyproject.toml` → `version = "0.1.0"`；`src/astraops/__init__.py` → `__version__ = "0.1.0"`
**代码规模**：`src/astraops` 34 个 Python 模块 / 5,962 行；`tests` 2 个测试文件 / 559 行
**测试状态**：`python -m pytest -q` → **11 passed**, 2 warnings（exit code 0）

> ⚠️ 版本号一致性提示：Git 提交信息里写了 `feat: v1.0`，但包元数据仍停留在 `0.1.0`。若要正式发布 v1.0，需同步升级 `pyproject.toml` 与 `__init__.py` 中的版本号，并打 Git tag。

---

## v0.1.0 — 首个可用版本（对应提交 `c8e22f8`）

### ✨ 新增：1 个基座 + 13 子引擎的模块化自治 Agent 运行时

基于 **LangChain 1.x + LangGraph 1.x** 重构，脱胎于 `aitrace` 四大引擎解耦方案。

#### 基座层 — `astraops.infra`
- `locking.py`：跨平台文件锁（Windows `msvcrt` + POSIX `fcntl`），`LockBusyError` 语义化冲突。
- `storage.py`：原子 JSON 写入 `atomic_write_json`、工作区路径边界校验 `safe_workspace_path`（越界抛 `WorkspaceBoundaryError`）。
- `checkpointer.py`：WAL 模式持久化 `DurableSqliteSaver`，支持进程重启后续跑。
- `llm.py`：多模型工厂接入 + 离线测试替身 `ScriptedChatModel`、`AnthropicMessagesChatModel`。
- `text.py`：消息角色识别、Markdown 围栏剥离、JSON 对象/数组抽取、Token 用量提取。

#### 引擎 1 — 总线引擎 `engines.bus`
- `EventBus`：Pub/Sub + 有序拦截链（`InterceptVerdict` 决定放行/阻断）。
- `IngressBus`：持久化 `ack/nack` 统一唤醒队列（`InboundEvent`）。
- `MailboxBus`：智能体点对点持久化信箱、协议请求关联 `ProtocolRequest`。
- 统一门面 `AstraBus`。

#### 引擎 2 — 记忆引擎 `engines.memory`
- Markdown + YAML Frontmatter 长期记忆解析（`parse_frontmatter`、`memory_slug`）。
- 持久/临时作用域过滤、LLM + 关键词降级检索、超阈值合并与回滚。
- 同步桥接 LangGraph `BaseStore`。

#### 引擎 3 — 工作流图 `graphs.workflow_graph`（最大模块，614 行）
- 受信任工作流注册表 + LangGraph `Send` **动态扇出子图**。
- 语义键 JSONL Journal 断点续跑（`WorkflowJournal`）。
- `TokenBudget` / `SharedRunLimits` 预算与并发守卫；`SimpleJsonSchema` 轻量输入校验。
- 内置示例工作流 `review_changes_langgraph_workflow`。

#### 引擎 4 — 目标节点 `graphs.goal_node`
- `PromptGoalEvaluator`：无工具独立裁判。
- `GoalEngine`：事件溯源目标状态机，支持 `allow / block / defer / achieved / failed / limit` 六种决策（`StopDecision`）。

#### 引擎 5 — 技能引擎 `engines.skills`
- 扫描 `skills/*/SKILL.md`（`SkillRecord`），两阶段按需注入上下文。
- 仓库内置 4 个技能：`agent-builder`、`code-review`、`mcp-builder`、`pdf`（含脚本与参考实现）。

#### 引擎 6 — 定时引擎 `engines.cron`
- 5 字段 Cron 表达式校验与匹配（`validate_cron_expression`、`cron_matches`）。
- 持久化任务 `CronJob`，触发后直接投递 `IngressBus`。

#### 引擎 7 — 上下文压缩引擎 `engines.compaction`
- 面向 `BaseMessage` 的 **5 级压缩**：大结果落盘预览 → 预算裁剪 → snip → micro → 摘要归档。
- `prompt_too_long` 应急压缩，配合 `ReplaceMessages` 原子更新并保留工具消息配对。

#### 引擎 8 — 钩子与安全策略 `engines.hooks_policy`
- 纯安全策略引擎 `SecurityPolicyEngine`：危险命令黑名单（`is_destructive_command`）、工作区路径边界、MCP `allow_tools` 白名单。
- 挂载到 `EventBus` 拦截链，并与 LangGraph `interrupt()` 联动做人工确认。

#### 引擎 9 — MCP 引擎 `engines.mcp`
- 真实 JSON-RPC 2.0 **Stdio MCP 客户端** `StdioMCPClient` + 内存适配器 `InMemoryMCPServer`。
- 自动生成带策略保护的 LangChain `StructuredTool`；名称规范化 `normalize_mcp_name`。

#### 引擎 10 — 后台任务引擎 `engines.background`
- 跨平台可控进程组后台任务池 `BackgroundEngine`（`BackgroundTaskRecord`）。
- 进程树终止 `terminate_process_tree`；完成后通过 `IngressBus` 唤醒 `defer` 态主图。

#### 引擎 11 — 任务与 Worktree 引擎 `engines.task_worktree`
- 持久化 Task DAG：环检测、阻塞检查（`TaskRecord`）。
- Git Worktree 隔离工作区，通过 `EventBus` 完全解耦，零 `globals()`。

#### 引擎 12 — 多智能体协作 `graphs.team_graph`
- 基于 LangChain `create_agent` + `MailboxBus` 的 Teammate 协作与计划审批网关。

#### 引擎 13 — 主图 `graphs.main_graph`
- LangGraph 主状态图：`ingest_events → prepare_context → call_model → permission_gate (interrupt) → execute_tools → goal_evaluate → extract_memory`。
- 轻量 `SubagentEngine` 子代理派生；`AgentState` + `messages_reducer` / `ReplaceMessages` 状态更新。

#### 主机与工具层
- `host/runtime.py`：`AstraRuntime` 编排入口、`TurnOutcome` 回合结果（含中断待办）。
- `host/cli.py`：一次性任务 / `/goal` 目标模式 / 交互 REPL / interrupt 权限确认。
- `tools/filesystem.py`、`tools/runtime_tools.py`：文件系统工具与运行时服务工具（后台、定时、任务、Worktree 等）注册。

#### 工程与配置
- `pyproject.toml`：可编辑安装、可选依赖组（`openai` / `deepseek` / `anthropic` / `dev`）、`astraops` 命令行入口、pytest `asyncio_mode=auto`。
- `.env.example`：Provider / Model / Goal 裁判模型 / API Key 模板。
- 测试：`test_bus_and_domain_engines.py`（总线、记忆、技能、Cron、锁、5 级压缩、任务 DAG）与 `test_langgraph_runtime_integration.py`（目标循环与 SQLite 重启恢复、最大轮次、权限中断、后台 defer 唤醒、Send 扇出重试与 Journal 续跑、真实 Stdio MCP + 子代理 + 团队协作），共 11 项全绿。

---

## v1.0 文档里程碑 — 提交 `5d0056a`

### 📝 文档
- 新增 `README.md`（41 行）：13 引擎架构总览表、快速启动与测试指引（Conda `astraops` 环境 + DeepSeek）、一次性任务 / `/goal` / 交互 REPL 用法。

> 该提交不含代码变更，实际功能面即 v0.1.0 全部内容。

---

## 未发布变更（工作区未提交）

### 🐛 修复
- **`src/astraops/host/cli.py`**：`--env` 的默认值改为智能发现——先取当前目录 `.env`，若不存在则回退到仓库根目录 `.env`（`Path(__file__).resolve().parents[3] / ".env"`）。
  - 影响：在任意工作目录下运行 `astraops` 都能自动加载仓库根 `.env` 中的 DeepSeek 配置，修复此前必须显式传 `--env` 的问题。
  - 证据：`git diff src/astraops/host/cli.py`（+5 / −1 行）。

### 🧰 新增
- **`main.py`**（项目根目录，未纳入 Git）：开发者启动器，自动把 `src` 注入 `sys.path` 后调用 `main_sync()`，便于 VS Code 直接 Run。

---

## 已知告警与后续建议

| 项目 | 说明 |
|---|---|
| Pydantic V1 兼容告警 | `langchain_core` 在 Python 3.14 下提示 V1 API 不兼容；`requires-python >=3.11`，本地实测跑在 3.14 |
| LangChain 序列化告警 | `JsonPlusSerializer` 的 `allowed_objects` 默认值未来将变更，建议显式指定 |
| 版本号未对齐 | Git 有 `feat: v1.0`，但包版本仍为 `0.1.0`，建议统一并打 tag |
| `main.py` 未入库 | 建议 `git add main.py` 或加入 `.gitignore`，避免状态长期处于未跟踪 |

---

## 验证记录

```text
$ python -m pytest -q
...........                                                              [100%]
11 passed, 2 warnings in 1.31s
exit code = 0

$ git --no-pager show --stat --oneline c8e22f8   → 49 files changed, 8295 insertions(+)
$ git --no-pager show --stat --oneline 5d0056a   → README.md | 41 +（1 file changed）
$ git status --short                              →  M src/astraops/host/cli.py
                                                    ?? main.py
```
