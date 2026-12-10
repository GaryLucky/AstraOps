import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api, ApiError } from './api'
import type { ActivityEvent, Health, Message, Session, SessionSummary, StreamRequest, TodoItem, TurnResult } from './api'

const POLL_INTERVAL_MS = 2400
const BACKGROUND_SYNC_MS = 3000
const BUSY_RETRY_MS = 1000
const statuses: Readonly<Record<string, string>> = {
  idle: '就绪', allow: '已回复', achieved: '目标达成', failed: '目标未达成',
  defer: '等待后台结果', limit: '达到回合上限', error: '处理失败',
  interrupted: '等待审批', running: '处理中', command: '命令完成',
}

export function useStudio() {
  const connection = ref<'connecting' | 'ready' | 'setup' | 'offline'>('connecting')
  const health = ref<Health>()
  const busy = ref(false)
  const current = ref<Session>()
  const sessions = ref<SessionSummary[]>([])
  const prompt = ref('')
  const outgoing = ref<Message>()
  const drafts = ref<(Message & { turn: number })[]>([])
  const liveActivity = ref<ActivityEvent[]>([])
  const livePlan = ref<TodoItem[]>()
  const activityPending = ref(false)
  const messages = computed(() => [
    ...(current.value?.messages ?? []),
    ...(outgoing.value ? [outgoing.value] : []),
    ...drafts.value.filter(({ content }) => content !== ''),
  ])
  const lastUserIndex = computed(() => messages.value.map(({ role }) => role).lastIndexOf('user'))
  const activeActivityIndex = computed(() =>
    outgoing.value || activityPending.value || liveActivity.value.length || livePlan.value !== undefined
      ? lastUserIndex.value : null,
  )
  const activityPanels = computed(() => {
    const panels = new Map<number, ActivityEvent[]>()
    for (const turn of current.value?.activity ?? []) {
      if (turn.message_index !== null) panels.set(turn.message_index, turn.events)
    }
    const active = activeActivityIndex.value
    if (active !== null) {
      panels.set(active, [...(panels.get(active) ?? []), ...liveActivity.value])
    }
    return panels
  })
  const historyActivity = computed(() =>
    current.value?.activity?.find(({ message_index }) => message_index === null)?.events ?? [],
  )
  const planPanels = computed(() => {
    const plans = new Map(current.value?.plans?.map(({ message_index, items }) => [message_index, items]))
    if (activeActivityIndex.value !== null && livePlan.value !== undefined) {
      plans.set(activeActivityIndex.value, livePlan.value)
    }
    return plans
  })
  const notice = ref<{ message: string; error: boolean }>()
  const ready = computed(() => connection.value === 'ready')
  const approval = computed(() => current.value?.pending_approval)
  const canCompose = computed(() => ready.value && !busy.value && !approval.value && current.value?.status !== 'defer')
  const sessionStatus = computed(() => current.value ? statuses[current.value.status] ?? current.value.status : '')
  let pollTimer: number | undefined
  let streamController: AbortController | undefined
  let syncing = false
  let disposed = false

  function updateSession(session: Session, promote = false) {
    current.value = session
    const index = sessions.value.findIndex((row) => row.thread_id === session.thread_id)
    if (promote || index < 0) {
      sessions.value = [session, ...sessions.value.filter((row) => row.thread_id !== session.thread_id)]
    } else {
      sessions.value[index] = session
    }
  }

  function applyTurn({ session, outcome }: TurnResult, promote: boolean) {
    updateSession(session, promote)
    if (outcome && (outcome.status === 'command' || outcome.status === 'error')) {
      notice.value = { message: outcome.reply_text, error: outcome.status === 'error' }
    }
  }

  async function receiveTurn(request: StreamRequest, promote: boolean, showActivity = false) {
    const controller = new AbortController()
    streamController = controller
    activityPending.value = showActivity
    try {
      const result = await request((event) => {
        if (event.type === 'activity') {
          liveActivity.value.push(event.event)
          return
        }
        if (event.type === 'plan') {
          livePlan.value = event.items
          return
        }
        const last = drafts.value.at(-1)
        if (event.type === 'start') {
          if (last?.turn === event.turn) last.content = ''
          else drafts.value.push({ role: 'assistant', content: '', turn: event.turn })
        } else if (last) {
          last.content += event.text
        }
      }, controller.signal)
      if (!disposed) applyTurn(result, promote)
    } finally {
      drafts.value = []
      outgoing.value = undefined
      liveActivity.value = []
      livePlan.value = undefined
      activityPending.value = false
      streamController = undefined
    }
  }

  async function syncBackgroundSession(threadId: string) {
    const previous = current.value
    if (disposed || !ready.value || busy.value || syncing || previous?.thread_id !== threadId) return
    syncing = true
    let retryMs: number | undefined
    try {
      const latest = await api.detail(threadId)
      if (!disposed && !busy.value && current.value === previous) {
        if (
          latest.message_count !== previous.message_count ||
          latest.status !== previous.status ||
          latest.pending_approval?.id !== previous.pending_approval?.id ||
          latest.scheduled_jobs !== previous.scheduled_jobs ||
          latest.team_sync !== previous.team_sync ||
          latest.tokens !== previous.tokens ||
          latest.messages.length !== previous.messages.length ||
          latest.messages.some((message, index) =>
            message.role !== previous.messages[index].role || message.content !== previous.messages[index].content) ||
          JSON.stringify(latest.plans) !== JSON.stringify(previous.plans)
        ) {
          updateSession(latest)
        }
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === 'WORKSPACE_BUSY') {
        retryMs = BUSY_RETRY_MS
      }
    } finally {
      syncing = false
      if (!disposed && !busy.value) schedulePoll(retryMs)
    }
  }

  function schedulePoll(delayOverride?: number) {
    window.clearTimeout(pollTimer)
    const session = current.value
    if (disposed || !ready.value || busy.value || !session) return
    if (session.status === 'defer') {
      pollTimer = window.setTimeout(() => {
        void perform(() => receiveTurn(api.poll(session.thread_id), false), true)
      }, delayOverride ?? POLL_INTERVAL_MS)
      return
    }
    if (!session.pending_approval && ((session.scheduled_jobs ?? 0) > 0 || session.team_sync)) {
      const targetId = session.thread_id
      pollTimer = window.setTimeout(() => {
        void syncBackgroundSession(targetId)
      }, delayOverride ?? BACKGROUND_SYNC_MS)
    }
  }

  async function perform(action: () => Promise<void>, polling = false): Promise<boolean> {
    if (busy.value || disposed) return false
    busy.value = true
    window.clearTimeout(pollTimer)
    if (!polling) notice.value = undefined
    try {
      await action()
      return true
    } catch (error) {
      if (disposed) return false
      const code = error instanceof ApiError ? error.code : undefined
      if (!polling || code !== 'WORKSPACE_BUSY') {
        const message = error instanceof ApiError ? error.message : '请求失败，请刷新后重试。'
        notice.value = { message, error: true }
      }
      if (current.value && (code === 'STALE_APPROVAL' || code === 'APPROVAL_REQUIRED' || code === 'STREAM_INTERRUPTED')) {
        try {
          updateSession(await api.detail(current.value.thread_id))
        } catch {
          // The refresh button remains available if this read also fails.
        }
      }
      return false
    } finally {
      busy.value = false
      schedulePoll()
    }
  }

  async function refresh() {
    await perform(async () => {
      connection.value = 'connecting'
      try {
        health.value = await api.health()
      } catch (error) {
        connection.value = 'offline'
        throw error
      }
      if (health.value.status === 'setup_required') {
        connection.value = 'setup'
        sessions.value = []
        current.value = undefined
        notice.value = { message: '请配置后端模型和 API Key，重启服务后刷新。', error: true }
        return
      }
      connection.value = 'ready'
      sessions.value = (await api.sessions()).sessions
      const selected = sessions.value.find((row) => row.thread_id === current.value?.thread_id) ?? sessions.value[0]
      if (selected) {
        updateSession(await api.detail(selected.thread_id))
      } else {
        current.value = undefined
      }
    })
  }

  function selectSession(threadId: string) {
    return perform(async () => updateSession(await api.detail(threadId)))
  }

  function createSession() {
    return perform(async () => updateSession(await api.create(), true))
  }

  async function send() {
    const text = prompt.value.trim()
    if (!canCompose.value || !text) return
    const previousCount = current.value?.message_count ?? 0
    const sent = await perform(async () => {
      outgoing.value = { role: 'user', content: text }
      prompt.value = ''
      const session = current.value ?? await api.create()
      if (!current.value) updateSession(session, true)
      await receiveTurn(api.chat(session.thread_id, text), true)
    })
    outgoing.value = undefined
    if (!sent && !disposed && (current.value?.message_count ?? 0) <= previousCount) prompt.value = text
  }

  function decide(approved: boolean) {
    const session = current.value
    const pending = session?.pending_approval
    if (!session || !pending) return
    void perform(() => receiveTurn(api.approve(session.thread_id, pending.id, approved), true, true))
  }

  onMounted(refresh)
  onBeforeUnmount(() => {
    disposed = true
    window.clearTimeout(pollTimer)
    streamController?.abort()
  })

  return {
    connection, health, busy, current, sessions, prompt, messages, notice, ready, approval, canCompose, sessionStatus,
    lastUserIndex, activeActivityIndex, activityPanels, planPanels, historyActivity,
    refresh, selectSession, createSession, send, decide,
  }
}
