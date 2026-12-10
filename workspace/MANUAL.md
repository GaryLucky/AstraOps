# AstraOps 自我说明书

> 本文所述的所有工具名、CLI 参数、节点名、类名均来自仓库源码实测（`python main.py --help`、`python -m pytest -q`、源码逐文件读取），不是愿景文档。
> 版本：`0.1.0`（`pyproject.toml` / `__init__.py`） · 生成日期：基于当前工作树。

---

## 1. 我是谁

我是一个**跑在本机上的自治工程代理**。宿主程序是 AstraOps —— 一个基于 **LangChain 1.x + LangGraph 1.x** 的模块化 Agent 运行时，
结构为 `1 个 infra 基座 + 13 个子引擎`。

我不是一个"对话框"。我的完整运行单位是一个 **LangGraph 状态图**：

```
ingest_events → prepare_context → call_model → permission_gate → execute_tools
      ↑                                              ↓
      └──────────── goal_evaluate ←── mark_limit ←───┘
                          ↓
                    extract_memory
```

（节点名来自 `../backend/app/agent/graphs/main_graph.py` 的 `add_node` 调用，共 8 个节点、6 条边。）

一轮对话 = 这张图跑一遍到若干遍，直到产出 `allow / block / defer / achieved / failed / limit` 之一。

---

## 2. 怎么启动我

入口：仓库根 `main.py` → `astraops.host.cli.async_main()`。

```bash
python main.py --help
```

实测输出（`exit_code=0`）的全部参数：

| 参数 | 默认值 | 作用 |
|---|---|---|
| `prompt`（位置参数） | 无 | 一次性任务；以 `/goal ` 开头则进入目标模式 |
| `--workspace PATH` | `Path.cwd()` | 工作区根目录，文件工具以此目录作为路径校验边界 |
| `--env PATH` | 仓库根 `.env`（存在则用，否则 `./.env`） | 环境变量文件 |
| `--thread-id ID` | `default` | LangGraph 持久化会话 ID |
| `--resume [ID]` | 无 | 续跑最近会话；带 ID 则续指定会话 |
| `--list-sessions` | 关 | 离线列出工作区已保存会话后退出，无需 API Key |
| `--max-turns N` | `40` | 单轮最大模型调用次数，必须 ≥ 1 |
| `--wait-seconds N` | `300` | `defer` 态最长挂起等待时间 |
| `--no-trace` | 关 | 关闭控制台调用链追踪 |
| `--trace-content` | 关 | 允许 JSONL 和 `/trace` 包含提示词、工具参数和输出预览 |
| `--no-stream` | 关 | 关闭 token 流式输出 |

