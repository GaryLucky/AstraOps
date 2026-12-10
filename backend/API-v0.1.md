# AstraOps Web v0.1 接口契约

## 服务与布局

FastAPI 和 Vue 工作台分别启动。本机启动示例使用 FastAPI 的 `127.0.0.1:8000` 和 Vue 开发服务的 `127.0.0.1:5173`。[前端启动说明](../frontend/README.md#本地开发)

工作区由服务端环境变量 `ASTRAOPS_WEB_WORKSPACE` 指定，从源码运行时默认使用仓库的 `workspace/`。模型沿用 AstraOps 的 `.env` 配置。运行时持有工作区现有的排他锁，Web 服务与 CLI 分别使用独立工作区，或轮流打开同一工作区。

布局参考 hm-insurance 的 FastAPI 服务。Web 入口为 `backend.app.main:app`，共享配置和启动接线位于 `backend/app/core/`，聊天模块采用 router、service、schemas 三层。Agent 位于 `backend/app/agent/`，会话和审批继续存入现有的 LangGraph/SQLite 检查点。OpenAPI 位于 `/openapi.json`，交互文档位于 `/docs`。

## 路由

以下路径均以 `/api/v1` 开头。请求和响应使用 JSON。POST 请求使用 `Content-Type: application/json`，浏览器通过前端的同源代理访问。会话 ID 在 JSON 字段或查询参数中原样传递，兼容以前从 CLI 保存的 ID。

| 方法 | 路径 | 输入 | 成功响应 |
|---|---|---|---|
| GET | `/health` | 无 | 200 · `Health` |
| GET | `/sessions` | `limit` 整数，默认 30，范围 1–100 | 200 · `{"sessions":[SessionSummary]}`，最新会话优先 |
| POST | `/sessions` | `{}` | 201 · `Session`，服务生成 ID 并保存空会话 |
| GET | `/sessions/detail` | `thread_id` 查询参数 | 200 · `Session` |
| POST | `/chat` | `{"thread_id":"…","prompt":"…"}` | 200 · `TurnResult` |
| POST | `/chat/approval` | `{"thread_id":"…","interrupt_id":"…","approved":true}` | 200 · `TurnResult` |
| POST | `/chat/poll` | `{"thread_id":"…"}` | 200 · `TurnResult`。恢复处于 `defer` 或有待消费入站事件的会话。服务端后台也会处理到期定时任务和队友回信。无可处理事件时 `outcome` 为 `null` |

## 流式回复

工作台调用 `POST /chat/stream`、`POST /chat/approval/stream` 和 `POST /chat/poll/stream`。各接口接收与对应 JSON 接口相同的请求体，响应格式为 `application/x-ndjson`，每行一个 JSON 事件。

- `start` 携带 `turn`，标记一段模型输出的开始。
- `delta` 携带 `text`，追加到当前模型输出。
- `activity` 携带 `event`，包含 `kind` 和可用的工具名、耗时、Token 数，用于实时展示调用过程。
- `plan` 携带 `items`，替换当前请求的完整执行计划。每项含 `content` 和 `status`（`pending`、`in_progress` 或 `completed`）。
- `result` 的 `data` 是完整 `TurnResult`，客户端用其中的会话快照更新页面。
- `error` 携带 `status`、`code` 和 `message`，用于流建立后发生的错误。

客户端忽略保活空行。浏览器断开连接后，已开始的回合继续执行到检查点，重新打开会话可以查看已保存的结果。

## 数据

- `Health` 字段为 `status`（`ok` 或 `setup_required`）、`version`、`workspace`（目录名）、`model_id`。模型配置缺失时保留页面和健康检查，依赖运行时的接口返回 503。
- `SessionSummary` 字段为 `thread_id`、`title`、`status`、`tokens`、`message_count`。标题来自首条用户消息，空会话显示“新会话”。
- `Session` 包含摘要字段，并返回最近 100 条用户与助手消息 `messages: [{role, content}]`、活动目标 `goal`（字符串或 `null`）、当前 `pending_approval`（对象或 `null`）及关联的活动定时任务数 `scheduled_jobs`（整数）。审批对象包含 `id`、`tool`、`intent`（模型意图说明或 `null`）、`reason`、`args`。
- `Session.activity` 提供最近的调用事件，分组字段为 `message_index`（对应 `messages` 的从零开始的索引）与 `events`。历史日志缺少消息关联或对应消息已不在返回范围时，`message_index` 为 `null`。
- `Session.team_sync` 为布尔值。当前会话有在线队友或仍可处理的队友回信时为 `true`，工作台会定期刷新会话详情。
- `Session.plans` 提供与当前消息列表关联的已保存执行计划，每组有 `message_index` 与 `items`。每个请求保留最近一次 `todo_write` 的清单。
- `TurnResult` 字段为 `session` 和 `outcome`。后者包含 `status`、`reply_text`、`tokens`、`turns`。审批信息以返回的会话快照为准。处于 `defer` 时可限速轮询。
- `prompt` 去除首尾空白后必须非空，最大 16,000 字符。网页支持普通消息及 `/goal`、`/status`、`/continue`。会话切换通过页面会话列表完成。Shell、启动子代理、连接 MCP 及运行工作流要求显式批准。

## 错误与并发

错误响应为 `{"code":"…","message":"…"}`。403 `LOCAL_ONLY` 或 `CROSS_ORIGIN` 表示请求未通过本机或同源检查。404 `SESSION_NOT_FOUND` 表示会话不存在。409 `WORKSPACE_BUSY` 表示另一请求正在使用运行时，`APPROVAL_REQUIRED` 表示应先处理当前审批，`STALE_APPROVAL` 表示审批已变化。客户端收到 409 后可刷新会话状态。415 `JSON_REQUIRED` 表示写请求格式有误，422 `INVALID_REQUEST` 表示输入不符合契约。503 `SETUP_REQUIRED` 表示服务尚未配置。运行时失败通过 500 `INTERNAL_ERROR` 或回合的 `error` 状态反馈。

v0.1 面向信任同一工作区的本机操作者。服务限制本机连接与 Host，浏览器写请求校验同源。工作区、模型及宿主授权由启动配置决定。多用户、远程访问和多工作进程部署需要单独的授权与隔离设计。
