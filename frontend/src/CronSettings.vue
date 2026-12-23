<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, ApiError } from './api'
import type { CronJobItem, CronSessionOption } from './api'

const props = defineProps<{
  currentThreadId?: string
  active?: boolean
}>()

const emit = defineEmits<{
  close: []
  openSession: [threadId: string]
  changed: [count: number]
}>()

const loading = ref(false)
const submitting = ref(false)
const cancellingId = ref<string | null>(null)
const confirmCancelId = ref<string | null>(null)

const workspaceName = ref('')
const schedulerRunning = ref(false)
const storePath = ref('')
const sessions = ref<CronSessionOption[]>([])
const jobs = ref<CronJobItem[]>([])
const feedback = ref<{ text: string; error: boolean } | null>(null)

const scopeFilter = ref<'all' | 'current'>('all')
const searchQuery = ref('')

const createOpen = ref(false)
const formCron = ref('*/5 * * * *')
const formThreadId = ref(props.currentThreadId || 'default')
const formRecurring = ref(true)
const formPrompt = ref('')

const CRON_PRESETS = [
  { label: '每 5 分钟', cron: '*/5 * * * *' },
  { label: '每 30 分钟', cron: '*/30 * * * *' },
  { label: '每小时整点', cron: '0 * * * *' },
  { label: '每天 09:00', cron: '0 9 * * *' },
  { label: '工作日 09:30', cron: '30 9 * * 1-5' },
] as const

const currentSessionJobsCount = computed(() => {
  if (!props.currentThreadId) return 0
  return jobs.value.filter((j) => j.thread_id === props.currentThreadId).length
})

const filteredJobs = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return jobs.value.filter((job) => {
    if (scopeFilter.value === 'current' && props.currentThreadId && job.thread_id !== props.currentThreadId) {
      return false
    }
    if (!q) return true
    return (
      job.id.toLowerCase().includes(q) ||
      job.cron.toLowerCase().includes(q) ||
      job.cron_readable.toLowerCase().includes(q) ||
      job.thread_title.toLowerCase().includes(q) ||
      job.thread_id.toLowerCase().includes(q) ||
      job.prompt.toLowerCase().includes(q)
    )
  })
})

const sessionOptions = computed<CronSessionOption[]>(() => {
  const list = [...sessions.value]
  if (props.currentThreadId && !list.some((s) => s.thread_id === props.currentThreadId)) {
    list.unshift({ thread_id: props.currentThreadId, title: '当前活动会话' })
  }
  if (!list.length) {
    list.push({ thread_id: 'default', title: '默认会话 (default)' })
  }
  return list
})

function applySnapshot(res: {
  workspace_name: string
  scheduler_running: boolean
  store_path: string
  sessions: CronSessionOption[]
  jobs: CronJobItem[]
}) {
  workspaceName.value = res.workspace_name
  schedulerRunning.value = res.scheduler_running
  storePath.value = res.store_path
  sessions.value = res.sessions
  jobs.value = res.jobs
  emit('changed', res.jobs.length)
  if (!sessionOptions.value.some((s) => s.thread_id === formThreadId.value)) {
    formThreadId.value = props.currentThreadId || sessionOptions.value[0]?.thread_id || 'default'
  }
}

async function loadCrons(silent = false) {
  if (!silent) {
    loading.value = true
    feedback.value = null
  }
  try {
    const res = await api.crons()
    applySnapshot(res)
  } catch (err) {
    if (!silent) {
      feedback.value = {
        text: err instanceof ApiError ? err.message : '加载定时任务列表失败。',
        error: true,
      }
    }
  } finally {
    if (!silent) loading.value = false
  }
}

async function handleCreate() {
  if (!formCron.value.trim() || !formPrompt.value.trim() || submitting.value) return
  submitting.value = true
  feedback.value = null
  try {
    const res = await api.createCron({
      cron: formCron.value.trim(),
      prompt: formPrompt.value.trim(),
      recurring: formRecurring.value,
      thread_id: formThreadId.value || props.currentThreadId || 'default',
    })
    applySnapshot(res)
    formPrompt.value = ''
    createOpen.value = false
    feedback.value = { text: `已创建定时任务 ${res.created_id}。`, error: false }
  } catch (err) {
    feedback.value = {
      text: err instanceof ApiError ? err.message : '创建定时任务失败，请检查 Cron 表达式。',
      error: true,
    }
  } finally {
    submitting.value = false
  }
}

