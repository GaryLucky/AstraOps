<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import PermissionModePicker, { PERMISSION_MODE_OPTIONS } from './PermissionModePicker.vue'
import PermissionPanel from './PermissionPanel.vue'
import SettingsPanel from './SettingsPanel.vue'
import type { SettingsTab } from './SettingsPanel.vue'
import WorkspaceBindModal from './WorkspaceBindModal.vue'
import WorkspaceSwitcher from './WorkspaceSwitcher.vue'
import ChatMessage from './ChatMessage.vue'
import CommandResult from './CommandResult.vue'
import GoalCard from './GoalCard.vue'
import TurnActivity from './TurnActivity.vue'
import TurnExecution from './TurnExecution.vue'
import { useStudio } from './useStudio'
import { ApiError } from './api'
import type { SkillSummary } from './api'

const {
  connection, health, busy, current, sessions, prompt, notice, ready, approval, canCompose, sessionStatus,
  lastUserIndex, activeActivityIndex, activityPanels, planPanels, historyActivity,
  commands, timeline, weixinCardId, goalPanels, showTrace, commandError, waiting, canSend,
  permissionMode, modeChanging, setPermissionMode,
  renaming, renameSession,
  workspaces, activeWorkspaceId, activeWorkspace, switchingWorkspace,
  reloadWorkspaces, switchWorkspace, bindNewWorkspace, renameWorkspaceItem, unbindWorkspaceItem,
  refresh, selectSession, createSession, send, decide, permissionRevision,
} = useStudio()

const currentModeMeta = computed(
  () => PERMISSION_MODE_OPTIONS.find((item) => item.value === permissionMode.value) ?? PERMISSION_MODE_OPTIONS[1],
)

const permissions = ref<InstanceType<typeof PermissionPanel>>()
const bindModal = ref<InstanceType<typeof WorkspaceBindModal>>()
const counts = ref({ pending: 0, grants: 0 })
const sidebarOpen = ref(false)
const settingsOpen = ref(false)
const bindModalOpen = ref(false)
const initialSkill = ref<SkillSummary>()
const initialSettingsTab = ref<SettingsTab>()

function openSettings(skill?: SkillSummary, tab?: SettingsTab) {
  initialSkill.value = skill
  initialSettingsTab.value = tab ?? (skill ? 'skills' : undefined)
  settingsOpen.value = true
}

async function handleBindSubmit(path: string, name: string, createIfMissing: boolean) {
  try {
    const ok = await bindNewWorkspace(path, name, createIfMissing)
    if (ok) {
      bindModalOpen.value = false
    }
  } catch (err) {
    const msg = err instanceof ApiError ? err.message : '绑定工作区失败，请检查目录路径。'
    bindModal.value?.setSubmitting(false, msg)
  }
}

async function handleJumpSessionFromSettings(threadId: string) {
  settingsOpen.value = false
  await openSession(threadId)
}

function handleCronChanged() {
  void reloadWorkspaces()
  if (!busy.value && ready.value && current.value) {
    void selectSession(current.value.thread_id)
  }
}
const conversation = ref<HTMLElement>()
const editor = ref<HTMLTextAreaElement>()
const scrollbarWidth = ref(0)
let resizeObserver: ResizeObserver | undefined

function updateScrollbarWidth() {
  const panel = conversation.value
  scrollbarWidth.value = panel ? Math.max(0, panel.offsetWidth - panel.clientWidth) : 0
}

onMounted(() => {
  updateScrollbarWidth()
  if (typeof ResizeObserver !== 'undefined' && conversation.value) {
    resizeObserver = new ResizeObserver(updateScrollbarWidth)
    resizeObserver.observe(conversation.value)
  }
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
})
const connectionLabels = {
  connecting: '正在连接', ready: '本机已连接', setup: '等待配置', offline: '连接失败',
}
const examples = [
  { title: '概览工作区', hint: '了解目录和当前任务 →', prompt: '概览当前工作区，告诉我有哪些文件和任务。' },
  { title: '检查测试入口', hint: '整理可执行的验证步骤 →', prompt: '帮我梳理这个项目的测试入口，并列出验证步骤。' },
]