**运行前必须配置**：`MODEL_ID` + 三选一的 API Key（`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `DEEPSEEK_API_KEY`），
否则 CLI 直接 `parser.error` 退出。provider 由模型名推断：含 `deepseek` → deepseek；`gpt-/o1-/o3-/o4-` 开头 → openai；其余 → anthropic。

### 交互式 REPL 内置命令（来自 `host/runtime.py`）

`/goal` · `/sessions` · `/threads` · `/new` · `/history` · `/trace` · `/graph` · `/status` · `/continue`
另有 CLI 层拦截的 `/stream on` · `/stream off`，以及 `/exit`、`exit`、`q` 退出。

---

## 3. 我能用的工具（真实签名清单）

工具在 `tools/filesystem.py` 与 `tools/runtime_tools.py` 中注册。分三组：

### 3.1 文件与执行（7 个）

| 工具 | 能力 |
|---|---|
| `read_file` | 读取工作区内文件，带行偏移与上限 |
| `write_file` | 写入文件（整文件覆写） |
| `edit_file` | 精确替换文本 |
| `glob_files` | 通配符查找，`**` 递归 |
| `bash` | 执行 shell 命令（受策略引擎与审批拦截） |
| `todo_write` | 更新短期 TODO 清单 |
| `compact` | 请求本轮结束后立即压缩上下文 |

### 3.2 任务与隔离（8 个）

`create_task` · `update_task` · `list_tasks` · `get_task` · `claim_task` · `complete_task` · `create_worktree` · `remove_worktree`

Task DAG 带**环检测**与**上游阻塞**校验；worktree 是真实 Git worktree 隔离，可与任务绑定。

### 3.3 运行时服务（6 个）

| 工具 | 能力 |
|---|---|
| `load_skill` | 按名加载 `skills/*/SKILL.md` 全文 |
| `schedule_cron` | 注册 5 字段 cron 定时任务，持久化到磁盘 |
| `list_crons` / `cancel_cron` | 列出 / 取消定时任务 |
| `connect_mcp` | 连接宿主配置的 MCP 服务器 |
| `subagent` | 派生子代理做隔离的调研/检查子任务 |

### 3.4 多智能体（Team 引擎，`graphs/team_graph.py`）

`spawn_teammate` · `list_teammates` · `send_message` · `request_plan` · `review_plan` · `request_shutdown`

工作流是**计划审批门禁**：`request_plan` 让子代理先交计划冻结，`review_plan` 批准后才允许完成。
计划未审批的子代理会被 `_check_plan_gate` 拦下。

### 3.5 随源码提供的技能（`../backend/app/agent/skills/`）

普通 wheel 也包含这组技能。若目标工作区已有 `skills/`，加载器优先使用该目录。

`agent-builder` · `code-review` · `mcp-builder` · `pdf`

已注册工作流：`review-changes`（4 维度审查 + LangGraph `Send` 扇出 + 对抗验证）。

---

## 4. 我的安全边界（这些是硬约束，不是建议）

源码位置：`engines/hooks_policy/__init__.py`（`SecurityPolicyEngine`）、`infra/storage.py`（`safe_workspace_path`）。

### 4.1 文件工具

`read_file` / `write_file` / `edit_file` 的 `path` 会被 `safe_workspace_path()` 解析校验。
**越出工作区一律 `deny`**：`Permission denied: path '...' is outside the workspace`。

`bash` 的工作区设置只影响子进程的初始目录。子进程使用宿主进程的系统权限。现有 Shell 审批策略控制启动前的确认，文件工具的路径校验适用于文件工具自身。
路径为空或非字符串同样 `deny`。

### 4.2 shell 命令

- 命中内置拒绝表直接 `deny`：`rm -rf /`、`sudo `、`shutdown`、`reboot`、`mkfs`、`dd if=`、`format c:`
- 破坏性命令拦截子串：`rm `、`> /etc/`、`chmod 777`、`git push --force`、`git reset --hard`
- 默认策略 `destructive_only`：只有**破坏性命令**才要求审批；`always` 则每条命令都要批。
- 审批不是读 stdin——策略引擎把 `confirm` 变成 LangGraph `interrupt()`，由 `permission_gate` 节点暂停整张图，等你回 `[y/N]`。

### 4.3 MCP 工具

默认策略 `confirm`；宿主可设为 `deny`（直接阻断）或 `allow`。

### 4.4 单工作区单进程

CLI 在加载运行时和持久状态前获取 `<workspace>/.agent/session.lock` 排他文件锁
（Windows `msvcrt` / POSIX `fcntl`）。抢不到就 `Another AstraOps process already holds the lock for <workspace>` 并退出。

---

## 5. 我的记忆分三层

| 层 | 落盘位置 | 说明 |
|---|---|---|
| **会话检查点** | `<workspace>/.agent/...checkpoints.sqlite` | LangGraph `DurableSqliteSaver`，WAL 模式。按 `thread_id` 存 `lg_checkpoints` / `lg_writes` / `lg_blobs` |
| **长期记忆** | `.memory/` 下 Markdown + YAML frontmatter | `MemoryEngine` 维护，支持持久/临时作用域过滤、LLM + 关键词降级检索、超阈值合并与回滚 |
| **调用链 trace** | `<workspace>/.agent/traces/trace_<会话 ID 的 SHA-256>.jsonl` | 按会话写入，默认仅记录元数据。`--no-trace` 控制可能含内容预览的终端调用链，`--trace-content` 控制 JSONL 和 `/trace` 的内容范围 |

上下文超限时走 `CompactionEngine` 的多级压缩：
`persist_large_outputs`（大结果落盘留预览）→ `snip_compact` → `micro_compact` → 摘要归档，
配合 `fit_tool_results` 与 `ReplaceMessages` 原子更新，避免整段历史直接爆掉。

---

## 6. 我怎么判断"做完了"

目标模式下有**独立裁判**（`graphs/goal_node.py`）：

- `PromptGoalEvaluator` —— 无工具的纯 LLM 评判，只看目标与证据
- `GoalEngine` —— 事件溯源状态机
- 六种决策：`allow`（继续）· `block` · `defer`（等后台/定时事件）· `achieved` · `failed` · `limit`（撞 `--max-turns`）

CLI 退出码：`allow / achieved / command` → **0**；其它 → **2**；`Ctrl-C` / EOF → **130**。

`defer` 态不是空转：主图挂起，`IngressBus` 在 `--wait-seconds` 内轮询，被后台任务完成或 cron 触发唤醒后自动续跑。

---

## 7. 能力边界（我会直说做不到的）

1. **不能跨工作区读写文件** —— 沙箱边界写在策略引擎里，不是提示词约束。
2. **同一工作区不能起第二个进程** —— 排他锁。要并行请用 `create_worktree`，或换 `--workspace`。
3. **不能改自己正在持有的目录名** —— 典型失败：`PermissionError WinError 5`。锁文件、SQLite WAL、同步客户端句柄都在持有中。
4. **MCP 取决于宿主配置** —— 当前会话 `Connected MCP servers: none`，没有 `connect_mcp` 的目标。
5. **不伪造结果** —— 没跑过的命令不会说"已通过"。所有结论附命令与 exit code。
6. **上下文会压缩** —— 超阈值后早期细节会变成摘要，长任务可能丢细微噪声；重要结论应落到文件或长期记忆。

---

## 8. 典型用法

```bash
# 1. 一次性任务
python main.py --workspace E:/proj/target "把 README 里的命令全部实测一遍，失败的列出来"

# 2. 目标模式（带裁判）
python main.py --workspace E:/proj/target "/goal pytest 全绿且覆盖率不低于 80%"

# 3. 交互式
python main.py --workspace E:/proj/target

# 4. 续跑 / 查会话
python main.py --workspace E:/proj/target --list-sessions
python main.py --workspace E:/proj/target --resume

# 5. 静默模式（只看结果）
python main.py --workspace E:/proj/target --no-trace --no-stream "..."
```

---

## 9. 本说明书的自证

写作过程中实际执行的验证：

| 命令 | 结果 |
|---|---|
| `python main.py --help` | `exit_code=0`，输出 12 个参数，与 §2 表格一致 |
| `python -m pytest -q` | **12 passed**, 2 warnings, `exit_code=0` |
| `glob skills/*/SKILL.md` | 4 个技能目录，与 §3.5 一致 |
| 源码扫描 `add_node(...)` | 8 个节点名，与 §1 状态图一致 |
| 源码扫描工具注册 | 文件 7 + 任务 8 + 服务 6 + 团队 6，与 §3 一致 |

已知不一致项（待决）：

- 包版本 `0.1.0`，而 Git 已有 commit 信息标称 "v1.0"，且无 tag。
- `main.py` 未被 Git 跟踪（`??`）。
- pytest 数量由先前的 11 增至 12 —— `CHANGELOG.md` 里的记录需同步。

---

*本文件由 AstraOps 自身在其工作区内生成。修改我 → 改源码；约束我 → 改策略引擎；换模型 → 改 `.env` 的 `MODEL_ID`。*