async function handleCancel(job: CronJobItem) {
  if (cancellingId.value) return
  if (confirmCancelId.value !== job.id) {
    confirmCancelId.value = job.id
    return
  }
  confirmCancelId.value = null
  cancellingId.value = job.id
  feedback.value = null
  try {
    const res = await api.cancelCron(job.id)
    applySnapshot(res)
    feedback.value = { text: `已取消定时任务 ${job.id}。`, error: false }
  } catch (err) {
    feedback.value = {
      text: err instanceof ApiError ? err.message : '取消定时任务失败。',
      error: true,
    }
  } finally {
    cancellingId.value = null
  }
}

function statusBadge(job: CronJobItem): { text: string; cls: string } {
  if (job.pending_delivery) {
    return { text: '已触发 · 等待会话处理', cls: 'pending' }
  }
  if (job.status === 'active') {
    return { text: '运行中 · 等待下次触发', cls: 'active' }
  }
  return { text: '待机 · 配置模型后启动', cls: 'paused' }
}

let pollTimer: number | undefined

watch(
  () => props.active,
  (isActive) => {
    if (isActive) {
      void loadCrons(true)
    }
  },
)

onMounted(() => {
  if (props.currentThreadId) {
    formThreadId.value = props.currentThreadId
  }
  void loadCrons()
  pollTimer = window.setInterval(() => {
    if (props.active !== false && !submitting.value && !cancellingId.value) {
      void loadCrons(true)
    }
  }, 10000)
})

onBeforeUnmount(() => {
  window.clearInterval(pollTimer)
})
</script>

