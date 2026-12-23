import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api, ApiError } from './api'
import type { ApprovalScope, ActivityEvent, CommandSpec, GoalEvent, Health, Message, PermissionMode, Session, SessionSummary, StreamRequest, TodoItem, TurnResult, WorkspaceItem } from './api'

const POLL_INTERVAL_MS = 2400
const BACKGROUND_SYNC_MS = 3000
const BUSY_RETRY_MS = 1000

function loadStoredMode(): PermissionMode {
  const saved = localStorage.getItem('astraops.permission_mode')
  return saved === 'read_only' || saved === 'auto' || saved === 'auto_review' || saved === 'ai_full'
    ? saved
    : 'auto'
}
export const statuses: Readonly<Record<string, string>> = {
  idle: '就绪', allow: '已回复', achieved: '目标达成', failed: '目标未达成',
  defer: '等待后台结果', limit: '达到回合上限', error: '处理失败',
  interrupted: '等待审批', running: '处理中', command: '命令完成',
}

export function useStudio() {
  const connection = ref<'connecting' | 'ready' | 'setup' | 'offline'>('connecting')
  const health = ref<Health>()
  const workspaces = ref<WorkspaceItem[]>([])
  const activeWorkspaceId = ref<string>(api.getWorkspaceId() || 'default')
  const activeWorkspace = computed(() =>
    workspaces.value.find((item) => item.id === activeWorkspaceId.value) ?? workspaces.value[0],
  )
  const switchingWorkspace = ref(false)
  const busy = ref(false)

  function threadStorageKey(wsId = activeWorkspaceId.value): string {
    return 'astraops.thread.' + (wsId || 'default')
  }

  function loadStoredThreadId(wsId = activeWorkspaceId.value): string | null {
    const scoped = sessionStorage.getItem(threadStorageKey(wsId))
    if (scoped) return scoped
    if (wsId === 'default') return sessionStorage.getItem('astraops.thread')
    return null
  }
  const modeChanging = ref(false)
  const renaming = ref(false)
  const preferredMode = ref<PermissionMode>(loadStoredMode())
  const permissionRevision = ref(0)
  const commands = ref<CommandSpec[]>([])
  const weixinCardId = ref<number>()
  const showTrace = ref(localStorage.getItem('astraops.trace') !== 'off')
  const streamText = ref(localStorage.getItem('astraops.stream') !== 'off')
  const liveGoal = ref<GoalEvent[]>([])
  const commandError = ref('')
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
  // Command snapshots sit between messages. Keep the backend indexes for plans and trace events.
  const timeline = computed(() => {
    const rows = messages.value.map((message, index) => ({ kind: 'message' as const, message, index }))
    const records = (current.value?.commands ?? []).map(record => ({ kind: 'command' as const, ...record }))
    return [...rows, ...records].sort((a, b) =>
      (a.kind === 'command' ? a.position : a.index + 0.5) - (b.kind === 'command' ? b.position : b.index + 0.5))
  })
  const lastUserIndex = computed(() => messages.value.map(({ role }) => role).lastIndexOf('user'))
  const goalPanels = computed(() => {
    const panels = new Map<number, GoalEvent[]>()
    for (const panel of current.value?.goals ?? []) {
      if (panel.message_index !== null) panels.set(panel.message_index, panel.events)
    }
    if (liveGoal.value.length) {
      const start = liveGoal.value[0].iterations === 0 && liveGoal.value[0].state === 'active'
      const index = start ? lastUserIndex.value : current.value?.goals.at(-1)?.message_index ?? lastUserIndex.value
      panels.set(index, [...(panels.get(index) ?? []), ...liveGoal.value])
    }
    return panels
  })
  const activeActivityIndex = computed(() =>
    (outgoing.value && !outgoing.value.content.startsWith('/')) || activityPending.value || liveActivity.value.length || livePlan.value !== undefined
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
  const decidingApprovalId = ref<string>()
  const ready = computed(() => connection.value === 'ready')
  const permissionMode = computed<PermissionMode>(() => current.value?.permission_mode ?? preferredMode.value)
  const approval = computed(() => {
    const pending = current.value?.pending_approval
    return pending && pending.id !== decidingApprovalId.value ? pending : null
  })
  const canCompose = computed(() => ready.value && !busy.value)
  const waiting = computed(() => !!approval.value || current.value?.status === 'defer')
  const canSend = computed(() => canCompose.value && !!prompt.value.trim() &&
    (!waiting.value || prompt.value.trimStart().startsWith('/')))
  const sessionStatus = computed(() => {
    if (!current.value) return ''
    if (decidingApprovalId.value && current.value.pending_approval?.id === decidingApprovalId.value) {
      return statuses.running
    }
    return statuses[current.value.status] ?? current.value.status
  })
  let pollTimer: number | undefined
  let streamController: AbortController | undefined
  let syncing = false
  let disposed = false

  function updateSession(session: Session, promote = false) {
    if (session.thread_id !== current.value?.thread_id) weixinCardId.value = undefined
    current.value = session
    if (session.permission_mode) {
      preferredMode.value = session.permission_mode
    }
    sessionStorage.setItem(threadStorageKey(), session.thread_id)
    const index = sessions.value.findIndex((row) => row.thread_id === session.thread_id)
    if (promote || index < 0) {
      sessions.value = [session, ...sessions.value.filter((row) => row.thread_id !== session.thread_id)]
    } else {
      sessions.value[index] = session
    }
  }

  function applyTurn({ session, outcome }: TurnResult, promote: boolean) {
    updateSession(session, promote)
    if (outcome?.status === 'command') {
      const record = session.commands.at(-1)
      const card = record?.card
      if (card?.name === 'weixin') weixinCardId.value = record?.id
      if (card && card.enabled !== null) {
        if (card.name === 'trace') showTrace.value = card.enabled
        if (card.name === 'stream') streamText.value = card.enabled
        localStorage.setItem('astraops.' + card.name, card.enabled ? 'on' : 'off')
      }
    } else if (outcome?.status === 'error') {
      notice.value = { message: outcome.reply_text, error: true }
    }
  }

  async function receiveTurn(request: StreamRequest, promote: boolean, showActivity = false) {
    const controller = new AbortController()
    streamController = controller
    activityPending.value = showActivity
    try {
      const result = await request((event) => {
        if (event.type.startsWith('permission.')) {
          if (event.type === 'permission.mode_changed' && current.value && typeof event.event.mode === 'string') {
            const nextMode = event.event.mode as PermissionMode
            current.value = { ...current.value, permission_mode: nextMode }
            preferredMode.value = nextMode
          }
          permissionRevision.value++
          return
        }
        if (event.type === 'goal') {
          liveGoal.value.push(event.event)
          return
        }
        if (event.type === 'activity') {
          liveActivity.value.push(event.event)
          return
        }
        if (event.type === 'plan') {
          livePlan.value = event.items
          return
        }
        if (!streamText.value) return
        const last = drafts.value.at(-1)
        if (event.type === 'start') {
          if (last?.turn === event.turn) last.content = ''
          else drafts.value.push({ role: 'assistant', content: '', turn: event.turn })
        } else if (last && event.type === 'delta') {
          last.content += event.text
        }
      }, controller.signal)
      if (!disposed) applyTurn(result, promote)
    } finally {
      drafts.value = []
      outgoing.value = undefined
      liveActivity.value = []
      liveGoal.value = []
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
          latest.title !== previous.title ||
          latest.commands.at(-1)?.id !== previous.commands.at(-1)?.id ||
          latest.goal !== previous.goal ||
          latest.permission_mode !== previous.permission_mode ||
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
    if (!session.pending_approval && ((session.scheduled_jobs ?? 0) > 0 || session.team_sync || session.thread_id.startsWith('weixin_'))) {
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
    if (!polling) {
      notice.value = undefined
      commandError.value = ''
    }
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

  async function syncWorkspaceRegistry() {
    const listing = await api.workspaces()
    workspaces.value = listing.workspaces
    const wanted = api.getWorkspaceId()
    const matched = wanted
      ? listing.workspaces.find((item) => item.id === wanted && item.available)
      : undefined
    const resolvedId = matched ? matched.id : listing.active_id
    activeWorkspaceId.value = resolvedId
    api.setWorkspaceId(resolvedId)
  }

  async function refresh() {
    await perform(async () => {
      connection.value = 'connecting'
      try {
        await syncWorkspaceRegistry()
        health.value = await api.health()
      } catch (error) {
        connection.value = 'offline'
        throw error
      }
      if (health.value.status === 'setup_required') {
        connection.value = 'setup'
        sessions.value = []
        current.value = undefined
        notice.value = { message: '请打开「设置 → 模型与连接」，填写模型 ID 和 API Key。', error: true }
        return
      }
      connection.value = 'ready'
      const [catalog, list] = await Promise.all([api.commands(), api.sessions()])
      commands.value = catalog
      sessions.value = list.sessions
      const selectedId = current.value?.thread_id ?? loadStoredThreadId()
      if (selectedId && !sessions.value.some(row => row.thread_id === selectedId)) {
        try {
          updateSession(await api.detail(selectedId))
          return
        } catch (error) {
          if (!(error instanceof ApiError && error.code === 'SESSION_NOT_FOUND')) throw error
          sessionStorage.removeItem(threadStorageKey())
        }
      }
      const selected = sessions.value.find((row) => row.thread_id === selectedId) ?? sessions.value[0]
      if (selected) {
        updateSession(await api.detail(selected.thread_id))
      } else {
        current.value = undefined
      }
    })
  }

  async function reloadWorkspaces() {
    try {
      const listing = await api.workspaces()
      workspaces.value = listing.workspaces
    } catch {
      // Non-fatal background refresh
    }
  }

  async function switchWorkspace(workspaceId: string): Promise<boolean> {
    if (!workspaceId || workspaceId === activeWorkspaceId.value || busy.value || switchingWorkspace.value) {
      return false
    }
    switchingWorkspace.value = true
    window.clearTimeout(pollTimer)
    try {
      const listing = await api.activateWorkspace(workspaceId)
      workspaces.value = listing.workspaces
      activeWorkspaceId.value = workspaceId
      api.setWorkspaceId(workspaceId)
      current.value = undefined
      sessions.value = []
      weixinCardId.value = undefined
      notice.value = undefined
      commandError.value = ''
      await refresh()
      return true
    } catch (error) {
      const message = error instanceof ApiError ? error.message : '切换工作区失败，请稍后重试。'
      notice.value = { message, error: true }
      return false
    } finally {
      switchingWorkspace.value = false
    }
  }

  async function bindNewWorkspace(path: string, name = '', createIfMissing = false): Promise<boolean> {
    if (busy.value || switchingWorkspace.value) return false
    switchingWorkspace.value = true
    window.clearTimeout(pollTimer)
    try {
      const res = await api.bindWorkspace(path, name, createIfMissing, true)
      workspaces.value = res.workspaces
      activeWorkspaceId.value = res.bound_id
      api.setWorkspaceId(res.bound_id)
      current.value = undefined
      sessions.value = []
      weixinCardId.value = undefined
      notice.value = undefined
      commandError.value = ''
      await refresh()
      return true
    } catch (error) {
      const message = error instanceof ApiError ? error.message : '绑定工作区失败，请检查目录路径。'
      notice.value = { message, error: true }
      throw error
    } finally {
      switchingWorkspace.value = false
    }
  }

  async function renameWorkspaceItem(workspaceId: string, name: string): Promise<boolean> {
    const clean = name.trim()
    if (!clean) return false
    try {
      const res = await api.renameWorkspace(workspaceId, clean)
      workspaces.value = res.workspaces
      if (health.value && workspaceId === activeWorkspaceId.value) {
        health.value = { ...health.value, workspace: clean }
      }
      return true
    } catch (error) {
      const message = error instanceof ApiError ? error.message : '修改工作区名称失败。'
      notice.value = { message, error: true }
      return false
    }
  }

  async function unbindWorkspaceItem(workspaceId: string): Promise<boolean> {
    if (busy.value || switchingWorkspace.value) return false
    const wasActive = workspaceId === activeWorkspaceId.value
    try {
      const res = await api.unbindWorkspace(workspaceId)
      workspaces.value = res.workspaces
      sessionStorage.removeItem(threadStorageKey(workspaceId))
      if (wasActive) {
        activeWorkspaceId.value = res.active_id
        api.setWorkspaceId(res.active_id)
        current.value = undefined
        sessions.value = []
        weixinCardId.value = undefined
        await refresh()
      }
      return true
    } catch (error) {
      const message = error instanceof ApiError ? error.message : '解除工作区绑定失败。'
      notice.value = { message, error: true }
      return false
    }
  }

  function selectSession(threadId: string) {
    return perform(async () => updateSession(await api.detail(threadId)))
  }

  async function createAndSyncMode(): Promise<Session> {
    const wanted = preferredMode.value
    const created = await api.create()
    if (wanted && created.permission_mode && created.permission_mode !== wanted) {
      const updated = await api.setPermissionMode(created.thread_id, wanted)
      return { ...created, permission_mode: updated.mode }
    }
    return created
  }

  function createSession() {
    return perform(async () => updateSession(await createAndSyncMode(), true))
  }

  async function renameSession(threadId: string, rawTitle: string): Promise<boolean> {
    const clean = rawTitle.trim().replace(/\s+/g, ' ')
    if (!clean) {
      notice.value = { message: '会话名称不能为空。', error: true }
      return false
    }
    const existing = sessions.value.find((row) => row.thread_id === threadId) ??
      (current.value?.thread_id === threadId ? current.value : undefined)
    if (existing && existing.title === clean) return true
    if (!ready.value || renaming.value) return false
    renaming.value = true
    try {
      const updated = await api.renameSession(threadId, clean)
      sessions.value = sessions.value.map((row) =>
        row.thread_id === threadId ? { ...row, title: updated.title } : row,
      )
      if (current.value?.thread_id === threadId) {
        current.value = { ...current.value, title: updated.title }
      }
      notice.value = undefined
      return true
    } catch (error) {
      const message = error instanceof ApiError ? error.message : '重命名会话失败，请稍后重试。'
      notice.value = { message, error: true }
      return false
    } finally {
      renaming.value = false
    }
  }

  async function setPermissionMode(mode: PermissionMode) {
    preferredMode.value = mode
    localStorage.setItem('astraops.permission_mode', mode)
    const session = current.value
    if (!session || !ready.value || modeChanging.value) return
    modeChanging.value = true
    try {
      const updated = await api.setPermissionMode(session.thread_id, mode)
      if (current.value?.thread_id === session.thread_id) {
        current.value = { ...current.value, permission_mode: updated.mode }
      }
      permissionRevision.value++
    } catch (error) {
      const message = error instanceof ApiError ? error.message : '切换权限模式失败，请稍后重试。'
      notice.value = { message, error: true }
    } finally {
      modeChanging.value = false
    }
  }

  async function send(command?: string) {
    const text = command ?? prompt.value.trim()
    if (!canCompose.value || (!command && !canSend.value)) return
    const previousCount = current.value?.message_count ?? 0
    const sent = await perform(async () => {
      outgoing.value = { role: 'user', content: text }
      if (!command) prompt.value = ''
      if (!current.value && !/^\/(new|use|resume)(?:\s|$)/i.test(text)) {
        updateSession(await createAndSyncMode(), true)
      }
      await receiveTurn(api.chat(current.value?.thread_id, text), true)
    })
    outgoing.value = undefined
    if (!sent && !disposed && (current.value?.message_count ?? 0) <= previousCount) {
      if (!command) prompt.value = text
      if (text.startsWith('/') && notice.value?.error) {
        commandError.value = notice.value.message
        notice.value = undefined
      }
    }
  }

  async function decide(approved: boolean, scope: ApprovalScope = 'once') {
    const session = current.value
    const pending = session?.pending_approval
    if (!session || !pending || busy.value || disposed) return
    decidingApprovalId.value = pending.id
    try {
      await perform(() => receiveTurn(api.approve(session.thread_id, pending.id, approved, scope), true, true))
    } finally {
      decidingApprovalId.value = undefined
    }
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
    commands, timeline, weixinCardId, goalPanels, showTrace, commandError, waiting, canSend,
    permissionMode, modeChanging, setPermissionMode,
    renaming, renameSession,
    workspaces, activeWorkspaceId, activeWorkspace, switchingWorkspace,
    reloadWorkspaces, switchWorkspace, bindNewWorkspace, renameWorkspaceItem, unbindWorkspaceItem,
    refresh, selectSession, createSession, send, decide, permissionRevision,
  }
}
