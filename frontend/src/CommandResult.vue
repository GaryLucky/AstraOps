<script setup lang="ts">
import type { CommandCard, CommandSpec, SkillSummary } from './api'
import { SKILL_SOURCE_LABELS, skillStatus } from './useSkills'
import ChatMessage from './ChatMessage.vue'
import WeixinPair from './WeixinPair.vue'
import GoalCard from './GoalCard.vue'
import MermaidGraph from './MermaidGraph.vue'
import TurnActivity from './TurnActivity.vue'
import { statuses } from './useStudio'

defineProps<{ card: CommandCard; commands: CommandSpec[]; busy: boolean; liveWeixin: boolean }>()
defineEmits<{ fill: [text: string]; run: [text: string]; open: [threadId: string]; manageSkill: [item: SkillSummary]; manageCron: [] }>()
</script>

<template>
  <ChatMessage :message="{ role: 'user', content: card.prompt }" />
  <section class="command-card" :aria-label="card.summary">
    <header><strong>{{ card.summary }}</strong><span v-if="card.status">{{ statuses[card.status] ?? card.status }}</span></header>
    <template v-if="card.status">
      <dl class="command-stats">
        <div><dt>当前模型</dt><dd>{{ card.model_id }}</dd></div>
        <div><dt>消息</dt><dd>{{ card.message_count }}</dd></div>
        <div><dt>执行轮次</dt><dd>{{ card.turns }}</dd></div>
        <div><dt>Tokens</dt><dd>{{ card.tokens.toLocaleString() }}</dd></div>
        <div><dt>定时任务</dt><dd>{{ card.scheduled_jobs }}</dd></div>
      </dl>
      <div class="command-actions">
        <button v-for="(text, action) in { 查看目标: '/goal', 调用记录: '/trace', 刷新状态: '/status' }"
          :key="text" type="button" :disabled="busy" @click="$emit('run', text)">{{ action }}</button>
        <button type="button" @click="$emit('manageCron')">定时任务 ({{ card.scheduled_jobs }})</button>
      </div>
    </template>
    <GoalCard v-if="card.goal" :events="card.goal.events" :status="card.status ?? undefined" />
    <TurnActivity v-if="card.events.length" :events="card.events" title="调用过程" />
    <div v-if="card.name === 'help'" class="command-list">
      <button v-for="spec in commands" :key="spec.name" type="button" :disabled="busy"
        @click="$emit('fill', '/' + spec.name + (spec.usage ? ' ' : ''))">
        <span><code>/{{ spec.name }}</code> {{ spec.usage }}
          <small v-if="spec.aliases.length">（别名 {{ spec.aliases.map(alias => '/' + alias).join('、') }}）</small>
        </span>
        <span>{{ spec.description }}</span>
      </button>
    </div>
    <template v-if="card.name === 'weixin'">
      <WeixinPair v-if="liveWeixin" @open="$emit('open', $event)" />
      <div v-else class="command-actions">
        <button type="button" :disabled="busy" @click="$emit('run', '/weixin')">打开微信绑定</button>
      </div>
    </template>
    <template v-if="card.name === 'skill'">
      <div v-if="card.skills.length" class="command-list skill-command">
        <button v-for="item in card.skills" :key="item.source + ':' + item.name" type="button"
          title="打开技能设置" @click="$emit('manageSkill', item)">
          <span><strong>{{ item.name }}</strong> · {{ SKILL_SOURCE_LABELS[item.source] }}</span>
          <span class="skill-state-badge" :class="{ active: item.effective, shadowed: item.enabled && !item.effective }">
            {{ skillStatus(item) }}
          </span>
          <span class="skill-description">{{ item.description }}</span>
        </button>
      </div>
      <div class="command-actions">
        <button type="button" :disabled="busy" @click="$emit('run', '/skill')">重新查看列表</button>
      </div>
    </template>
    <div v-if="card.sessions.length" class="command-list">
      <button v-for="session in card.sessions" :key="session.thread_id" type="button" :disabled="busy"
        @click="$emit('open', session.thread_id)">
        <span>{{ session.title }}</span><code>{{ session.thread_id }}</code>
      </button>
    </div>
    <div v-if="card.history.length" class="command-list">
      <p v-for="(message, index) in card.history" :key="index">
        <strong>{{ message.role === 'user' ? '你' : 'AstraOps' }}</strong> {{ message.content }}
      </p>
    </div>
    <MermaidGraph v-if="card.name === 'graph' && card.mermaid" :source="card.mermaid" />
    <div v-else-if="card.name === 'graph'" class="command-list">
      <button type="button" :disabled="busy" @click="$emit('run', '/graph')">旧版记录 · 查看当前运行图</button>
      <p v-for="(targets, node) in card.graph" :key="node">
        <code>{{ node }}</code> → {{ targets.join(' · ') || '结束' }}
      </p>
    </div>
  </section>
</template>