watch([timeline, () => current.value?.thread_id, approval, activityPanels, planPanels, goalPanels], async ([rows, threadId], [previousRows, previousThread]) => {
  const panel = conversation.value
  if (!panel || !rows.length) return
  const nearBottom = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 80
  const last = rows.at(-1)
  const previous = previousRows.at(-1)
  const submitted = last?.kind === 'message' && last.message.role === 'user' &&
    (previous?.kind !== 'message' || previous.message !== last.message)
  const received = last?.kind === 'command' && (previous?.kind !== 'command' || previous.id !== last.id)
  if (threadId !== previousThread || nearBottom || submitted || received) {
    await nextTick()
    updateScrollbarWidth()
    panel.scrollTop = panel.scrollHeight
  } else {
    await nextTick()
    updateScrollbarWidth()
  }
})

async function newSession() {
  if (await createSession()) {
    sidebarOpen.value = false
    await nextTick()
    editor.value?.focus()
  }
}

async function openSession(threadId: string) {
  if (await selectSession(threadId)) sidebarOpen.value = false
}

const renamingId = ref<string | null>(null)
const renamingLocation = ref<'sidebar' | 'inspector'>('sidebar')
const renameDraft = ref('')
let renameInputEl: HTMLInputElement | null = null

function setRenameInput(el: unknown) {
  renameInputEl = el instanceof HTMLInputElement ? el : null
}

async function startRename(threadId: string, title: string, location: 'sidebar' | 'inspector' = 'sidebar') {
  if (!ready.value || renaming.value) return
  renamingId.value = threadId
  renamingLocation.value = location
  renameDraft.value = title
  await nextTick()
  renameInputEl?.focus()
  renameInputEl?.select()
}

function cancelRename() {
  renamingId.value = null
  renameDraft.value = ''
}

async function commitRename() {
  const targetId = renamingId.value
  if (!targetId || renaming.value) return
  const draft = renameDraft.value
  if (!draft.trim()) {
    cancelRename()
    return
  }
  if (await renameSession(targetId, draft)) {
    cancelRename()
  } else {
    await nextTick()
    renameInputEl?.focus()
  }
}

function onRenameKey(event: KeyboardEvent) {
  if (event.isComposing) return
  if (event.key === 'Enter') {
    event.preventDefault()
    void commitRename()
  } else if (event.key === 'Escape') {
    event.preventDefault()
    cancelRename()
  }
}

function useExample(text: string) {
  commandError.value = ''
  prompt.value = text
  menuHidden.value = true
  editor.value?.focus()
}

async function submitPrompt() {
  await send()
  await nextTick()
  editor.value?.focus()
}

const menuHidden = ref(false)
const selected = ref(0)
const menu = ref<HTMLElement>()
const options = computed(() => {
  const input = prompt.value.trimStart().toLowerCase()
  if (menuHidden.value || commandError.value || !/^\/[^\s]*$/.test(input)) return []
  const prefix = input.slice(1)
  return commands.value.flatMap(spec => {
    const name = [spec.name, ...spec.aliases].find(candidate => candidate.startsWith(prefix))
    return name ? [{ ...spec, name }] : []
  })
})
const hint = computed(() => {
  const input = prompt.value.trimStart().toLowerCase()
  const name = input.split(/\s/)[0].slice(1)
  return input.startsWith('/') && /\s/.test(input)
    ? commands.value.find(spec => spec.name === name || spec.aliases.includes(name)) : undefined
})

function onInput() {
  commandError.value = ''
  menuHidden.value = false
  selected.value = 0
}

function complete(index: number) {
  const option = options.value[index]
  if (option) useExample('/' + option.name + (option.usage ? ' ' : ''))
}

function onPromptKey(event: KeyboardEvent) {
  if (event.isComposing || event.shiftKey) return
  const count = options.value.length
  if (count) {
    if (event.key === 'Escape') {
      event.preventDefault()
      menuHidden.value = true
      return
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      selected.value = (selected.value + (event.key === 'ArrowDown' ? 1 : -1) + count) % count
      menu.value?.children[selected.value]?.scrollIntoView({ block: 'nearest' })
      return
    }
    if (event.key === 'Tab' || (event.key === 'Enter' &&
      prompt.value.trim().toLowerCase() !== '/' + options.value[selected.value]?.name)) {
      event.preventDefault()
      complete(selected.value)
      return
    }
  }
  if (event.key === 'Enter') {
    event.preventDefault()
    void submitPrompt()
  }
}
</script>

