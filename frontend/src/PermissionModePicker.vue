<script lang="ts">
import type { PermissionMode } from './api'

export interface ModeOption {
  value: PermissionMode
  shortLabel: string
  title: string
  badge: string
  badgeKind: 'low' | 'recommended' | 'ai' | 'autonomy'
  description: string
}

export const PERMISSION_MODE_OPTIONS: readonly ModeOption[] = [
  {
    value: 'read_only',
    shortLabel: 'Read Only · 只读',
    title: 'Read Only（只读模式）',
    badge: '低风险',
    badgeKind: 'low',
    description: '允许分析代码、读取文件，修改文件需要额外授权。',
  },
  {
    value: 'auto',
    shortLabel: 'Auto · 默认',
    title: 'Auto / Default（默认模式）',
    badge: '推荐',
    badgeKind: 'recommended',
    description: '自主读取、修改工作区代码。',
  },
  {
    value: 'auto_review',
    shortLabel: 'Auto Review · 自动审批',
    title: 'Auto Review（自动审批模式）',
    badge: 'AI 审查',
    badgeKind: 'ai',
    description: '将需要审批的操作交给独立的审查 Agent 判断，高风险或存疑项仍转交人工确认。',
  },
  {
    value: 'ai_full',
    shortLabel: 'AI Full · 全权 AI',
    title: 'AI Full（全权 AI 审批模式）',
    badge: 'AI 闭环',
    badgeKind: 'autonomy',
    description: '完全交由 AI 判断：安全命令直接执行，不可执行则自动拒绝并给出替代方案，供 Agent 修正后再交 AI 审批。',
  },
]
</script>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps<{
  mode: PermissionMode
  disabled?: boolean
}>()
const emit = defineEmits<{
  change: [mode: PermissionMode]
}>()

const open = ref(false)
const root = ref<HTMLElement>()
const activeOption = computed(
  () => PERMISSION_MODE_OPTIONS.find((item) => item.value === props.mode) ?? PERMISSION_MODE_OPTIONS[1],
)

function toggle() {
  if (props.disabled) return
  open.value = !open.value
}

function selectMode(value: PermissionMode) {
  open.value = false
  if (value !== props.mode) {
    emit('change', value)
  }
}

function onDocumentPointerDown(event: MouseEvent) {
  if (!open.value) return
  const target = event.target as Node | null
  if (target && root.value && !root.value.contains(target)) {
    open.value = false
  }
}

function onKeyDown(event: KeyboardEvent) {
  if (open.value && event.key === 'Escape') {
    event.preventDefault()
    open.value = false
  }
}

onMounted(() => {
  document.addEventListener('mousedown', onDocumentPointerDown)
  document.addEventListener('keydown', onKeyDown)
})
onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocumentPointerDown)
  document.removeEventListener('keydown', onKeyDown)
})
</script>

<template>
  <div ref="root" class="mode-picker">
    <button
      type="button"
      class="mode-trigger"
      :class="'mode-' + activeOption.badgeKind"
      :disabled="disabled"
      :aria-expanded="open"
      aria-haspopup="menu"
      :title="activeOption.title + '：' + activeOption.description"
      @click="toggle"
    >
      <span class="mode-dot" aria-hidden="true"></span>
      <span>{{ activeOption.shortLabel }}</span>
      <span class="mode-caret" aria-hidden="true">▾</span>
    </button>

    <div v-if="open" class="mode-popover" role="menu" aria-label="选择会话权限模式">
      <div class="mode-popover-header">权限模式</div>
      <button
        v-for="item in PERMISSION_MODE_OPTIONS"
        :key="item.value"
        type="button"
        role="menuitemradio"
        class="mode-option"
        :class="{ active: item.value === mode }"
        :aria-checked="item.value === mode"
        @click="selectMode(item.value)"
      >
        <div class="mode-option-top">
          <strong>{{ item.title }}</strong>
          <span class="mode-badge" :class="'badge-' + item.badgeKind">{{ item.badge }}</span>
        </div>
        <p>{{ item.description }}</p>
      </button>
    </div>
  </div>
</template>
