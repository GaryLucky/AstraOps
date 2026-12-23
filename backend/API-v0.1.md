# AstraOps Web v0.1 接口契约

## 服务与布局

FastAPI 和 Vue 工作台分别启动。本机启动示例使用 FastAPI 的 `127.0.0.1:8000` 和 Vue 开发服务的 `127.0.0.1:5173`。[前端启动说明](../frontend/README.md#本地开发)

工作区由服务端环境变量 `ASTRAOPS_WEB_WORKSPACE` 指定，从源码运行时默认使用仓库的 `workspace/`。Web 首次启动默认读取 `.env`，之后优先使用当前工作区保存的模型连接。运行时持有工作区现有的排他锁，Web 服务与 CLI 分别使用独立工作区，或轮流打开同一工作区。

布局参考 hm-insurance 的 FastAPI 服务。Web 入口为 `backend.app.main:app`，共享配置和启动接线位于 `backend/app/core/`，聊天模块采用 router、service、schemas 三层。Agent 位于 `backend/app/agent/`，会话和审批继续存入现有的 LangGraph/SQLite 检查点。OpenAPI 位于 `/openapi.json`，交互文档位于 `/docs`。

## 路由

以下路径均以 `/api/v1` 开头。请求和响应使用 JSON。POST 请求使用 `Content-Type: application/json`，浏览器通过前端的同源代理访问。会话 ID 在 JSON 字段或查询参数中原样传递，兼容以前从 CLI 保存的 ID。

| 方法 | 路径 | 输入 | 成功响应 |
|---|---|---|---|
| GET | `/health` | 无 | 200 · `Health` |
| GET | `/model-connection` | 无 | 200 · 当前协议 `active` 和各协议配置 `profiles`，密钥仅以 `has_api_key` 表示 |
| POST | `/model-connection/test` | `ModelConnection` | 200 · `{"ok":true}`，发送一次简短模型请求，失败返回 502 |
| POST | `/model-connection` | `ModelConnection` | 200 · 保存并使用该连接，返回最新配置。工作区忙时返回 409 |
| GET | `/weixin/chat` | 无 | 200 · `enabled` 表示对话监听开关，`thread_id` 为独立微信会话，`error` 为最近一次异常提示 |
| POST | `/weixin/chat` | `{"enabled":true}` 或 `{"enabled":false}` | 200 · 开启或关闭绑定账号单聊文字接入，返回相同的状态结构。重新扫码前需关闭对话 |
| POST | `/weixin/pair` | `{"action":"open"}` 或 `{"action":"poll","attempt":"…","code":"…"}` | 200 · 微信绑定状态。`code` 仅在 `verify` 时填写。支持 `rebind` 重新扫码及 `cancel` 携带 `attempt` 停止等待 |
| GET | `/commands` | 无 | 200 · Web 命令数组，含 `name`、`aliases`、`usage` 和 `description` |
| GET | `/sessions` | `limit` 整数，默认 30，范围 1–100 | 200 · `{"sessions":[SessionSummary]}`，最新会话优先 |
| POST | `/sessions` | `{}` | 201 · `Session`，服务生成 ID 并保存空会话 |
| GET | `/sessions/detail` | `thread_id` 查询参数 | 200 · `Session` |
| POST | `/sessions/rename` | `{"thread_id":"…","title":"…"}` | 200 · `{"thread_id":"…","title":"…"}`，重命名会话并持久化 |
| GET | `/skills` | 无 | 200 · 返回三层目录路径 `roots`（`builtin`、`workspace`、`global`）与全部条目 `skills` |
| GET | `/skills/detail` | `source`、`name` 查询参数 | 200 · `SkillDetailResponse`（含完整 `body` 与覆盖状态） |
| POST | `/skills` | `{"source":"workspace" \| "global","name":"…","description":"…","body":"…","overwrite":true}` | 200 · `SkillListingItem`，创建或更新工作区/全局 skill |
| POST | `/skills/delete` | `{"source":"workspace" \| "global","name":"…"}` | 200 · `{"deleted":true}`，删除工作区/全局 skill |
| POST | `/skills/enabled` | `{"source":"builtin" \| "workspace" \| "global","name":"…","enabled":false}` | 200 · 返回更新后的 `SkillListingItem`，重复设置相同状态时保持幂等 |
| POST | `/skills/copy` | `{"name":"…","from_source":"…","to_source":"workspace" \| "global","overwrite":false}` | 200 · `SkillListingItem`，跨层复制/提升 skill |
| GET | `/context-settings` | 无 | 200 · 返回上下文工程动态组件目录 `catalog`、当前配置 `settings` 与实时运行指标 `stats` |
| POST | `/context-settings` | `ContextSettings` | 200 · 保存至 `.agent/context-settings.json` 并热生效压缩与记忆组件 |
| POST | `/context-settings/reset` | `{}` | 200 · 恢复默认上下文工程配置并热生效 |
| POST | `/memory/cache/clear` | `{}` | 200 · 清空回合级记忆召回缓存并返回最新 `stats` |
| GET | `/memory/records` | 无 | 200 · 返回当前记忆仓库中的全部记忆条目 `records` 与 `stats` |
| POST | `/memory/delete` | `{"filename":"…"}` | 200 · 删除指定记忆条目并同步索引与 `BaseStore` |
| POST | `/memory/consolidate` | `{}` | 200 · 手动触发一次记忆合并整理 |
| GET | `/crons` | 无 | 200 · 返回当前工作区的定时任务列表 `jobs`（含中文语义、上次/下次触发时间、归属会话）、调度器状态与 `.scheduled_tasks.json` 路径 |
| POST | `/crons` | `{"cron":"…","prompt":"…","recurring":true,"thread_id":"…"}` | 200 · 在当前工作区新建定时任务并返回最新快照 |
| POST | `/crons/cancel` | `{"job_id":"…"}` | 200 · 取消当前工作区定时任务并清理入站队列中的待消费事件 |
| GET | `/workspaces` | 无 | 200 · 返回已绑定的全部本机工作区列表 `workspaces` 与当前活动 `active_id` |
| POST | `/workspaces` | `{"path":"…","name":"…","create_if_missing":false,"activate":true}` | 200 · 绑定新的本机工作区目录（每个工作区会话、记忆、压缩配置、Skills 与定时任务物理隔离，模型密钥自动继承） |
| POST | `/workspaces/activate` | `{"workspace_id":"…"}` | 200 · 切换默认活动工作区（客户端也可通过 `X-AstraOps-Workspace` 请求头按请求指定目标工作区） |
| POST | `/workspaces/rename` | `{"workspace_id":"…","name":"…"}` | 200 · 修改工作区显示别名 |
| POST | `/workspaces/unbind` | `{"workspace_id":"…"}` | 200 · 解除外部工作区绑定并释放进程锁（不删除磁盘文件与历史数据） |
| GET | `/workspaces/browse` | `path` 可选查询参数 | 200 · 本机盘符或子目录列表（含 Git 仓库与 AstraOps 初始化标识） |
| POST | `/workspaces/mkdir` | `{"parent_path":"…","folder_name":"…"}` | 200 · 在本机父目录下创建新文件夹并返回目录视图 |
| GET | `/permissions/pending` | `thread_id` 查询参数 | 200 · 返回当前会话权限模式 `mode`、待审批项 `pending` 与有效授权 `grants` |
| POST | `/permissions/mode` | `{"thread_id":"…","mode":"read_only" \| "auto" \| "auto_review" \| "ai_full"}` | 200 · 切换当前会话权限模式（只读 / 默认 / 自动审批 / 全权 AI 闭环审批） |
| POST | `/chat` | `{"thread_id":"…","prompt":"…"}` | 200 · `TurnResult` |
| POST | `/chat/approval` | `{"thread_id":"…","interrupt_id":"…","approved":true}` | 200 · `TurnResult` |
| POST | `/chat/poll` | `{"thread_id":"…"}` | 200 · `TurnResult`。恢复处于 `defer` 或有待消费入站事件的会话。服务端后台也会处理到期定时任务和队友回信。无可处理事件时 `outcome` 为 `null` |

| 方法 | 权限路径 | 输入 | 成功响应 |
|---|---|---|---|
| GET | `/permissions/pending` | `thread_id` | `{"pending":[...],"grants":[...]}`，按创建时间列出主代理和队友的审批 |
| POST | `/permissions/decision` | `{"thread_id":"…","request_id":"…","approved":true,"scope":"once"}` | 队友返回 `{"resolved":true}`，主代理另含 `result: TurnResult` |
| GET | `/permissions/grants` | `thread_id` | `{"grants":[...]}`，含授权 ID、代理、任务版本、路径和是否覆盖子目录 |
| POST | `/permissions/revoke` | `{"thread_id":"…","grant_id":"…"}` | `{"revoked":true}`，只影响后续调用 |
| GET | `/permissions/audit` | `thread_id`、`limit`（默认 50，范围 1–100）、`offset`（默认 0） | `{"events":[...]}`，按 `seq` 倒序返回审计元数据，`at` 为 Unix 秒 |

### 审批契约

审批卡片的 `role` 为 `lead` 或 `teammate`，`actor` 标识申请者。另含 `request_id`、`task_id`、`version`、`cwd`、`target`、`diff`、`sensitive`、`grantable` 和 `directory`。队友卡片的 `expires_at` 为 Unix 秒，默认有效期 600 秒。敏感文件只返回路径，不提供正文与差异。审批数据仅供本地用户查看，避免将完整参数写入应用日志。

主代理继续使用 `Session.pending_approval.id` 作为 `/chat/approval` 或其流式接口的 `interrupt_id`。这些接口和 `/permissions/decision` 均兼容只传 `approved` 的单次决定。可选字段 `scope` 支持以下值。

- `once` 为默认值，只批准当前调用。服务端会重新核对调用标识、参数指纹、角色、工作目录、任务版本和最新策略。
- `file` 在 `grantable=true` 时允许该代理在当前任务内写入及编辑目标普通文件。
- `task` 覆盖服务端给出的 `directory` 及其子目录。工作目录根部的文件自动收窄到该文件。未绑定正式任务时，授权随本次用户请求结束而失效。客户端不能指定任意路径。

队友审批、查询和撤销均独立于聊天操作锁，主代理恢复执行仍需取得该锁。过期、重复或会话不匹配的决定返回 409 `STALE_APPROVAL`，授权已失效返回 409 `STALE_GRANT`，权限范围不适用返回 422 `INVALID_SCOPE`。客户端应重新读取待审批列表。队友决定成功表示已受理，工具的执行结果以调用记录和审计记录为准。

## 流式回复

工作台调用 `POST /chat/stream`、`POST /chat/approval/stream` 和 `POST /chat/poll/stream`。各接口接收与对应 JSON 接口相同的请求体，响应格式为 `application/x-ndjson`，每行一个 JSON 事件。

- `start` 携带 `turn`，标记一段模型输出的开始。
- `delta` 携带 `text`，追加到当前模型输出。
- `activity` 携带 `event`，包含 `kind` 和可用的工具名、耗时、Token 数，用于实时展示调用过程。
- `permission.requested`、`permission.resolved`、`permission.expired` 和 `permission.revoked` 提示权限状态改变。客户端应重新查询 `/permissions/pending`，并在流结束后继续同步在线队友的请求。
- `goal` 携带 `event`，按时间追加目标设置和每次核验的结果。最终以 `session.goals` 为准。
- `plan` 携带 `items`，替换当前请求的完整执行计划。每项含 `content` 和 `status`（`pending`、`in_progress` 或 `completed`）。
- `result` 的 `data` 是完整 `TurnResult`，客户端用其中的会话快照更新页面。
- `error` 携带 `status`、`code` 和 `message`，用于流建立后发生的错误。

客户端忽略保活空行。浏览器断开连接后，已开始的回合继续执行到检查点，重新打开会话可以查看已保存的结果。

## 数据

- `Health` 字段为 `status`（`ok` 或 `setup_required`）、`version`、`workspace`（目录名）、`model_id`。模型配置缺失时保留页面和健康检查，依赖运行时的接口返回 503。
- `ModelConnection` 包含 `provider`（`anthropic`、`openai` 或 `deepseek`）、`model_id`、`base_url`、`api_key` 和 `auth_mode`。地址留空使用协议默认值，认证方式默认 `api_key`，Claude 另支持 `bearer`。密钥留空时仅沿用同协议、地址和认证方式下已有的凭据。首次配置可在 `setup_required` 状态直接保存。
- `SessionSummary` 字段为 `thread_id`、`title`、`status`、`tokens`、`message_count`。标题持久化保存在 `.agent/sessions.sqlite`（默认锁定首条用户消息，不受后续上下文压缩影响，也可随时重命名），空会话显示“新会话”。
- `Session` 包含摘要字段，并返回最近 100 条用户与助手消息 `messages: [{role, content}]`、活动目标 `goal`（字符串或 `null`）、会话权限模式 `permission_mode`（`read_only` / `auto` / `auto_review`）、当前 `pending_approval`（对象或 `null`）及关联的活动定时任务数 `scheduled_jobs`（整数）。审批对象包含 `id`、`tool`、`intent`（模型意图说明或 `null`）、`review_note`（独立审查 Agent 提示或 `null`）、`reason`、`args`。
- `Session.activity` 提供最近的调用事件，分组字段为 `message_index`（对应 `messages` 的从零开始的索引）与 `events`。历史日志缺少消息关联或对应消息已不在返回范围时，`message_index` 为 `null`。
- `Session.commands` 包含最近 30 条命令结果，每项含 `id`、`position` 和 `card`。`position` 表示该卡片之前有多少条可见消息。`card.prompt` 是原始命令，`card.name` 是标准命令名，其余字段按命令提供状态、会话列表、历史预览、调用记录等。记录保存在 `.agent/web_commands.sqlite`，不进入模型消息。
- `/weixin`（别名 `/wechat`）只创建命令卡片。前端对新卡片调用 `/weixin/pair` 的 `open` 操作，取得临时 `attempt` 和二维码 `image`（SVG data URL）或本地绑定状态。`poll` 长轮询返回 `waiting`、`scanned`、`verify`、`message`（等待绑定账号单聊）、`ready` 或 `expired`。工作区同时只保留一次绑定尝试，扫码等待 180 秒，单聊等待 90 秒。请勿记录请求体或将二维码存入历史。
- `/graph` 在 `outcome.reply_text` 和 `card.mermaid` 返回 LangGraph 生成的 Mermaid 源码，不含 Markdown 围栏。`card.graph` 兼容原有的节点邻接表。前端在本地按需渲染，旧卡片没有源码时仍显示节点列表。
- `Session.goals` 按目标返回 `message_index` 和核验事件 `events`。事件包括 `condition`、`state`、`iterations`、`duration`（秒）、`tokens` 和 `reason`。
- `Session.team_sync` 为布尔值。当前会话有在线队友或仍可处理的队友回信时为 `true`，工作台会定期刷新会话详情。
- `Session.plans` 提供与当前消息列表关联的已保存执行计划，每组有 `message_index` 与 `items`。每个请求保留最近一次 `todo_write` 的清单。
- `TurnResult` 字段为 `session` 和 `outcome`。后者包含 `status`、`reply_text`、`tokens`、`turns`。审批信息以返回的会话快照为准。处于 `defer` 时可限速轮询。
- `prompt` 去除首尾空白后必须非空，最大 16,000 字符。命令用法见 `GET /commands`。`/goal` 条件最多 4000 个字符。`/new`、`/use` 和 `/resume` 可省略请求体中的 `thread_id`，客户端应使用返回的 `session.thread_id`。等待审批或后台结果时仍可查询状态，执行新任务需先处理等待事项。Shell、启动子代理、连接 MCP 及运行工作流要求显式批准。
- `/skill` 直接返回技能清单，无需模型调用。`card.skills` 保存名称、描述、来源和状态的快照。`enabled` 表示启用开关，`effective` 表示可供模型加载，`shadowed_by` 表示优先级更高的来源。
- 内置 `builtin` 只读，按工作区启停，停用后仍保留名称。工作区 `workspace` 使用 `<workspace>/skills/*/SKILL.md`，启用时优先于同名全局技能。全局 `global` 默认使用 `~/.astraops/skills`，可通过 `ASTRAOPS_GLOBAL_SKILLS_DIR` 指定，启停影响共享该目录的工作区。
- 主代理调用 `save_skill` 写入工作区遵循会话权限模式，写入全局需人工单次确认。`delete_skill` 和 `set_skill_enabled` 均需人工单次确认。

## 错误与并发

错误响应为 `{"code":"…","message":"…"}`。403 `LOCAL_ONLY` 或 `CROSS_ORIGIN` 表示请求未通过本机或同源检查。404 `SESSION_NOT_FOUND` 表示会话不存在。409 `WORKSPACE_BUSY` 表示另一请求正在使用运行时，`APPROVAL_REQUIRED` 表示应先处理当前审批，`STALE_APPROVAL` 表示审批已变化，`SESSION_EXISTS` 表示会话 ID 已被使用，`PENDING_WORK` 表示后台任务尚未完成。客户端收到 409 后可刷新会话状态。415 `JSON_REQUIRED` 表示写请求格式有误，422 `INVALID_REQUEST` 表示输入不符合契约。503 `SETUP_REQUIRED` 表示服务尚未配置。运行时失败通过 500 `INTERNAL_ERROR` 或回合的 `error` 状态反馈。

v0.1 面向信任同一工作区的本机操作者。服务限制本机连接与 Host，浏览器写请求校验同源。工作区及宿主授权由启动配置决定，模型可在设置页切换。多用户、远程访问和多工作进程部署需要单独的授权与隔离设计。
