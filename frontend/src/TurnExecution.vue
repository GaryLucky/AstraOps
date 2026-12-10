<script setup lang="ts">
import { computed } from 'vue'
import TurnActivity from './TurnActivity.vue'
import type { ActivityEvent, TodoItem } from './api'

const props = defineProps<{
  events?: ActivityEvent[]
  plan?: TodoItem[]
  latest?: boolean
  running?: boolean
  waiting?: string
}>()

const done = computed(() => props.plan?.filter(({ status }) => status === 'completed').length ?? 0)
const labels: Record<TodoItem['status'], string> = {
  pending: '待办',
  in_progress: '进行中',
  completed: '已完成',
}
</script>

<template>
  <section class="turn-execution" aria-label="执行详情">
    <details v-if="plan?.length" class="turn-plan" :open="latest">
      <summary class="plan-header">
        <span class="plan-title">执行计划</span>
        <span class="plan-count" role="status">{{ done }} / {{ plan.length }} 已完成</span>
      </summary>
      <div class="plan-body">
        <progress
          class="plan-progress"
          aria-label="计划完成度"
          :value="done"
          :max="plan.length"
        ></progress>
        <ol class="plan-items" aria-label="计划步骤">
          <li v-for="(item, index) in plan" :key="index" :class="item.status">
            <span class="plan-status-icon" aria-hidden="true">{{ item.status === 'completed' ? '✓' : '' }}</span>
            <span class="plan-content">{{ item.content }}</span>
            <span class="plan-status">{{ labels[item.status] }}</span>
          </li>
        </ol>
      </div>
    </details>
    <TurnActivity
      v-if="events || running"
      :events="events ?? []"
      :running="running"
      :waiting="waiting"
    />
  </section>
</template>