<template>
  <div class="settings-content cron-settings-root">
    <header class="settings-header">
      <div>
        <h2>工作区定时任务看板</h2>
        <p>查看与管理当前工作区（<strong>{{ workspaceName || '本地' }}</strong>）下所有会话的周期及单次计划任务。</p>
      </div>
      <div class="settings-header-actions">
        <button class="icon-button" type="button" :disabled="loading" @click="loadCrons()">↻ 刷新</button>
        <button class="accent" type="button" @click="createOpen = !createOpen">
          {{ createOpen ? '收起新建' : '＋ 新建定时任务' }}
        </button>
        <button class="icon-button" type="button" aria-label="关闭设置" @click="emit('close')">✕</button>
      </div>
    </header>

    <div class="context-metrics-bar cron-metrics-bar" aria-label="调度器运行指标">
      <span>
        调度引擎：
        <strong :class="{ 'cron-status-live': schedulerRunning, 'cron-status-idle': !schedulerRunning }">
          {{ schedulerRunning ? '● 在线轮询中' : '○ 待机未启动' }}
        </strong>
      </span>
      <span>工作区总任务：<strong>{{ jobs.length }}</strong> 条</span>
      <span v-if="currentThreadId">当前会话任务：<strong>{{ currentSessionJobsCount }}</strong> 条</span>
      <span class="cron-store-path" :title="storePath">存储：<code>{{ storePath || '.scheduled_tasks.json' }}</code></span>
    </div>

    <p v-if="feedback" class="skills-feedback" :class="{ error: feedback.error }" role="status">
      {{ feedback.text }}
    </p>

    <div class="context-scroll-body">
      <section v-if="createOpen" class="context-card cron-create-card">
        <div class="context-card-head">
          <div>
            <h3>新建工作区定时任务</h3>
            <p>标准 5 段式 Cron（分 时 日 月 周），到期后将自动投递至目标会话触发 Agent 执行。</p>
          </div>
        </div>

        <div class="cron-preset-bar">
          <span class="context-sub-label">快捷模板：</span>
          <button
            v-for="preset in CRON_PRESETS"
            :key="preset.cron"
            type="button"
            class="context-filter-chip"
            :class="{ enabled: formCron.trim() === preset.cron }"
            @click="formCron = preset.cron"
          >{{ preset.label }} ({{ preset.cron }})</button>
        </div>

        <div class="cron-form-grid">
          <label class="skill-field">
            <span>Cron 表达式（分 时 日 月 周）</span>
            <input v-model="formCron" type="text" placeholder="例如 */5 * * * *" />
          </label>
          <label class="skill-field">
            <span>投递目标会话</span>
            <select v-model="formThreadId">
              <option v-for="opt in sessionOptions" :key="opt.thread_id" :value="opt.thread_id">
                {{ opt.title }} ({{ opt.thread_id }})
              </option>
            </select>
          </label>
          <label class="skill-field">
            <span>触发模式</span>
            <select v-model="formRecurring">
              <option :value="true">周期循环触发 (Recurring)</option>
              <option :value="false">单次触发后自动移除 (One-shot)</option>
            </select>
          </label>
        </div>

        <label class="skill-field">
          <span>定时执行提示词（Prompt）</span>
          <textarea
            v-model="formPrompt"
            class="cron-prompt-input"
            rows="3"
            maxlength="8000"
            placeholder="例如：检查当前工作区服务健康状态与错误日志，如有异常请汇总原因。"
          ></textarea>
        </label>

        <div class="cron-create-actions">
          <button class="icon-button" type="button" :disabled="submitting" @click="createOpen = false">取消</button>
          <button
            class="accent"
            type="button"
            :disabled="!formCron.trim() || !formPrompt.trim() || submitting"
            @click="handleCreate"
          >{{ submitting ? '正在保存…' : '保存定时任务' }}</button>
        </div>
      </section>

      <div class="cron-toolbar">
        <div class="cron-scope-tabs" role="tablist" aria-label="任务范围筛选">
          <button
            type="button"
            class="context-filter-chip"
            :class="{ enabled: scopeFilter === 'all' }"
            @click="scopeFilter = 'all'"
          >全部工作区 ({{ jobs.length }})</button>
          <button
            v-if="currentThreadId"
            type="button"
            class="context-filter-chip"
            :class="{ enabled: scopeFilter === 'current' }"
            @click="scopeFilter = 'current'"
          >仅当前会话 ({{ currentSessionJobsCount }})</button>
        </div>
        <input
          v-model="searchQuery"
          class="cron-search-input"
          type="search"
          placeholder="搜索任务 ID、Cron、会话或提示词…"
        />
      </div>

      <p v-if="loading && !jobs.length" class="placeholder">正在加载工作区定时任务…</p>

      <div v-else-if="!filteredJobs.length" class="context-card cron-empty-card">
        <strong>{{ jobs.length ? '没有匹配筛选条件的定时任务' : '当前工作区暂无定时任务' }}</strong>
        <p>
          你可以在上方点击「＋ 新建定时任务」手动创建，也可以直接在对话中告诉 Agent（例如：<em>“帮我设置每 10 分钟检查一次构建状态”</em>）。
        </p>
      </div>

      <div v-else class="cron-jobs-list">
        <article v-for="job in filteredJobs" :key="job.id" class="context-card cron-job-card">
          <header class="cron-job-head">
            <div class="cron-job-badges">
              <code class="cron-job-id">{{ job.id }}</code>
              <span class="skill-state-badge" :class="{ active: job.recurring }">
                {{ job.recurring ? '周期循环' : '单次触发' }}
              </span>
              <span class="cron-state-pill" :class="statusBadge(job).cls">
                {{ statusBadge(job).text }}
              </span>
              <span v-if="!job.durable" class="context-llm-tag">内存临时</span>
            </div>
            <button
              class="icon-button"
              :class="{ 'danger-outline': confirmCancelId === job.id }"
              type="button"
              :disabled="cancellingId === job.id"
              @click="handleCancel(job)"
            >{{ cancellingId === job.id ? '取消中…' : (confirmCancelId === job.id ? '确认取消？' : '取消任务') }}</button>
          </header>

          <div class="cron-schedule-grid">
            <div class="cron-meta-cell">
              <span class="cron-meta-label">Cron 规则</span>
              <div class="cron-expr-row">
                <code>{{ job.cron }}</code>
                <strong>{{ job.cron_readable }}</strong>
              </div>
            </div>
            <div class="cron-meta-cell">
              <span class="cron-meta-label">下次预计触发</span>
              <strong>{{ job.pending_delivery ? '已入队等待会话消费' : (job.next_fire_at || '—') }}</strong>
            </div>
            <div class="cron-meta-cell">
              <span class="cron-meta-label">上次触发分钟</span>
              <span>{{ job.last_fired_minute || '尚未触发' }}</span>
            </div>
            <div class="cron-meta-cell">
              <span class="cron-meta-label">归属会话</span>
              <div class="cron-session-row">
                <span class="cron-session-title" :title="job.thread_id">{{ job.thread_title }}</span>
                <span v-if="job.thread_id === currentThreadId" class="ws-tag default">当前会话</span>
                <button
                  v-else
                  class="context-inline-btn cron-jump-btn"
                  type="button"
                  @click="emit('openSession', job.thread_id)"
                >跳转会话 ↗</button>
              </div>
            </div>
          </div>

          <div class="cron-prompt-wrap">
            <span class="cron-meta-label">触发执行 Prompt</span>
            <pre class="memory-record-body cron-prompt-body">{{ job.prompt }}</pre>
          </div>
        </article>
      </div>
    </div>
  </div>
</template>
