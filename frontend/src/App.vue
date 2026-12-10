<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import ChatMessage from './ChatMessage.vue'
import TurnActivity from './TurnActivity.vue'
import TurnExecution from './TurnExecution.vue'
import { useStudio } from './useStudio'

const {
  connection, health, busy, current, sessions, prompt, messages, notice, ready, approval, canCompose, sessionStatus,
  lastUserIndex, activeActivityIndex, activityPanels, planPanels, historyActivity,
  refresh, selectSession, createSession, send, decide,
} = useStudio()

const sidebarOpen = ref(false)
const conversation = ref<HTMLElement>()
const editor = ref<HTMLTextAreaElement>()
const connectionLabels = {
  connecting: '正在连接', ready: '本机已连接', setup: '等待配置', offline: '连接失败',
}
const examples = [
  { title: '概览工作区', hint: '了解目录和当前任务 →', prompt: '概览当前工作区，告诉我有哪些文件和任务。' },
  { title: '检查测试入口', hint: '整理可执行的验证步骤 →', prompt: '帮我梳理这个项目的测试入口，并列出验证步骤。' },
]

watch([messages, () => current.value?.thread_id, approval, activityPanels, planPanels], async ([rows, threadId], [previousRows, previousThread]) => {
  const panel = conversation.value
  if (!panel || !rows.length) return
  const nearBottom = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 80
  const last = rows.at(-1)
  if (threadId !== previousThread || nearBottom || (last?.role === 'user' && last !== previousRows.at(-1))) {
    await nextTick()
    panel.scrollTop = panel.scrollHeight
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

function useExample(text: string) {
  prompt.value = text
  editor.value?.focus()
}

function onPromptKey(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    void send()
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
        <button
          v-for="row in sessions"
          :key="row.thread_id"
          type="button"
          :title="row.title"
          :disabled="busy"
          :aria-current="row.thread_id === current?.thread_id ? 'true' : undefined"
          @click="openSession(row.thread_id)"
        >{{ row.title }}</button>
      </nav>
      <a class="offline" href="/legacy/index.html">↗ 本地文件控制台</a>
    </aside>
    <main class="workbench">
      <header class="topbar">
        <button
          class="icon-button sidebar-toggle"
          type="button"
          aria-label="切换会话导航"
          aria-controls="sidebar"
          :aria-expanded="sidebarOpen"
          @click="sidebarOpen = !sidebarOpen"
        >☰</button>
        <div class="breadcrumbs"><span>工作区</span><span aria-hidden="true">/</span><strong>{{ health?.workspace || '本地' }}</strong></div>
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
        <div v-if="!messages.length && !approval && !historyActivity.length && !activityPanels.size" class="empty">
          <span class="empty-mark" aria-hidden="true">✦</span>
          <h1>今天要处理什么？</h1>
          <p>在当前工作区提问、排查问题或设置一个可验证的目标。</p>
          <div class="examples" aria-label="示例提示词">
            <button v-for="example in examples" :key="example.title" type="button" :disabled="!canCompose" @click="useExample(example.prompt)">
              <strong>{{ example.title }}</strong><span>{{ example.hint }}</span>
            </button>
          </div>
        </div>
        <div v-else class="messages">
          <TurnActivity
            v-if="historyActivity.length"
            :key="current?.thread_id + ':history'"
            title="历史调用过程"
            :events="historyActivity"
          />
          <template v-for="(message, index) in messages" :key="(current?.thread_id ?? '') + ':' + index">
            <ChatMessage :message="message" />
            <TurnExecution
              v-if="activityPanels.has(index) || planPanels.get(index)?.length"
              :events="activityPanels.get(index)"
              :plan="planPanels.get(index)"
              :latest="index === lastUserIndex"
              :running="activeActivityIndex === index"
              :waiting="index === lastUserIndex && (approval || current?.status === 'defer') ? sessionStatus : undefined"
            />
          </template>
          <TurnExecution
            v-if="activityPanels.has(-1)"
            :events="activityPanels.get(-1)"
            :plan="planPanels.get(-1)"
            latest
            running
          />
        </div>
      </section>
      <div class="input-area">
        <section v-if="approval" class="approval" aria-labelledby="approval-title">
          <div class="approval-head">
            <h2 id="approval-title">审批 {{ approval.tool }}</h2>
            <span class="approval-reason">{{ approval.reason }}</span>
          </div>
          <div v-if="approval.intent" class="approval-intent">
            <span class="approval-intent-label">模型意图</span>
            <p>{{ approval.intent }}</p>
          </div>
          <pre>{{ JSON.stringify(approval.args, null, 2) }}</pre>
          <div class="actions">
            <button type="button" :disabled="busy" @click="decide(false)">拒绝</button>
            <button type="button" class="accent" :disabled="busy" @click="decide(true)">批准</button>
          </div>
        </section>
        <form class="composer" @submit.prevent="send">
          <label class="sr-only" for="prompt">消息</label>
          <textarea
            id="prompt"
            ref="editor"
            v-model="prompt"
            rows="3"
            maxlength="16000"
            placeholder="输入请求，或用 /goal 设置目标…"
            :disabled="!canCompose"
            @keydown="onPromptKey"
          ></textarea>
          <div class="composer-footer">
            <span>{{ health?.model_id || '—' }}</span>
            <button class="accent" type="submit" :disabled="!canCompose || !prompt.trim()">发送 <span aria-hidden="true">↑</span></button>
          </div>
        </form>
        <div class="shortcuts"><span>Enter 发送 · Shift + Enter 换行</span><span>{{ busy ? '正在处理…' : sessionStatus }}</span></div>
      </div>
    </main>
    <aside class="inspector" aria-label="会话详情">
      <h2>会话详情</h2>
      <dl>
        <div><dt>当前会话</dt><dd>{{ current?.title || '—' }}</dd></div>
        <div><dt>状态</dt><dd>{{ sessionStatus || '—' }}</dd></div>
        <div><dt>消息</dt><dd>{{ current?.message_count ?? '—' }}</dd></div>
        <div><dt>Tokens</dt><dd>{{ current?.tokens.toLocaleString() ?? '—' }}</dd></div>
        <div><dt>定时任务</dt><dd>{{ current ? (current.scheduled_jobs ?? 0) : '—' }}</dd></div>
        <div><dt>活动目标</dt><dd>{{ current?.goal || '—' }}</dd></div>
      </dl>
      <span class="version">v{{ health?.version || '0.1' }}</span>
    </aside>
  </div>
</template>
