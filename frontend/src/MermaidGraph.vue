<script lang="ts">
async function loadRenderer() {
  const { default: mermaid } = await import('mermaid')
  mermaid.initialize({
    startOnLoad: false,
    securityLevel: 'strict',
    suppressErrorRendering: true,
    theme: 'base',
    themeVariables: {
      fontFamily: 'Segoe UI, Microsoft YaHei, sans-serif',
      primaryTextColor: '#182536',
      primaryBorderColor: '#547068',
      lineColor: '#456761',
    },
  })
  return mermaid
}

let renderer: ReturnType<typeof loadRenderer> | undefined
</script>

<script setup lang="ts">
import { ref, useId, watch } from 'vue'

const props = defineProps<{ source: string }>()
const image = ref('')
const showCode = ref(false)
const failed = ref(false)
const copyStatus = ref('')
const dialog = ref<HTMLDialogElement>()
const zoom = ref(100)
const id = 'astra-graph-' + useId()

function fallback() {
  failed.value = true
  showCode.value = true
}

watch(() => props.source, async (source, _, onCleanup) => {
  let stale = false
  onCleanup(() => { stale = true })
  image.value = ''
  failed.value = false
  showCode.value = false
  copyStatus.value = ''
  try {
    renderer ??= loadRenderer().catch(error => {
      renderer = undefined
      throw error
    })
    const mermaid = await renderer
    if (stale) return
    const { svg } = await mermaid.render(id, source)
    // Keep the SVG isolated from the page and other diagrams in the conversation.
    if (!stale) image.value = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg)
  } catch {
    if (!stale) fallback()
  }
}, { immediate: true })

async function copySource() {
  try {
    await navigator.clipboard.writeText(props.source)
    copyStatus.value = '已复制'
  } catch {
    showCode.value = true
    copyStatus.value = '请手动复制下方源码'
  }
}

function expand() {
  zoom.value = 100
  dialog.value?.showModal()
}
</script>

<template>
  <div class="mermaid-graph">
    <div class="command-actions">
      <button type="button" :aria-pressed="!showCode" :disabled="failed" @click="showCode = false">预览</button>
      <button type="button" :aria-pressed="showCode" @click="showCode = true">Mermaid 源码</button>
      <button type="button" @click="copySource">复制代码</button>
      <button v-if="image && !failed" type="button" @click="expand">放大查看</button>
      <span role="status">{{ copyStatus }}</span>
    </div>
    <p v-if="failed" role="alert">图形未能加载，仍可查看和复制 Mermaid 源码。</p>
    <pre v-if="showCode"><code class="language-mermaid">{{ source }}</code></pre>
    <template v-else>
      <div class="graph-preview">
        <img v-if="image" :src="image" alt="主 Agent 运行图" @error="fallback" />
        <span v-else role="status">正在渲染运行图…</span>
      </div>
      <small>实线表示固定连接，虚线表示条件分支。</small>
    </template>
    <dialog ref="dialog" aria-label="放大查看主 Agent 运行图">
      <div class="command-actions">
        <button type="button" :disabled="zoom <= 100" @click="zoom -= 25">缩小</button>
        <span>{{ zoom }}%</span>
        <button type="button" :disabled="zoom >= 300" @click="zoom += 25">放大</button>
        <button type="button" @click="dialog?.close()">关闭</button>
      </div>
      <div class="graph-scroll">
        <img v-if="image" :src="image" alt="主 Agent 运行图放大预览" :style="{ width: zoom + '%', height: zoom + '%' }" />
      </div>
    </dialog>
  </div>
</template>

<style scoped>
.mermaid-graph { display: grid; gap: 10px; min-width: 0; grid-template-columns: minmax(0, 1fr); }
.command-actions { align-items: center; gap: 7px; }
.command-actions button[aria-pressed="true"] { color: var(--rail); background: var(--accent); }
.graph-preview, .graph-scroll { border-radius: 8px; background: #f5f9f8; color: #35534e; }
.graph-preview, pre { height: clamp(235px, 44dvh, 480px); }
.graph-preview { display: grid; place-items: center; grid-template: minmax(0, 1fr) / minmax(0, 1fr); padding: 8px; }
img { display: block; width: 100%; height: 100%; object-fit: contain; }
pre { margin: 0; overflow: auto; padding: 12px; border-radius: 8px; background: var(--rail); font: 13px/1.6 Consolas, monospace; tab-size: 2; }
small { color: var(--muted); }
p { margin: 0; color: var(--amber); }
dialog { width: 94vw; height: 92dvh; background: var(--surface); border: 1px solid var(--line); border-radius: 14px; }
dialog[open] { display: grid; grid-template-rows: auto minmax(0, 1fr); gap: 12px; }
dialog::backdrop { background: #000a; }
dialog button:last-child { margin-left: auto; }
.graph-scroll { overflow: auto; }
</style>
