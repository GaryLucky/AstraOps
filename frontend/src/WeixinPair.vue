<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { api, ApiError, type WeixinChatStatus, type WeixinPairResult } from './api'

type Phase = WeixinPairResult['status'] | 'loading' | 'timeout' | 'error' | 'closed'
const labels: Record<Phase, string> = {
  loading: '正在获取微信绑定信息…',
  waiting: '用手机微信扫一扫',
  scanned: '已扫码，请在手机上确认',
  verify: '请输入手机微信显示的验证码',
  message: '已绑定，请向 ClawBot 发一条消息',
  ready: '微信桥接已就绪',
  expired: '二维码已失效',
  timeout: '已绑定，暂未收到单聊消息',
  error: '微信连接失败',
  closed: '已停止等待',
}
const emit = defineEmits<{ open: [threadId: string] }>()
const chat = ref<WeixinChatStatus>()
const changing = ref(false)
const phase = ref<Phase>('loading')
const image = ref('')
const code = ref('')
const error = ref('')
const verifying = ref(false)
let attempt = ''
let timer: number | undefined
let expiry: number | undefined
let controller: AbortController | undefined

async function syncChat(enabled?: boolean) {
  if (changing.value) return
  const signal = controller?.signal
  changing.value = true
  try {
    const result = await api.weixinChat(enabled)
    if (signal?.aborted) return
    chat.value = result
    error.value = result.error
  } catch (cause) {
    if (!signal?.aborted) error.value = cause instanceof ApiError ? cause.message : '微信对话状态读取失败。'
  } finally {
    changing.value = false
  }
}

function stop() {
  window.clearTimeout(timer)
  window.clearTimeout(expiry)
  controller?.abort()
  chat.value = undefined
  if (attempt) void api.weixinPair('cancel', attempt).catch(() => {})
  attempt = image.value = code.value = ''
  verifying.value = false
  phase.value = 'closed'
}

function limitWait(message: boolean) {
  window.clearTimeout(expiry)
  expiry = window.setTimeout(() => {
    stop()
    phase.value = message ? 'timeout' : 'expired'
  }, message ? 90000 : 180000)
}

async function update(action: 'open' | 'rebind' | 'poll') {
  if (action !== 'poll') {
    stop()
    phase.value = 'loading'
    error.value = ''
    controller = new AbortController()
  }
  const signal = controller!.signal
  const pin = code.value
  code.value = ''
  verifying.value = !!pin
  try {
    const result = await api.weixinPair(action, attempt, pin, signal)
    if (signal.aborted) return
    verifying.value = false
    const previous = phase.value
    if (result.status === 'ready' || result.status === 'expired') {
      window.clearTimeout(expiry)
      attempt = image.value = ''
      phase.value = result.status === 'expired' && previous === 'message' ? 'timeout' : result.status
      if (phase.value === 'ready') void syncChat()
      return
    }
    if (result.attempt) {
      attempt = result.attempt
      image.value = result.image ?? ''
    }
    if (result.status === 'message' && previous !== 'message') {
      image.value = ''
      limitWait(true)
    } else if (previous === 'loading') {
      limitWait(false)
    }
    phase.value = result.status
    if (phase.value !== 'verify') timer = window.setTimeout(() => update('poll'), 1200)
  } catch (cause) {
    if (signal.aborted) return
    stop()
    phase.value = 'error'
    error.value = cause instanceof ApiError ? cause.message : '请稍后重试。'
  }
}

onMounted(() => update('open'))
onBeforeUnmount(stop)
</script>

<template>
  <div class="weixin-pair">
    <div v-if="phase === 'waiting' || phase === 'loading'" class="qr">
      <img v-if="image" :src="image" alt="个人微信机器人绑定二维码" />
      <span v-else aria-hidden="true">生成二维码中…</span>
    </div>
    <div class="instructions">
      <strong role="status">{{ labels[phase] }}</strong>
      <p v-if="phase === 'waiting'">扫码后在手机上确认绑定，再向 ClawBot 单聊发送「你好」。请勿分享二维码。</p>
      <p v-else-if="phase === 'message'">用刚才扫码的微信发送「你好」，收到消息后本卡片会自动更新。</p>
      <template v-else-if="phase === 'ready'">
        <p v-if="chat?.enabled">微信对话已开启。向 ClawBot 发送文字，Agent 会在微信回复。需要审批时，按提示回复「同意 编号」或「拒绝 编号」。发送「待审批」可查看请求。</p>
        <p v-else-if="chat">目前仅接收告警。开启后，绑定账号发来的新文字会交给 Agent，在独立会话中处理并回复到微信。新会话默认使用只读模式。</p>
        <p v-if="error" role="alert">{{ error }}</p>
        <div class="command-actions">
          <button v-if="chat" type="button" :disabled="changing" @click="syncChat(!chat.enabled)">
            {{ chat.enabled ? '关闭微信对话' : '开启微信对话' }}
          </button>
          <button v-if="chat?.thread_id" type="button" @click="emit('open', chat.thread_id)">打开微信会话</button>
          <button type="button" :disabled="changing" @click="syncChat()">刷新状态</button>
        </div>
      </template>
      <p v-else-if="phase === 'error'" role="alert">{{ error }}</p>
      <form v-if="phase === 'verify'" class="command-actions" @submit.prevent="update('poll')">
        <input v-model.trim="code" type="password" inputmode="numeric" autocomplete="one-time-code"
          aria-label="微信验证码" required pattern="[0-9]+" maxlength="12" placeholder="微信验证码" :disabled="verifying" />
        <button type="submit" :disabled="verifying || !code">{{ verifying ? '确认中…' : '确认' }}</button>
      </form>
      <div class="command-actions">
        <button v-if="phase === 'timeout'" type="button" @click="update('open')">继续等待</button>
        <button v-if="phase === 'error' || phase === 'closed'" type="button" @click="update('open')">重试</button>
        <button v-if="phase !== 'loading' && phase !== 'closed' && !chat?.enabled && !changing" type="button" @click="update('rebind')">
          {{ phase === 'waiting' || phase === 'expired' ? '刷新二维码' : '重新扫码绑定' }}
        </button>
        <button v-if="['waiting', 'scanned', 'verify', 'message'].includes(phase)" type="button" @click="stop">停止等待</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.weixin-pair { display: flex; align-items: center; flex-wrap: wrap; gap: 18px; }
.qr {
  display: grid; place-items: center; width: min(200px, 100%); aspect-ratio: 1;
  border-radius: 10px; overflow: hidden; background: var(--raised); color: var(--muted); font-size: .88rem;
}
.qr img { width: 100%; height: 100%; }
.instructions { display: grid; flex: 1 1 230px; gap: 12px; min-width: 0; }
.instructions strong { color: var(--accent); font-size: .97rem; }
.instructions p { margin: 0; color: var(--muted); font-size: .9rem; line-height: 1.65; }
.instructions input { width: 9rem; border: 1px solid var(--line); border-radius: 6px; padding: 8px; background: var(--rail); color: var(--ink); }
@media (max-width: 600px) {
  .weixin-pair { justify-content: center; }
}
</style>
