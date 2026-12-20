<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from './api'
import type { Approval, ApprovalScope, PermissionEvent, PermissionGrant } from './api'

const props = defineProps<{
  thread: string
  main: Approval | null
  busy: boolean
  revision: number
  active: boolean
}>()
const emit = defineEmits<{
  mainDecision: [approved: boolean, scope: ApprovalScope]
  counts: [pending: number, grants: number]
}>()
const workers = ref<Approval[]>([])
const grants = ref<PermissionGrant[]>([])
const audit = ref<PermissionEvent[]>([])
const cards = computed(() => [...workers.value, ...(props.main ? [props.main] : [])].sort((a, b) => a.created - b.created))
const sending = ref(new Set<string>())
const error = ref('')
const offline = ref(false)
const expanded = ref(false)
const now = ref(Date.now())
let timer: number | undefined
let generation = 0
const labels: Record<string, string> = {
  approved_once: '单次批准', approved_task: '批准任务范围', approved_file: '批准指定文件',
  allow: '策略允许', deny: '策略拒绝', requested: '请求审批', executing: '开始执行', returned: '已返回',
  granted: '授予权限', revoked: '已撤销', expired: '已失效', denied: '已拒绝', error: '执行出错',
  rule_allowed: '命中任务授权', unknown: '结果未知',
  review_requested: '提交自动审查', review_allowed: '自动审查通过',
  review_denied: '自动审查拦截', review_escalated: '审查转交人工',
  mode_read_only: '切换为只读模式', mode_auto: '切换为默认模式',
  mode_auto_review: '切换为自动审批模式', mode_ai_full: '切换为全权 AI 审批模式',
}

async function refresh() {
  const version = ++generation
  try {
    const [state, history] = await Promise.all([api.permissions(props.thread),
      expanded.value ? api.audit(props.thread) : Promise.resolve(null)])
    if (generation !== version) return
    workers.value = state.pending.filter(item => item.role === 'teammate')
    grants.value = state.grants
    if (history) audit.value = history.events
    offline.value = false
  } catch {
    if (generation === version) offline.value = true
  }
}

async function perform(id: string, action: () => Promise<unknown>) {
  if (sending.value.has(id)) return
  sending.value.add(id)
  error.value = ''
  try {
    await action()
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '操作失败，请刷新重试。'
  } finally {
    await refresh()
    sending.value.delete(id)
  }
}

function decide(card: Approval, approved: boolean, scope: ApprovalScope = 'once') {
  if (card.role === 'lead') {
    emit('mainDecision', approved, scope)
    return
  }
  void perform(card.id, () => api.decideWorker(props.thread, card.request_id, approved, scope))
}

function toggle() {
  expanded.value = !expanded.value
  void refresh()
}
defineExpose({ toggle })
watch([cards, grants], () => emit('counts', cards.value.length, grants.value.length), { immediate: true })
watch(() => [props.revision, props.busy, props.active, props.main?.id], refresh)
onMounted(() => {
  void refresh()
  timer = window.setInterval(() => {
    now.value = Date.now()
    if (props.active || props.busy || workers.value.length || grants.value.length || expanded.value || offline.value) {
      void refresh()
    }
  }, 1800)
})
onBeforeUnmount(() => { generation++; window.clearInterval(timer) })
</script>

