<script setup lang="ts">
import { computed } from 'vue'
import type { ActivityEvent, ActivityKind } from './api'

const props = defineProps<{
  events: ActivityEvent[]
  title?: string
  running?: boolean
  waiting?: string
}>()

const labels: Record<ActivityKind, string> = {
  context: '已准备上下文',
  model_start: '正在调用模型',
  model_result: '模型已返回',
  model_error: '模型调用失败',
  approval_wait: '等待工具审批',
  approval_allow: '已批准',
  approval_reject: '已拒绝',
  review_allow: '审查 Agent 自动批准',
  review_reject: '审查 Agent 已拦截',
  review_escalate: '审查 Agent 转人工确认',
  tool_blocked: '工具调用被策略拦截',
  tool_start: '正在调用工具',
  tool_result: '工具已返回',
  tool_error: '工具调用失败',
  goal_check: '正在核验目标',
  turn_end: '本轮处理完成',
  turn_limit: '达到回合上限',
}
const alerts = new Set<ActivityKind>([
  'model_error', 'approval_wait', 'approval_reject', 'review_reject', 'review_escalate',
  'tool_blocked', 'tool_error', 'turn_limit',
])

const currentLabel = computed(() => {
  const last = props.events.at(-1)
  return last ? labels[last.kind] : '正在处理'
})
const toolCount = computed(() => props.events.filter(({ kind }) => kind === 'tool_start').length)

function formatDuration(milliseconds: number) {
  return milliseconds < 1000 ? `${milliseconds} ms` : `${(milliseconds / 1000).toFixed(1)} s`
}
</script>

<template>
  <details class="turn-activity">
    <summary>
      <span class="activity-title">{{ title || '调用过程' }}</span>
      <span v-if="running" class="activity-current" role="status">{{ currentLabel }}</span>
      <span v-else-if="waiting" class="activity-waiting">{{ waiting }}</span>
      <span v-else class="activity-count">{{ events.length }} 个事件<span v-if="toolCount"> · {{ toolCount }} 次工具调用</span></span>
    </summary>
    <ol v-if="events.length" class="activity-steps" aria-label="调用步骤">
      <li v-for="(event, index) in events" :key="index" :class="{ 'activity-alert': alerts.has(event.kind) }">
        <span>{{ event.actor ? event.actor + ' · ' : '' }}{{ labels[event.kind] }}</span>
        <code v-if="event.tool">{{ event.tool }}</code>
        <span v-if="event.duration_ms != null" class="activity-metric">{{ formatDuration(event.duration_ms) }}</span>
        <span v-if="event.tokens != null" class="activity-metric">{{ event.tokens.toLocaleString() }} tokens</span>
      </li>
    </ol>
    <p v-else class="activity-empty">{{ currentLabel }}</p>
  </details>
</template>
