export interface Health {
  status: 'ok' | 'setup_required'
  version: string
  workspace: string
  model_id: string
}

export type ModelProvider = 'openai' | 'anthropic' | 'deepseek'
export type ModelProfile = {
  provider: ModelProvider
  model_id: string
  base_url: string
  auth_mode: 'api_key' | 'bearer'
}
export type ModelInput = ModelProfile & { api_key: string }
export type ModelSettings = {
  active: ModelProvider
  profiles: (ModelProfile & { has_api_key: boolean })[]
}

export interface SessionSummary {
  thread_id: string
  title: string
  status: string
  tokens: number
  message_count: number
}

export interface Message {
  role: 'user' | 'assistant'
  content: string
}

export type ApprovalScope = 'once' | 'file' | 'task'
export type PermissionMode = 'read_only' | 'auto' | 'auto_review' | 'ai_full'
export type SkillSource = 'builtin' | 'workspace' | 'global'

export interface SkillSummary {
  name: string
  description: string
  source: SkillSource
  enabled: boolean
  effective: boolean
  shadowed_by: SkillSource | null
}

export interface SkillListing extends SkillSummary {
  path: string
  editable: boolean
}

export interface SkillDetail extends SkillListing {
  body: string
}

export interface SkillsCatalog {
  roots: Record<SkillSource, string | null>
  skills: SkillListing[]
}
export interface PermissionGrant {
  id: string
  actor: string
  path: string
  directory: boolean
  task_id: string | null
  version: number
}
export interface PermissionEvent {
  seq: number
  at: number
  actor: string
  tool: string
  event: string
}

export interface Approval {
  request_id: string
  role: 'lead' | 'teammate'
  actor: string
  task_id: string | null
  version: number
  cwd: string
  target: string | null
  grantable: boolean
  directory: string | null
  sensitive: boolean
  diff: string
  expires_at?: number
  created: number
  id: string
  tool: string
  intent?: string | null
  review_note?: string | null
  reason: string
  args: Record<string, unknown>
}

export type ActivityKind =
  'context' | 'model_start' | 'model_result' | 'model_error' | 'approval_wait' |
  'approval_allow' | 'approval_reject' | 'review_allow' | 'review_reject' | 'review_escalate' |
  'tool_blocked' | 'tool_start' | 'tool_result' |
  'tool_error' | 'goal_check' | 'turn_end' | 'turn_limit'

export interface ActivityEvent {
  actor?: string | null
  kind: ActivityKind
  tool?: string | null
  duration_ms?: number | null
  tokens?: number | null
}

interface TurnActivity {
  message_index: number | null
  events: ActivityEvent[]
}

export interface TodoItem {
  content: string
  status: 'pending' | 'in_progress' | 'completed'
}

interface TurnPlan {
  message_index: number
  items: TodoItem[]
}

export interface WeixinChatStatus {
  enabled: boolean
  thread_id: string
  error: string
}

export interface WeixinPairResult {
  status: 'waiting' | 'scanned' | 'verify' | 'message' | 'ready' | 'expired'
  attempt?: string
  image?: string | null
}

export interface CommandSpec {
  name: string
  aliases: string[]
  description: string
  usage: string
}

export interface GoalEvent {
  condition: string
  state: 'active' | 'achieved' | 'failed' | 'cleared' | 'replaced' | 'error'
  iterations: number
  duration: number
  tokens: number
  reason: string
}

export interface GoalPanel {
  message_index: number | null
  events: GoalEvent[]
}

export interface CommandCard {
  name: string
  prompt: string
  summary: string
  model_id: string
  message_count: number
  status: string | null
  turns: number
  tokens: number
  scheduled_jobs: number
  goal: GoalPanel | null
  history: Message[]
  sessions: SessionSummary[]
  skills: SkillSummary[]
  events: ActivityEvent[]
  graph: Record<string, string[]>
  mermaid?: string
  enabled: boolean | null
}

export interface CommandRecord {
  id: number
  position: number
  card: CommandCard
}

export interface Session extends SessionSummary {
  commands: CommandRecord[]
  goals: GoalPanel[]
  messages: Message[]
  goal: string | null
  permission_mode?: PermissionMode
  pending_approval: Approval | null
  scheduled_jobs?: number
  team_sync?: boolean
  activity?: TurnActivity[]
  plans?: TurnPlan[]
}

interface TurnOutcome {
  status: string
  reply_text: string
  tokens: number
  turns: number
}

export interface TurnResult {
  session: Session
  outcome: TurnOutcome | null
}

type StreamUpdate = { type: `permission.${string}`; event: Record<string, unknown> } | { type: 'goal'; event: GoalEvent } | { type: 'start'; turn: number } | { type: 'delta'; text: string } |
  { type: 'activity'; event: ActivityEvent } | { type: 'plan'; items: TodoItem[] }
type StreamFrame = StreamUpdate | { type: 'result'; data: TurnResult } |
  { type: 'error'; status: number; code: string; message: string }
type OnStreamUpdate = (event: StreamUpdate) => void
export type StreamRequest = (onUpdate: OnStreamUpdate, signal: AbortSignal) => Promise<TurnResult>

export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly code?: string) {
    super(message)
    this.name = 'ApiError'
  }
}

type RequestBody = Record<string, string | boolean>
type ErrorPayload = { code?: string; message?: string }

