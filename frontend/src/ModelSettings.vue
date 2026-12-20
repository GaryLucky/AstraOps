<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { api, ApiError, type ModelInput, type ModelProvider, type ModelSettings } from './api'

const emit = defineEmits<{ close: []; saved: [] }>()
const providers = {
  anthropic: { label: 'Claude', protocol: 'Anthropic Messages', base: 'https://api.anthropic.com', example: 'claude-…' },
  openai: { label: 'OpenAI', protocol: 'Chat Completions', base: 'https://api.openai.com/v1', example: 'gpt-…' },
  deepseek: { label: 'DeepSeek', protocol: 'DeepSeek Chat', base: 'https://api.deepseek.com', example: 'deepseek-chat' },
}
const settings = ref<ModelSettings>()
const form = ref<ModelInput>({ provider: 'openai', model_id: '', base_url: '', api_key: '', auth_mode: 'api_key' })
const pending = ref<'load' | 'save' | 'test' | null>(null)
const feedback = ref<{ text: string; error: boolean }>()
const active = computed(() => settings.value?.profiles.find(item => item.provider === settings.value?.active))
const selected = computed(() => providers[form.value.provider])
const canReuse = computed(() => settings.value?.profiles.some(item => item.provider === form.value.provider &&
  item.auth_mode === form.value.auth_mode && item.has_api_key &&
  item.base_url === (form.value.base_url.trim() || selected.value.base).replace(/\/+$/, '')))
const valid = computed(() => form.value.model_id.trim() && (form.value.api_key.trim() || canReuse.value))

watch(form, () => { feedback.value = undefined }, { deep: true, flush: 'sync' })

function choose(provider: ModelProvider) {
  const saved = settings.value?.profiles.find(item => item.provider === provider)
  form.value = {
    provider, model_id: saved?.model_id ?? '', base_url: saved?.base_url ?? providers[provider].base,
    api_key: '', auth_mode: saved?.auth_mode ?? 'api_key',
  }
}

async function perform(action: 'load' | 'test' | 'save') {
  if (pending.value) return
  pending.value = action
  feedback.value = undefined
  try {
    if (action === 'test') {
      await api.testModel(form.value)
      feedback.value = { text: '连接成功，已收到模型回复。', error: false }
      return
    }
    settings.value = action === 'load' ? await api.modelSettings() : await api.saveModel(form.value)
    choose(Object.hasOwn(providers, settings.value.active) ? settings.value.active : 'openai')
    if (action === 'save') {
      feedback.value = { text: '已保存，下一轮对话将使用此连接。', error: false }
      emit('saved')
    }
  } catch (error) {
    feedback.value = { text: error instanceof ApiError ? error.message : '无法更新模型连接。', error: true }
  } finally {
    pending.value = null
  }
}

onMounted(() => perform('load'))
</script>

<template>
  <section class="settings-content model-settings">
    <header class="settings-header">
      <div>
        <h2>模型与连接</h2>
        <p v-if="active?.has_api_key">当前使用 {{ providers[active.provider].label }} · {{ active.model_id }}</p>
        <p v-else>选择接口协议，为当前工作区配置模型。</p>
      </div>
      <button class="icon-button" type="button" aria-label="关闭设置" @click="emit('close')">✕</button>
    </header>
    <p v-if="pending === 'load'" role="status">正在读取模型配置…</p>
    <form v-if="settings" class="model-form" @submit.prevent="perform('save')">
      <fieldset :disabled="!!pending">
        <legend>接口协议</legend>
        <div class="model-providers">
          <button v-for="(provider, key) in providers" :key="key" type="button"
            :aria-pressed="form.provider === key" @click="form.provider !== key && choose(key)">
            <strong>{{ provider.label }}</strong>
            <small>{{ provider.protocol }}</small>
          </button>
        </div>
        <label class="skill-field">
          <span>模型 ID</span>
          <input v-model="form.model_id" :placeholder="selected.example" maxlength="256" spellcheck="false" required />
        </label>
        <label class="skill-field">
          <span>接口地址 · Base URL</span>
          <input v-model="form.base_url" type="url" :placeholder="selected.base" spellcheck="false" />
          <small>可填写兼容服务地址。{{ form.provider === 'anthropic' ? '请求路径为 /v1/messages。' : '请求路径在地址后追加 /chat/completions。' }}</small>
        </label>
        <label v-if="form.provider === 'anthropic'" class="skill-field">
          <span>认证方式</span>
          <select v-model="form.auth_mode">
            <option value="api_key">API Key · x-api-key</option>
            <option value="bearer">Bearer Token · Authorization</option>
          </select>
        </label>
        <label class="skill-field">
          <span>{{ form.auth_mode === 'bearer' ? 'Bearer Token' : 'API Key' }}</span>
          <input v-model="form.api_key" type="password" autocomplete="new-password"
            :placeholder="canReuse ? '已配置，留空沿用原密钥' : '输入此接口的密钥'" :required="!canReuse" />
          <small>新密钥保存在当前工作区的 .agent/model-connections.json 中。更换地址或认证方式后需重新输入。</small>
        </label>
      </fieldset>
      <div class="model-actions">
        <button class="icon-button" type="button" :disabled="!!pending || !valid" @click="perform('test')">
          {{ pending === 'test' ? '测试中…' : '测试连接' }}
        </button>
        <button class="accent" :disabled="!!pending || !valid" type="submit">
          {{ pending === 'save' ? '保存中…' : '保存并使用' }}
        </button>
      </div>
    </form>
    <p v-if="feedback" class="skills-feedback" :class="{ error: feedback.error }" role="status">{{ feedback.text }}</p>
  </section>
</template>
