# AstraOps

AstraOps 是一个基于 **LangChain 1.x + LangGraph 1.x** 的本地 Agent 运行时。它能把一个请求拆成可跟踪的执行计划，调用工具或委派给其他 Agent，并把会话、审批和执行记录保存到工作区。你可以通过 **Vue 3 + TypeScript** 工作台交互，也可以从 Python CLI 运行同一套 Agent。

[工作台预览](#工作台预览) · [快速启动](#快速启动) · [系统架构](#系统架构) · [前端开发](frontend/README.md#本地开发) · [API 契约](backend/API-v0.1.md)

## 工作台预览

### 执行计划与调用过程

Agent 调用 `todo_write` 时，对话会显示每个步骤的状态、完成数量和进度条。展开「调用过程」可以查看模型调用、工具执行、审批和耗时。回复支持流式输出与 Markdown 渲染。

![AstraOps 工作台展示执行计划、调用过程入口和会话详情](docs/images/workbench-plan.png)

### 三层 Skills 配置中心

点击左下角「设置 · 技能与模型 → Skills 技能库」打开配置中心，可以查看内置、工作区和外部全局技能，预览技能源码，并新建自定义技能。保存后下一轮对话立即生效。

![AstraOps 三层 Skills 配置中心，展示技能列表、详情与源码预览](docs/images/skills-center.png)

### 数据库结构分析

这个示例连接 Docker 中的 MySQL，分析 `news_app` 数据库的表结构、表间关系与索引设计，并生成 Mermaid ER 图、优化建议和数据库设计评分。工作台展示执行计划、工具调用记录和分析报告。

![AstraOps 数据库分析任务，展示已完成的执行计划和 news_app 数据库分析报告](docs/images/database-analysis.png)

## 快速启动

后端需要 Python 3.11 及以上。前端需要 Node.js 20.19.x 或 22.12.0 及以上。以下命令在 PowerShell 中运行。

### 配置模型

在仓库根目录安装 Web 和模型依赖。启动后可直接在工作台「设置 → 模型与连接」选择协议，填写模型 ID、接口地址和密钥。也可以用 [.env.example](.env.example) 配置启动默认值。

```powershell
python -m pip install -e ".[web,deepseek]"
```

| 协议 | `LLM_PROVIDER` | 地址变量及默认值 | 凭据 |
|---|---|---|---|
| Claude Messages | `anthropic` 或 `claude` | `ANTHROPIC_BASE_URL` 默认 `https://api.anthropic.com` | `ANTHROPIC_API_KEY`，使用 Bearer 的网关可设置 `ANTHROPIC_AUTH_TOKEN` |
| OpenAI Chat Completions | `openai` | `OPENAI_BASE_URL` 默认 `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| DeepSeek | `deepseek` | `DEEPSEEK_BASE_URL` 默认 `https://api.deepseek.com` | `DEEPSEEK_API_KEY` |

两种兼容接口均可使用服务商提供的自定义模型 ID。Claude 请求会追加 `/v1/messages`，OpenAI 请求会追加 `/chat/completions`。也可以直接粘贴完整端点。使用环境变量时设定 `MODEL_ID`，独立评估、审查和备用模型需在同一服务上可用。 [Claude Messages](https://platform.claude.com/docs/en/api/messages/create) · [OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)

「测试连接」向所填地址发送一条简短请求。「保存并使用」切换当前 Web 工作区的模型，下一轮生效。切换到其他协议、地址或模型 ID 时，评估和审查跟随新模型，原服务的备用模型暂停使用。切回默认配置后恢复原设置。

Web 端优先使用当前工作区保存的配置。界面输入的新密钥以明文存放于 `.agent/model-connections.json`，已在 Git 忽略范围内。沿用环境变量中的密钥时只保存连接参数。浏览器只接收密钥是否已配置的标记。CLI 继续读取环境变量和 `.env`。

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

初次使用可以试试这两条请求。多步骤任务在 Agent 创建清单后会显示执行计划。定时任务到期时需要后端保持运行。

- 「检查当前工作区，分三步列出测试入口，最后汇总验证结果。」
- 「两分钟后在这个会话里发一条问候，只执行一次。」

### 工作台命令

在输入框键入 `/` 查看命令。用 ↑ ↓ 选择，Tab 补全，Esc 收起。输入完整命令后按 Enter 执行。发送 `/help` 也可以查看用法并点击填入。

| 命令 | 用法 |
|---|---|
| `/goal 完成条件` | 设置目标并立即执行。目标卡片显示耗时、主模型 Token 用量和每次核验的理由。条件最多 4000 字符。 |
| `/goal`、`/goal clear` | 查看最近目标或清除活动目标。清除目标不会终止正在运行的进程。 |
| `/continue` | 继续活动目标或上一条请求。空会话会提示先发送任务。 |
| `/status`、`/trace` | 查看会话状态或展开最近的调用记录。 |
| `/permissions`、`/permissions revoke 授权ID` | 查看本会话的待审批请求和有效授权，或撤销某条授权。 |
| `/history 5` | 查看最近 5 条对话预览。省略数量时显示 10 条，可选 1 到 100 条。 |
| `/sessions` | 列出最近的会话，点击一行打开。`/threads` 是同一命令的别名。 |
| `/skill` | 列出各层技能、用途和生效状态。点击条目可进入设置，重新查看列表可获取最新状态。 |
| `/new [会话 ID]` | 创建会话，省略 ID 时自动生成。 |
| `/use 会话ID`、`/resume 会话ID` | 打开已有会话。可从会话详情或会话列表复制 ID。 |
| `/graph` | 查看主 Agent 的 Mermaid 运行图。可放大查看、切换到源码或直接复制代码。实线表示固定连接，虚线表示条件分支。 |
| `/trace on`、`/trace off` | 在当前浏览器显示或隐藏对话中的调用过程。 |
| `/stream on`、`/stream off` | 在当前浏览器切换逐段显示和完成后显示，后台仍会执行完整请求。 |

每个会话保留最近 30 条命令卡片，刷新后可查看。查询、切换会话和调整显示不会调用模型。等待审批时仍可查询状态。

### 主代理和队友如何申请权限

主代理或队友准备执行受限操作时，先由宿主检查策略。需要你决定的请求会出现在输入框上方。卡片会列出申请者、工具、任务、工作目录和操作意图。写文件时可以查看差异和参数，执行 Shell 时可以看到命令和前台或后台模式。敏感文件会隐藏正文。

| 操作 | 默认处理 |
|---|---|
| 普通文件读取、列出文件 | 限当前工作区或分配的工作树。单次子代理只提供 `read_file` 和 `glob`，无法写入、执行 Shell 或读取敏感文件。 |
| 写入、编辑普通文件 | 可以拒绝、仅批准一次，或授权当前代理在当前任务内编辑指定文件或目录。目录授权包含子目录。工作目录根部的文件只能按文件授权。 |
| 访问 `.env`、私钥等敏感文件 | 主代理和队友须逐次申请，普通目录授权无效。宿主内部目录、越界路径和硬链接文件会被文件工具拒绝。 |
| 执行前台或后台 Shell | Web 和 CLI 每次都需确认，命中禁止规则的命令直接拒绝。Shell 使用宿主机账户运行，工作目录无法提供系统级隔离。 |
| 启动子代理或队友、连接 MCP、运行工作流、创建或移除工作树 | 每次确认。MCP 工具另按各自的允许、确认或拒绝策略执行。 |

例如，队友 `writer` 申请写入 `docs/guide.md`。选择「授权此目录」后，它在同一任务内可以继续编辑 `docs/` 下的普通文件。另一位队友、其他会话、目录外的文件以及 Shell 命令仍要分别检查。启用 `require_plan` 时，队友须先取得当前任务版本的计划批准，随后才能申请写入、执行 Shell 或完成任务。聊天消息中的“同意”不具备授权效力。

- **并发审批**　主代理通过 LangGraph 检查点暂停。队友只暂停自己的受限调用，其他队友可以继续工作。队友请求等待 10 分钟后自动拒绝。刷新页面能找回仍有效的请求。
- **授权期限**　正式任务按任务 ID、分配版本和代理实例绑定。没有正式任务时仅覆盖本次用户请求，等待后台结果期间保留。请求结束、重新派工、代理退出或服务重启会使对应授权失效。新请求和 `/continue` 不继承上一次请求的临时授权。
- **撤销与审计**　点击「会话详情 → 权限管理」或卡片上的「查看记录」，可撤销授权并查看最近的操作。撤销会拦截后续调用，已经开始的操作不会回滚。CLI 输入 `y` 仅批准一次、`f` 授权该文件、`t` 授权该目录，未列出的选项、回车或输入结束均拒绝。
- **异常恢复**　重启后可继续处理主代理的检查点审批。旧队友请求会失效。若服务在工具执行过程中退出，系统将该次结果标记为未知，避免重复执行。请核对文件或外部系统的实际状态后再发起新请求。

### 启动 CLI

在仓库根目录启动交互模式或执行一个明确目标。

```powershell
python main.py --workspace ./workspace
python main.py --workspace ./workspace "/goal 找出项目的测试入口并给出验证步骤"
```

可编辑安装后也可以使用 `astraops` 命令。CLI 支持 `/goal`、`/status`、`/continue`、`/trace` 和恢复历史会话。 [CLI 使用手册](workspace/MANUAL.md)

## 系统架构

![AstraOps 分层架构，包含 Web 与 CLI 接口、AstraRuntime 和 LangGraph 主图、AstraBus 三条通道及工作区存储](docs/images/astraops-architecture.png)

### 接入层与 API

Web 前端负责会话列表、输入、Markdown 回复、计划进度和审批界面。开发时 Vite 将 API 请求代理给本地 FastAPI。FastAPI 负责校验请求、读取会话并驱动 Agent，普通接口返回 JSON，流式接口用 NDJSON 分别传输回复增量、调用事件、目标核验、计划更新和最终会话快照。CLI 直接调用同一个运行时。 [前端源码](frontend/src/) · [API 契约](backend/API-v0.1.md)

### 运行时与会话

**`AstraRuntime`** 在一个工作区内组装模型适配器、工具、事件总线、检查点和各个能力模块。**LangGraph 主图**负责上下文准备、模型调用、工具审批与执行以及目标核验。需要人工确认时，主图暂停并保存检查点。批准或拒绝后，运行时根据原会话继续执行。 [运行时入口](backend/app/agent/host/runtime.py) · [主图](backend/app/agent/graphs/main_graph.py)

模型配置由后端读取。主模型负责处理请求和调用工具，`/goal` 模式可以配置独立的评估模型检查完成条件。长会话由压缩模块整理上下文，必要时将完整记录归档到工作区。 [模型配置](backend/app/agent/config.py) · [目标核验](backend/app/agent/graphs/goal_node.py)

### 计划、协作与任务

| 能力 | 适用场景 | 系统如何管理 |
|---|---|---|
| `todo_write` 执行计划 | 跟踪当前请求里的几个步骤 | 每次更新替换清单并推送到聊天页。计划按所属请求写入会话检查点。 |
| `subagent` 单次子代理 | 委派一次独立检查、分析或观点审阅 | 每次调用使用独立的 Agent 上下文，把本次结果作为工具消息返回给主 Agent。 |
| Teammate 队友 | 对同一成员多次追问，或先审批计划再继续 | 队友保留自身上下文，经会话邮箱收发消息，空闲后仍可接收后续任务。 |
| Task DAG 与 Git Worktree | 管理跨轮次、可分配且有依赖的开发任务 | 持久化任务 ID、状态、负责人和依赖。任务可绑定独立的 Git worktree。 |
| Workflow 工作流 | 重复运行预先注册的多步任务 | 通过 LangGraph `Send` 并发执行子步骤，用执行日志支持恢复，并限制并发和 Token 预算。 |
| Cron 与后台命令 | 延后处理、周期执行或等待耗时命令 | 定时触发和后台完成事件会进入入站队列，供对应会话在可继续时处理。 |

Skills 按需提供任务指引。点击左下角「设置 · 技能与模型 → Skills 技能库」可以查看内置技能、新建和编辑自定义技能、复制层级或二次确认删除。技能保存后下一轮对话立即生效，无需重启。

| 层级 | 目录 | 同名优先级与权限 |
|---|---|---|
| 内置 builtin | `backend/app/agent/skills/` | 默认启用，按工作区启停。内置文件只读，停用后仍保留名称 |
| 工作区 workspace | `<workspace>/skills/` | 当前工作区所有会话共享，优先于同名全局技能 |
| 全局 global | `~/.astraops/skills/` | 同一配置下各工作区共享，可用 `ASTRAOPS_GLOBAL_SKILLS_DIR` 指定其他目录 |

内置 [skill-creator](backend/app/agent/skills/skill-creator/SKILL.md) 帮助主代理把已验证的操作保存为技能。[skill-loader](backend/app/agent/skills/skill-loader/SKILL.md) 帮助代理按名称和来源加载技能。例如，先说“把刚才的排查步骤创建为工作区技能 api-check”，再说“加载 api-check，列出需要准备的参数”。

主代理通过 `save_skill` 保存技能。工作区技能在 `auto` 模式下直接保存，`read_only` 模式需人工确认，`auto_review` 模式交由独立审查模型判断。全局技能在所有模式下均需人工确认。

在「设置 → Skills」选择条目可切换启用状态。停用后，主代理和队友的可用目录会更新，`load_skill` 只读取当前生效的版本。停用工作区版本后，同名且已启用的全局版本接替。全局开关影响共享该目录的所有工作区。命令结果保留查询时的快照。

也可以直接说“停用工作区的 api-check”或“删除全局的 api-check”。主代理通过 `list_skills` 查看状态，执行 `set_skill_enabled` 或 `delete_skill` 前需人工单次确认。删除仅适用于工作区和全局技能，会移除该技能目录及其中的脚本和附件。

设置界面展示每层条目及其生效或被覆盖状态。复制操作复制技能的名称、描述和指令正文，脚本与附件需要另行管理。技能正文上限为 64,000 个 UTF-8 字节。被覆盖的自定义文件仍可查看与删除。

MCP 可连接宿主配置的 Stdio 服务，将可用工具接入运行时。Web 端按策略弹出工具审批，文件工具也会校验目标路径是否在当前工作区内。 [工具封装](backend/app/agent/tools/) · [协作引擎](backend/app/agent/graphs/team_graph.py) · [权限策略](backend/app/agent/engines/hooks_policy/)

### 用对话查数据库、看日志和发告警

在项目环境运行 `python -m pip install -e ".[database]"`，参照 [.env.example](.env.example) 在本机配置只读数据库账号、Docker 映射端口和需要的群机器人 Webhook。更新环境变量后重启后端。

| 内置 Skill | 可以直接在聊天框输入 |
|---|---|
| [relational-db](backend/app/agent/skills/relational-db/SKILL.md) | “看看默认数据库有哪些表。” 接着问 “按刚才那张表的状态分组统计，附上实际执行的 SQL。” 支持 MySQL、PostgreSQL 和 SQLite。 |
| [service-log-monitor](backend/app/agent/skills/service-log-monitor/SKILL.md) | “监听工作区的 api.log 一分钟，分析出现的错误，把异常摘要发到我的微信。” 可以随时追问最近的异常与投递回执。 |
| [group-bot](backend/app/agent/skills/group-bot/SKILL.md) | “把这次故障的影响和下一步排查建议整理成微信消息，先给我预览。” |

#### 在聊天框绑定个人微信

1. 发送 `/weixin` 或「绑定微信机器人」。在对话卡片里用手机微信扫码，按手机提示确认。需要验证码时，仅在卡片内填写。
2. 用扫码的微信向 ClawBot 单聊发送「你好」。卡片显示「微信桥接已就绪」后，日志监听可用 `--notify weixin` 将告警发到该单聊。
3. 二维码失效时点「刷新二维码」。再次发送 `/weixin` 可查看本地绑定状态，或继续等待单聊消息。

**要和 Agent 聊天**，在 `/weixin` 卡片点「开启微信对话」，再给 ClawBot 发一条新文字。首次发送的「你好」只用于确认收件人。点击「打开微信会话」可查看多轮记录、工具调用和待审批操作。开启后可关闭网页，FastAPI 需保持运行，重启后自动恢复监听。关闭微信对话不影响告警发送。

系统只处理绑定账号的单聊文字，忽略群聊、媒体和机器人自己的回复。微信消息会进入工作区中的独立会话「微信 · ClawBot」，由工作区配置的模型处理。初始权限为只读。主 Agent 和队友申请权限时，微信会显示执行者、工具及参数。核对后回复「同意 编号」或「拒绝 编号」，每次只处理对应的一次操作。编号有效期为 10 分钟，重启后失效。发送「待审批」可重新查看未处理请求。涉及敏感信息或过长的请求请在工作台处理。微信端无法授予长期权限或切换权限模式。普通网页消息不会自动转发到手机。

绑定对当前工作区的所有会话生效。请勿分享二维码。历史卡片仅保留绑定入口，验证码和二维码不会写入聊天记录。

也可以从仓库根目录执行以下命令，在终端绑定默认 Web 工作区。自定义工作区应在实际工作区内执行绑定脚本。

```powershell
python -m pip install -e ".[weixin]"
Set-Location workspace
python ../backend/app/agent/skills/group-bot/scripts/weixin_bridge.py bind
```

### AstraBus 的三条通道

| 通道 | 职责 | 典型事件 |
|---|---|---|
| `EventBus` | 发布运行事件，提供工具执行前的拦截机制 | 模型调用、工具执行、审批、目标状态 |
| `IngressBus` | 按 `thread_id` 保存待处理事件，支持领取和确认 | 定时任务触发、后台命令完成、队友回信 |
| `MailboxBus` | 队友之间点对点收发，关联计划审批和关闭请求 | 主 Agent 派工、队友回信、计划审批 |

例如定时任务引擎会把到期事件投递给原会话。后端在该会话满足继续执行条件时消费队列，并将新结果保存到会话。工作台同步会话状态后显示触发记录和回复。 [总线实现](backend/app/agent/engines/bus/) · [Web 会话服务](backend/app/modules/chat/service.py)

### 工作区存储与恢复

以下路径均相对于 Agent 使用的工作区。

| 路径 | 保存内容 |
|---|---|
| `.agent/permissions.sqlite` | 工具调用指纹、执行状态、授权生命周期和审计元数据。不会将工具参数、文件正文或执行输出写入权限库。 |
| `.agent/checkpoints.sqlite` | LangGraph 检查点，包括会话状态、执行计划和待审批中断 |
| `.agent/ingress_queue.json` | 已入队的异步事件 |
| `.agent/traces/` | 按会话记录的 JSONL 调用事件，用于回看模型和工具活动 |
| `.transcripts/` | 上下文压缩时归档的完整消息记录 |
| `.memory/` | 长期记忆文档及其索引 |
| `.tasks/`、`.worktrees/` | 任务记录和任务绑定的 Git worktree |
| `.mailboxes/` | Agent 邮箱文件 |
| `.scheduled_tasks.json` | 定时任务及其调度状态 |

重启后可以用原会话 ID 读取已保存的状态和待审批记录。队友在线状态属于当前运行进程，需要在服务启动后重新派工。CLI 和 Web 通过工作区锁协调访问。 [检查点实现](backend/app/infra/checkpointer.py) · [工作区数据说明](workspace/MANUAL.md)

## 代码目录

| 路径 | 职责 |
|---|---|
| [frontend/src/](frontend/src/) | Vue 工作台、流式 API 客户端、执行计划与调用过程组件 |
| [backend/app/modules/chat/](backend/app/modules/chat/) | 会话、聊天、审批接口及流式事件投影 |
| [backend/app/core/](backend/app/core/) | 配置、路径与 Web 运行时生命周期 |
| [backend/app/agent/host/](backend/app/agent/host/) | 运行时组装、CLI 入口及会话管理 |
| [backend/app/agent/graphs/](backend/app/agent/graphs/) | 主图、目标核验、子代理、队友和工作流 |
| [backend/app/agent/engines/](backend/app/agent/engines/) | 总线、工具权限、记忆、调度和任务等能力模块 |
| [backend/app/infra/](backend/app/infra/) | 模型适配、SQLite 检查点、锁、存储及调用记录 |
| [backend/tests/](backend/tests/) | 运行时、Web API 和持久化回归测试 |

## 引擎索引

AstraOps 源自 `aitrace` 的四引擎方案，当前由一个基础设施层和 13 个子引擎组成。

| 编号 | 模块路径 | 职责与特性 |
|---:|---|---|
| 0 | `backend.app.infra` | 跨平台锁（Windows `msvcrt` + POSIX `fcntl`）、原子 JSON、WAL 模式持久化 `DurableSqliteSaver`、多模型工厂与离线测试替身 `ScriptedChatModel` |
| 1 | `backend.app.agent.engines.bus` | **独立总线引擎 (`AstraBus`)**：`EventBus`（Pub/Sub + 有序拦截链）、`IngressBus`（持久化 `ack/nack` 统一唤醒队列）、`MailboxBus`（点对点持久化信箱与协议关联） |
| 2 | `backend.app.agent.engines.memory` | Markdown + YAML Frontmatter 长期记忆、持久/临时作用域过滤、LLM+关键词降级检索、超阈值合并与回滚，同步桥接 LangGraph `BaseStore` |
| 3 | `backend.app.agent.graphs.workflow_graph` | 受信任工作流注册表 + **LangGraph `Send` 动态扇出子图** + 语义键 JSONL Journal 断点续跑 + Token 预算与并发守卫 |
| 4 | `backend.app.agent.graphs.goal_node` | 独立无工具裁判 (`PromptGoalEvaluator`) + 事件溯源目标状态机 (`GoalEngine`) + `allow / block / defer / achieved / failed / limit` 决策 |
| 5 | `backend.app.agent.engines.skills` | 内置、工作区和全局三层技能注册表，支持热更新、管理与按需注入 |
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