<template>
  <div v-if="cards.length || grants.length || expanded || error || offline" class="permissions">
    <header class="permission-bar">
      <strong>{{ cards.length ? '等待审批 · ' + cards.length : '权限管理' }}</strong>
      <button type="button" @click="toggle">{{ expanded ? '收起记录' : '有效授权 ' + grants.length + ' · 查看记录' }}</button>
    </header>
    <p v-if="offline" role="alert">暂时无法同步权限，正在重试。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="expanded" class="management">
      <div v-for="grant in grants" :key="grant.id" class="grant">
        <span>{{ grant.actor }} · {{ grant.task_id || '当前请求' }} · 仅写入和编辑普通文件<br>
          <code>{{ grant.path }}{{ grant.directory ? '（含子目录）' : '' }}</code></span>
        <button type="button" :disabled="sending.has(grant.id)"
          @click="perform(grant.id, () => api.revoke(thread, grant.id))">撤销</button>
      </div>
      <p v-if="!grants.length">当前没有有效的任务授权。</p>
      <details>
        <summary>最近的权限记录 · {{ audit.length }}</summary>
        <div v-for="item in audit" :key="item.seq" class="audit-row">
          {{ new Date(item.at * 1000).toLocaleTimeString() }} · {{ item.actor }} · {{ item.tool }} · {{ labels[item.event] || item.event }}
        </div>
      </details>
    </div>
    <section v-for="card in cards" :key="card.id" class="approval" :aria-label="'审批 ' + card.actor">
      <div class="approval-head">
        <h2>{{ card.role === 'lead' ? '主代理' : '队友 · ' + card.actor }} 请求 {{ card.tool }}</h2>
        <span v-if="card.expires_at" class="approval-reason">剩余 {{ Math.max(0, Math.ceil(card.expires_at - now / 1000)) }} 秒</span>
      </div>
      <div class="context">{{ card.task_id ? card.task_id + ' · v' + card.version : '当前请求' }} · {{ card.cwd }}</div>
      <div v-if="card.intent" class="approval-intent">
        <span class="approval-intent-label">模型意图</span>
        <p>{{ card.intent }}</p>
      </div>
      <div v-if="card.review_note" class="approval-review-note">
        <span class="approval-review-label">审查 Agent 提示</span>
        <p>{{ card.review_note }}</p>
      </div>
      <div class="approval-reason">{{ card.reason }}</div>
      <template v-if="card.tool === 'bash'">
        <strong>{{ card.args.run_in_background ? '后台执行' : '前台执行' }}</strong>
        <pre>{{ card.args.command }}</pre>
      </template>
      <template v-else-if="card.target">
        <code>{{ card.target }}</code>
        <pre v-if="card.diff">{{ card.diff }}</pre>
        <details v-if="!card.sensitive"><summary>完整参数</summary><pre>{{ JSON.stringify(card.args, null, 2) }}</pre></details>
        <p v-else>敏感文件内容已隐藏。</p>
      </template>
      <pre v-else>{{ JSON.stringify(card.args, null, 2) }}</pre>
      <div v-if="card.grantable" class="context">
        {{ card.task_id ? '此任务' : '本次请求' }}内，仅允许该代理写入和编辑普通文件。
        <span v-if="card.directory">授权目录含子目录 · {{ card.directory }}</span>
      </div>
      <fieldset class="actions" :disabled="sending.has(card.id) || (card.role === 'lead' && busy)">
        <button type="button" @click="decide(card, false)">拒绝</button>
        <button v-if="card.grantable" type="button" @click="decide(card, true, 'file')">授权此文件</button>
        <button v-if="card.directory" type="button" @click="decide(card, true, 'task')">授权此目录</button>
        <button type="button" class="accent" @click="decide(card, true)">仅批准一次</button>
      </fieldset>
    </section>
  </div>
</template>

<style scoped>
.permissions { max-height: min(48dvh, 560px); overflow-y: auto; overflow-wrap: anywhere; font-size: .86rem; margin-bottom: 8px; }
.permission-bar, .grant { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 8px 2px; }
.permission-bar { position: sticky; top: 0; background: var(--rail); padding-inline: 12px; z-index: 1; }
.permission-bar button, .grant button { border: 0; background: none; color: var(--accent); white-space: nowrap; }
.management { padding: 8px 12px; background: var(--surface); margin: 6px 0; }
.context, .audit-row, summary { color: var(--muted); font-size: .8rem; margin-block: 6px; }
summary { cursor: pointer; }
.approval { margin: 6px 0; }
.approval-review-note {
  margin: 8px 0 6px; padding: 9px 12px; border-left: 3px solid var(--amber);
  border-radius: 7px; background: #2b261c;
}
.approval-review-label { display: block; color: var(--amber); font-size: .74rem; font-weight: 700; letter-spacing: .03em; }
.approval-review-note p { margin: 3px 0 0; color: var(--ink); font-size: .88rem; }
.actions { flex-wrap: wrap; padding: 0; margin: 12px 0 0; border: 0; min-width: 0; }
p { margin: 6px 0; }
[role=alert] { color: var(--amber); }
code { color: var(--accent); }
</style>