<template>
  <div class="shell" :class="{ 'show-sidebar': sidebarOpen }">
    <aside id="sidebar" class="sidebar" aria-label="会话导航">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true">✦</span>
        <span><strong>AstraOps</strong><small>工作台</small></span>
      </div>
      <button class="new-session" type="button" :disabled="!ready || busy" @click="newSession">
        <span aria-hidden="true">＋</span> 新建会话
      </button>
      <div class="rail-heading">
        <h2>会话</h2>
        <button class="icon-button" type="button" title="刷新会话" aria-label="刷新会话" :disabled="busy" @click="refresh">↻</button>
      </div>
      <nav class="sessions" aria-label="已保存会话">
        <p v-if="!sessions.length" class="placeholder">{{ ready ? '暂无保存的会话' : '连接后可查看会话' }}</p>
        <div
          v-for="row in sessions"
          :key="row.thread_id"
          class="session-row"
          :class="{
            active: row.thread_id === current?.thread_id,
            editing: renamingId === row.thread_id && renamingLocation === 'sidebar',
          }"
        >
          <input
            v-if="renamingId === row.thread_id && renamingLocation === 'sidebar'"
            :ref="setRenameInput"
            v-model="renameDraft"
            class="session-rename-input"
            type="text"
            maxlength="80"
            aria-label="会话名称"
            :disabled="renaming"
            @keydown="onRenameKey"
            @blur="commitRename"
          />
          <template v-else>
            <button
              class="session-select"
              type="button"
              :title="row.title + '（双击重命名）'"
              :disabled="busy"
              :aria-current="row.thread_id === current?.thread_id ? 'true' : undefined"
              @click="openSession(row.thread_id)"
              @dblclick.stop="startRename(row.thread_id, row.title, 'sidebar')"
            >{{ row.title }}</button>
            <button
              class="session-edit"
              type="button"
              title="重命名会话"
              :aria-label="'重命名 ' + row.title"
              :disabled="!ready || renaming"
              @click.stop="startRename(row.thread_id, row.title, 'sidebar')"
            >✎</button>
          </template>
        </div>
      </nav>
      <button
        class="settings-entry"
        type="button"
        :disabled="connection === 'connecting' || connection === 'offline'"
        @click="openSettings()"
      >
        <span aria-hidden="true">⚙</span> 设置 · 技能与模型
      </button>
    </aside>
    <main class="workbench" :style="{ '--scrollbar-w': scrollbarWidth + 'px' }">
      <header class="topbar">
        <button
          class="icon-button sidebar-toggle"
          type="button"
          aria-label="切换会话导航"
          aria-controls="sidebar"
          :aria-expanded="sidebarOpen"
          @click="sidebarOpen = !sidebarOpen"
        >☰</button>
        <WorkspaceSwitcher
          :workspaces="workspaces"
          :active-id="activeWorkspaceId"
          :fallback-name="health?.workspace"
          :disabled="connection === 'connecting' || connection === 'offline' || busy || switchingWorkspace"
          @select="switchWorkspace"
          @open-bind="bindModalOpen = true"
          @open-cron="openSettings(undefined, 'cron')"
          @rename="renameWorkspaceItem"
          @unbind="unbindWorkspaceItem"
          @refresh-list="reloadWorkspaces"
        />
        <div class="connection">
          <i :class="{ ready, unavailable: connection === 'setup' || connection === 'offline' }" aria-hidden="true"></i>
          <span>{{ connectionLabels[connection] }}</span>
        </div>
        <a href="/docs" class="docs">接口文档 ↗</a>
      </header>
      <div v-if="notice?.message" class="notice" :class="{ error: notice.error }" role="status" aria-live="polite">
        {{ notice.message }}
      </div>
      <section ref="conversation" class="conversation" aria-label="对话">
        <div v-if="!timeline.length && !approval && !historyActivity.length && !activityPanels.size" class="empty">
          <span class="empty-mark" aria-hidden="true">✦</span>
          <h1>今天要处理什么？</h1>
          <p>
            当前工作区：<strong>{{ activeWorkspace?.name || health?.workspace || '本地' }}</strong>
            <code v-if="activeWorkspace?.path || health?.workspace_path" class="empty-ws-path">
              {{ activeWorkspace?.path || health?.workspace_path }}
            </code>
          </p>
          <div class="examples" aria-label="示例提示词">
            <button v-for="example in examples" :key="example.title" type="button" :disabled="!canCompose" @click="useExample(example.prompt)">
              <strong>{{ example.title }}</strong><span>{{ example.hint }}</span>
            </button>
          </div>
        </div>
        <div v-else class="messages">
          <TurnActivity
            v-if="showTrace && historyActivity.length"
            :key="current?.thread_id + ':history'"
            title="历史调用过程"
            :events="historyActivity"
          />
          <template v-for="row in timeline" :key="(current?.thread_id ?? '') + ':' + (row.kind === 'message' ? row.index : 'c' + row.id)">
            <CommandResult v-if="row.kind === 'command'" :card="row.card" :live-weixin="weixinCardId === row.id" :commands="commands" :busy="busy"
              @fill="useExample" @run="send" @open="openSession" @manage-skill="openSettings" @manage-cron="openSettings(undefined, 'cron')" />
            <template v-else>
              <ChatMessage :message="row.message" />
              <GoalCard v-if="goalPanels.has(row.index)" :events="goalPanels.get(row.index)!"
                :status="busy ? 'running' : current?.status" :actionable="!busy && !waiting && !!current?.goal"
                @command="send" />
              <TurnExecution
                v-if="(showTrace && activityPanels.has(row.index)) || planPanels.get(row.index)?.length"
                :events="showTrace ? activityPanels.get(row.index) : undefined"
                :plan="planPanels.get(row.index)"
                :latest="row.index === lastUserIndex"
                :running="showTrace && activeActivityIndex === row.index"
                :waiting="row.index === lastUserIndex && waiting ? sessionStatus : undefined"
              />
            </template>
          </template>
          <TurnExecution
            v-if="showTrace && activityPanels.has(-1)"
            :events="activityPanels.get(-1)"
            :plan="planPanels.get(-1)"
            latest
            running
          />
        </div>
      </section>
      <div class="input-area">
        <div class="input-column">
        <PermissionPanel v-if="current" :key="current.thread_id" ref="permissions"
          :thread="current.thread_id" :main="approval" :busy="busy" :revision="permissionRevision"
          :active="!!current.team_sync || current.status === 'defer' || !!current.scheduled_jobs"
          @main-decision="decide" @counts="(pending, grants) => counts = { pending, grants }" />
        <p v-if="commandError" class="command-error" role="alert">{{ commandError }}</p>
        <p v-else-if="hint" class="command-hint">/{{ hint.name }} {{ hint.usage }} · {{ hint.description }}</p>
        <div class="composer-wrap">
          <div v-if="options.length" class="command-menu">
            <header>可用命令 <span>↑ ↓ 选择 · Tab 补全 · Esc 收起</span></header>
            <div id="commands" ref="menu" role="listbox" aria-label="命令建议" class="command-list">
              <button v-for="(option, index) in options" :id="'command-' + index" :key="option.name"
                type="button" tabindex="-1" role="option" :aria-selected="index === selected"
                @mousedown.prevent @click="complete(index)">
                <span><code>/{{ option.name }}</code> {{ option.usage }}</span>
                <span>{{ option.description }}</span>
              </button>
            </div>
          </div>
        <form class="composer" @submit.prevent="submitPrompt">
          <label class="sr-only" for="prompt">消息</label>
          <textarea
            id="prompt"
            ref="editor"
            v-model="prompt"
            rows="3"
            maxlength="16000"
            :placeholder="waiting ? '等待处理，仍可用 /status 查询状态…' : '输入请求，或按 / 查看命令…'"
            :aria-controls="options.length ? 'commands' : undefined"
            :aria-activedescendant="options.length ? 'command-' + selected : undefined"
            @input="onInput"
            @blur="menuHidden = true"
            :disabled="!canCompose"
            @keydown="onPromptKey"
          ></textarea>
          <div class="composer-footer">
            <div class="composer-meta">
              <PermissionModePicker :mode="permissionMode" :disabled="!ready || modeChanging" @change="setPermissionMode" />
              <span class="composer-model">{{ health?.model_id || '—' }}</span>
            </div>
            <button class="accent" type="submit" :disabled="!canSend">发送 <span aria-hidden="true">↑</span></button>
          </div>
        </form>
        </div>
        <div class="shortcuts"><span>Enter 发送 · Shift + Enter 换行</span><span>{{ busy ? '正在处理…' : sessionStatus }}</span></div>
        </div>
      </div>
    </main>
    <aside class="inspector" aria-label="会话详情">
      <h2>会话详情</h2>
      <dl>
        <div>
          <dt>当前会话</dt>
          <dd class="inspector-title-row">
            <input
              v-if="current && renamingId === current.thread_id && renamingLocation === 'inspector'"
              :ref="setRenameInput"
              v-model="renameDraft"
              class="session-rename-input"
              type="text"
              maxlength="80"
              aria-label="重命名当前会话"
              :disabled="renaming"
              @keydown="onRenameKey"
              @blur="commitRename"
            />
            <template v-else>
              <span class="inspector-title">{{ current?.title || '—' }}</span>
              <button
                v-if="current"
                class="inspector-rename-btn"
                type="button"
                title="重命名当前会话"
                aria-label="重命名当前会话"
                :disabled="!ready || renaming"
                @click="startRename(current.thread_id, current.title, 'inspector')"
              >✎ 重命名</button>
            </template>
          </dd>
        </div>
        <div v-if="current"><dt>会话 ID</dt><dd>{{ current.thread_id }}</dd></div>
        <div><dt>状态</dt><dd>{{ sessionStatus || '—' }}</dd></div>
        <div><dt>消息</dt><dd>{{ current?.message_count ?? '—' }}</dd></div>
        <div><dt>Tokens</dt><dd>{{ current?.tokens.toLocaleString() ?? '—' }}</dd></div>
        <div><dt>权限模式</dt><dd>{{ currentModeMeta.title }}</dd></div>
        <div><dt>工作区</dt><dd :title="activeWorkspace?.path || health?.workspace_path">{{ activeWorkspace?.name || health?.workspace || '—' }}</dd></div>
        <div v-if="current"><dt>权限管理</dt><dd class="command-actions">
          <button type="button" @click="permissions?.toggle()">待审批 {{ counts.pending }} · 授权 {{ counts.grants }}</button>
        </dd></div>
        <div><dt>定时任务</dt><dd class="command-actions">
          <button
            type="button"
            :disabled="connection === 'connecting' || connection === 'offline'"
            @click="openSettings(undefined, 'cron')"
          >当前 {{ current ? (current.scheduled_jobs ?? 0) : 0 }} · 查看工作区</button>
        </dd></div>
        <div><dt>活动目标</dt><dd>{{ current?.goal || '—' }}</dd></div>
      </dl>
      <span class="version">v{{ health?.version || '0.1' }}</span>
    </aside>
    <SettingsPanel
      v-if="settingsOpen"
      :key="activeWorkspaceId + ':' + (initialSettingsTab || 'default')"
      :initial-skill="initialSkill"
      :initial-tab="initialSettingsTab"
      :current-thread-id="current?.thread_id"
      :workspace-name="activeWorkspace?.name || health?.workspace"
      :setup="connection === 'setup'"
      @model-saved="refresh"
      @open-session="handleJumpSessionFromSettings"
      @cron-changed="handleCronChanged"
      @close="settingsOpen = false"
    />
    <WorkspaceBindModal
      v-if="bindModalOpen"
      ref="bindModal"
      @close="bindModalOpen = false"
      @bind="handleBindSubmit"
    />
  </div>
</template>