async function fetchApi(path: string, body?: RequestBody, signal?: AbortSignal): Promise<Response> {
  let response: Response
  try {
    response = await fetch('/api/v1' + path, body === undefined ? { signal } : {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    })
  } catch {
    throw new ApiError('无法连接 FastAPI，请检查后端是否已启动。', 0)
  }
  if (!response.ok) {
    const error = await response.json().catch(() => null) as ErrorPayload | null
    const fallback = response.status >= 500 ? 'FastAPI 暂不可用，请检查后端。' : '请求失败，请刷新后重试。'
    throw new ApiError(error?.message || fallback, response.status, error?.code)
  }
  return response
}

async function request<T>(path: string, body?: RequestBody, signal?: AbortSignal): Promise<T> {
  const response = await fetchApi(path, body, signal)
  const contentType = response.headers.get('Content-Type')?.toLowerCase()
  if (!contentType?.includes('application/json')) {
    throw new ApiError('API 返回了非 JSON 内容，请检查前端代理配置。', response.status)
  }
  return await response.json() as T
}

function streamRequest(path: string, body: RequestBody): StreamRequest {
  return async (onUpdate, signal) => {
    const response = await fetchApi(path, body, signal)
    if (!response.body || !response.headers.get('Content-Type')?.startsWith('application/x-ndjson')) {
      throw new ApiError('API 未返回消息流，请检查后端版本和代理。', response.status)
    }

    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
    let buffer = ''
    try {
      for (;;) {
        const { value, done } = await reader.read()
        if (done) break
        buffer += value
        const lines = buffer.split('\n')
        buffer = lines.pop() ?? ''
        for (const line of lines) {
          if (!line.trim()) continue
          const frame = JSON.parse(line) as StreamFrame
          if (frame.type === 'result') return frame.data
          if (frame.type === 'error') throw new ApiError(frame.message, frame.status, frame.code)
          onUpdate(frame)
        }
      }
    } catch (error) {
      if (error instanceof ApiError) throw error
    } finally {
      await reader.cancel().catch(() => {})
      reader.releaseLock()
    }
    throw new ApiError('回复连接中断。请刷新会话查看已保存的内容。', 0, 'STREAM_INTERRUPTED')
  }
}

export const api = {
  weixinChat: (enabled?: boolean) => request<WeixinChatStatus>('/weixin/chat',
    enabled === undefined ? undefined : { enabled }),
  weixinPair: (action: 'open' | 'rebind' | 'poll' | 'cancel', attempt = '', code = '', signal?: AbortSignal) =>
    request<WeixinPairResult>('/weixin/pair', { action, attempt, code }, signal),
  commands: () => request<CommandSpec[]>('/commands'),
  health: () => request<Health>('/health'),
  modelSettings: () => request<ModelSettings>('/model-connection'),
  saveModel: (body: ModelInput) => request<ModelSettings>('/model-connection', body),
  testModel: (body: ModelInput) => request<{ ok: boolean }>('/model-connection/test', body),
  sessions: () => request<{ sessions: SessionSummary[] }>('/sessions'),
  create: () => request<Session>('/sessions', {}),
  detail: (threadId: string) => request<Session>('/sessions/detail?' + new URLSearchParams({ thread_id: threadId })),
  renameSession: (thread_id: string, title: string) =>
    request<{ thread_id: string; title: string }>('/sessions/rename', { thread_id, title }),
  chat: (threadId: string | undefined, prompt: string) =>
    streamRequest('/chat/stream', threadId ? { thread_id: threadId, prompt } : { prompt }),
  permissions: (thread_id: string) => request<{ mode?: PermissionMode; pending: Approval[]; grants: PermissionGrant[] }>(
    '/permissions/pending?' + new URLSearchParams({ thread_id })),
  setPermissionMode: (thread_id: string, mode: PermissionMode) =>
    request<{ thread_id: string; mode: PermissionMode }>('/permissions/mode', { thread_id, mode }),
  audit: (thread_id: string) => request<{ events: PermissionEvent[] }>(
    '/permissions/audit?' + new URLSearchParams({ thread_id, limit: '25' })),
  revoke: (thread_id: string, grant_id: string) => request('/permissions/revoke', { thread_id, grant_id }),
  decideWorker: (thread_id: string, request_id: string, approved: boolean, scope: ApprovalScope) =>
    request('/permissions/decision', { thread_id, request_id, approved, scope }),
  approve: (threadId: string, interruptId: string, approved: boolean, scope: ApprovalScope) =>
    streamRequest('/chat/approval/stream', { thread_id: threadId, interrupt_id: interruptId, approved, scope }),
  poll: (threadId: string) => streamRequest('/chat/poll/stream', { thread_id: threadId }),
  skills: () => request<SkillsCatalog>('/skills'),
  setSkillEnabled: (source: SkillSource, name: string, enabled: boolean) =>
    request<SkillListing>('/skills/enabled', { source, name, enabled }),
  skillDetail: (source: SkillSource, name: string) =>
    request<SkillDetail>('/skills/detail?' + new URLSearchParams({ source, name })),
  saveSkill: (source: 'workspace' | 'global', name: string, description: string, body: string, overwrite = true) =>
    request<SkillListing>('/skills', { source, name, description, body, overwrite }),
  deleteSkill: (source: 'workspace' | 'global', name: string) =>
    request<{ deleted: boolean }>('/skills/delete', { source, name }),
  copySkill: (name: string, from_source: SkillSource, to_source: 'workspace' | 'global', overwrite = false) =>
    request<SkillListing>('/skills/copy', { name, from_source, to_source, overwrite }),
}
