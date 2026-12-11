<script setup lang="ts">
import { computed } from 'vue'
import type { GoalEvent } from './api'

const props = defineProps<{ events: GoalEvent[]; actionable?: boolean; status?: string }>()
defineEmits<{ command: [prompt: string] }>()
const latest = computed(() => props.events.at(-1)!)
const labels = {
  active: '执行中', achieved: '已达成', failed: '未达成', cleared: '已清除', replaced: '已替换', error: '核验出错',
}
const paused: Record<string, string> = {
  interrupted: '等待审批', defer: '等待后台任务', limit: '已暂停，可继续', error: '已暂停',
}
const elapsed = computed(() => {
  const seconds = latest.value.duration
  return seconds < 60 ? seconds + ' 秒' : Math.floor(seconds / 60) + ' 分 ' + seconds % 60 + ' 秒'
})
</script>

<template>
  <section v-if="events.length" class="goal-card" aria-label="执行目标">
    <header><strong>执行目标</strong>
      <span :class="latest.state">{{ latest.state === 'active' ? paused[status ?? ''] ?? labels.active : labels[latest.state] }}</span>
    </header>
    <p>{{ latest.condition }}</p>
    <div class="goal-metrics">
      <span>耗时 {{ elapsed }}</span><span>{{ latest.tokens.toLocaleString() }} Tokens</span>
      <span>核验 {{ latest.iterations }} 次</span>
    </div>
    <details v-if="events.length > 1" class="goal-checks">
      <summary>{{ latest.reason }}</summary>
      <ol>
        <li v-for="(event, i) in events" :key="i">
          <span>{{ event.state === 'active' && event.iterations ? '第 ' + event.iterations + ' 次 · 待补充' : labels[event.state] }}</span>
          {{ event.reason }}
        </li>
      </ol>
    </details>
    <div v-if="actionable && (latest.state === 'active' || latest.state === 'error')" class="command-actions">
      <button type="button" @click="$emit('command', '/continue')">继续执行</button>
      <button type="button" @click="$emit('command', '/goal clear')">清除目标</button>
    </div>
  </section>
</template>
