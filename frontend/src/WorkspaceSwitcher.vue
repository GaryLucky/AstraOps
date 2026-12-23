<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import type { WorkspaceItem } from './api'

const props = defineProps<{
  workspaces: WorkspaceItem[]
  activeId: string
  fallbackName?: string
  disabled?: boolean
}>()

const emit = defineEmits<{
  select: [workspaceId: string]
  openBind: []
  openCron: []
  rename: [workspaceId: string, name: string]
  unbind: [workspaceId: string]
  refreshList: []
}>()

const open = ref(false)
const rootEl = ref<HTMLElement>()
const editingId = ref<string | null>(null)
const editDraft = ref('')
const confirmUnbindId = ref<string | null>(null)
let editInputEl: HTMLInputElement | null = null

function setEditInput(el: unknown) {
  editInputEl = el instanceof HTMLInputElement ? el : null
}

function toggleMenu() {
  if (props.disabled) return
  open.value = !open.value
  editingId.value = null
  confirmUnbindId.value = null
  if (open.value) {
    emit('refreshList')
  }
}

function closeMenu() {
  open.value = false
  editingId.value = null
  confirmUnbindId.value = null
}

function handleDocMouseDown(event: MouseEvent) {
  if (!open.value || !rootEl.value) return
  if (event.target instanceof Node && !rootEl.value.contains(event.target)) {
    closeMenu()
  }
}

function handleDocKeyDown(event: KeyboardEvent) {
  if (open.value && event.key === 'Escape' && !editingId.value) {
    closeMenu()
  }
}

onMounted(() => {
  document.addEventListener('mousedown', handleDocMouseDown)
  document.addEventListener('keydown', handleDocKeyDown)
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', handleDocMouseDown)
  document.removeEventListener('keydown', handleDocKeyDown)
})

function chooseWorkspace(item: WorkspaceItem) {
  if (editingId.value === item.id) return
  if (item.id !== props.activeId) {
    emit('select', item.id)
  }
  closeMenu()
}

async function beginRename(item: WorkspaceItem) {
  confirmUnbindId.value = null
  editingId.value = item.id
  editDraft.value = item.name
  await nextTick()
  editInputEl?.focus()
  editInputEl?.select()
}

function commitRename(item: WorkspaceItem) {
  const clean = editDraft.value.trim()
  editingId.value = null
  if (clean && clean !== item.name) {
    emit('rename', item.id, clean)
  }
}

function triggerUnbind(item: WorkspaceItem) {
  if (item.is_default) return
  if (confirmUnbindId.value !== item.id) {
    confirmUnbindId.value = item.id
    return
  }
  confirmUnbindId.value = null
  emit('unbind', item.id)
}

function openBindDialog() {
  closeMenu()
  emit('openBind')
}

function openCronPanel() {
  closeMenu()
  emit('openCron')
}
</script>

<template>
  <div ref="rootEl" class="ws-switcher">
    <button
      class="ws-trigger"
      type="button"
      :disabled="disabled"
      aria-haspopup="dialog"
      :aria-expanded="open"
      :title="workspaces.find((w) => w.id === activeId)?.path || '切换或绑定本地工作区'"
      @click="toggleMenu"
    >
      <span class="ws-trigger-label">工作区</span>
      <span class="ws-trigger-sep" aria-hidden="true">/</span>
      <strong class="ws-trigger-name">{{ workspaces.find((w) => w.id === activeId)?.name || fallbackName || '本地' }}</strong>
      <span v-if="(workspaces.find((w) => w.id === activeId)?.scheduled_jobs ?? 0) > 0" class="ws-cron-pill" title="当前工作区活动定时任务">
        ⏱ {{ workspaces.find((w) => w.id === activeId)?.scheduled_jobs }}
      </span>
      <span class="ws-caret" aria-hidden="true">▾</span>
    </button>

    <div v-if="open" class="ws-popover" role="dialog" aria-label="工作区切换与管理">
      <header class="ws-popover-head">
        <div>
          <strong>已绑定工作区</strong>
          <small>各工作区会话、记忆、Skills 与定时任务完全隔离</small>
        </div>
        <span class="ws-count-badge">{{ workspaces.length }}</span>
      </header>

      <div class="ws-list">
        <div
          v-for="item in workspaces"
          :key="item.id"
          class="ws-item"
          :class="{ active: item.id === activeId, missing: !item.exists && !item.is_default }"
        >
          <div class="ws-item-main" @click="chooseWorkspace(item)">
            <div class="ws-item-top">
              <template v-if="editingId === item.id">
                <input
                  :ref="setEditInput"
                  v-model="editDraft"
                  class="ws-rename-input"
                  type="text"
                  maxlength="80"
                  @click.stop
                  @keydown.enter.prevent="commitRename(item)"
                  @keydown.esc.prevent="editingId = null"
                  @blur="commitRename(item)"
                />
              </template>
              <template v-else>
                <span class="ws-active-dot" :class="{ on: item.id === activeId }" aria-hidden="true"></span>
                <strong class="ws-item-name">{{ item.name }}</strong>
                <span v-if="item.is_default" class="ws-tag default">默认</span>
                <span v-if="item.busy" class="ws-tag busy">运行中</span>
                <span v-if="!item.exists && !item.is_default" class="ws-tag warn">目录不存在</span>
                <span v-if="item.scheduled_jobs > 0" class="ws-tag cron">⏱ {{ item.scheduled_jobs }}</span>
              </template>
            </div>
            <code class="ws-item-path">{{ item.path }}</code>
          </div>

          <div class="ws-item-actions">
            <button
              class="icon-button ws-mini-btn"
              type="button"
              title="修改显示名称"
              @click.stop="beginRename(item)"
            >✎</button>
            <button
              v-if="!item.is_default"
              class="icon-button ws-mini-btn"
              :class="{ 'danger-outline': confirmUnbindId === item.id }"
              type="button"
              :disabled="item.busy"
              :title="item.busy ? '任务执行中，暂不可解绑' : '解除绑定（不删除磁盘文件）'"
              @click.stop="triggerUnbind(item)"
            >{{ confirmUnbindId === item.id ? '确认解绑' : '解绑' }}</button>
          </div>
        </div>
      </div>

      <footer class="ws-popover-foot">
        <button class="ws-foot-secondary" type="button" @click="openCronPanel">
          ⏱ 当前工作区定时任务
        </button>
        <button class="accent ws-foot-primary" type="button" @click="openBindDialog">
          ＋ 绑定新工作区…
        </button>
      </footer>
    </div>
  </div>
</template>
