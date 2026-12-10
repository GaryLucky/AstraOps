export interface Health {
  status: 'ok' | 'setup_required'
  version: string
  workspace: string
  model_id: string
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

export interface Approval {
  id: string
  tool: string
  intent?: string | null
  reason: string
  args: Record<string, unknown>
}

export type ActivityKind =
  'context' | 'model_start' | 'model_result' | 'model_error' | 'approval_wait' |
  'approval_allow' | 'approval_reject' | 'tool_blocked' | 'tool_start' | 'tool_result' |
  'tool_error' | 'goal_check' | 'turn_end' | 'turn_limit'

export interface ActivityEvent {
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

export interface Session extends SessionSummary {
  messages: Message[]
  goal: string | null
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

type StreamUpdate = { type: 'start'; turn: number } | { type: 'delta'; text: string } |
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

async function request<T>(path: string, body?: RequestBody): Promise<T> {
  const response = await fetchApi(path, body)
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
  health: () => request<Health>('/health'),
  sessions: () => request<{ sessions: SessionSummary[] }>('/sessions'),
  create: () => request<Session>('/sessions', {}),
  detail: (threadId: string) => request<Session>('/sessions/detail?' + new URLSearchParams({ thread_id: threadId })),
  chat: (threadId: string, prompt: string) =>
    streamRequest('/chat/stream', { thread_id: threadId, prompt }),
  approve: (threadId: string, interruptId: string, approved: boolean) =>
    streamRequest('/chat/approval/stream', { thread_id: threadId, interrupt_id: interruptId, approved }),
  poll: (threadId: string) => streamRequest('/chat/poll/stream', { thread_id: threadId }),
}
