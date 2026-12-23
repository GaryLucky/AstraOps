<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  api,
  ApiError,
  type CompactionProfileSpec,
  type ContextCatalog,
  type ContextSettings,
  type ContextStats,
  type MemoryRecordItem,
} from './api'

const emit = defineEmits<{ close: []; updated: [stageCount: number] }>()

const catalog = ref<ContextCatalog | null>(null)
const form = ref<ContextSettings | null>(null)
const savedSnapshot = ref('')
const stats = ref<ContextStats | null>(null)
const records = ref<MemoryRecordItem[]>([])
const recordsOpen = ref(false)
const recordsLoading = ref(false)
const confirmingDelete = ref<string | null>(null)
const expandedRecord = ref<string | null>(null)
const pending = ref<'load' | 'save' | 'reset' | 'cache' | 'consolidate' | 'delete' | null>(null)
const feedback = ref<{ text: string; error: boolean } | null>(null)

const MEMORY_TYPE_LABELS: Readonly<Record<string, string>> = {
  user: '用户偏好',
  feedback: '纠偏反馈',
  project: '项目事实',
  reference: '外部参考',
}

function cloneSettings(src: ContextSettings): ContextSettings {
  return JSON.parse(JSON.stringify(src)) as ContextSettings
}

const dirty = computed(() => {
  if (!form.value || !savedSnapshot.value) return false
  return JSON.stringify(form.value) !== savedSnapshot.value
})

const enabledStageCount = computed(() => {
  if (!form.value) return 0
  return Object.values(form.value.compaction.stages).filter(Boolean).length
})

const totalStageCount = computed(() => catalog.value?.compaction.stages.length ?? 5)

const cacheHitRate = computed(() => {
  const m = stats.value?.memory
  if (!m || !m.enabled) return '未启用'
  const total = m.hits + m.misses
  if (!total) return '0% (0/0)'
  return `${Math.round((m.hits / total) * 100)}% (${m.hits}/${total})`
})

function applyResponse(res: { catalog: ContextCatalog; settings: ContextSettings; stats: ContextStats }) {
  catalog.value = res.catalog
  form.value = cloneSettings(res.settings)
  savedSnapshot.value = JSON.stringify(res.settings)
  stats.value = res.stats
  emit('updated', res.stats.active_stages.length)
}

async function loadAll() {
  pending.value = 'load'
  feedback.value = null
  try {
    const res = await api.contextSettings()
    applyResponse(res)
  } catch (error) {
    feedback.value = {
      text: error instanceof ApiError ? error.message : '读取上下文工程配置失败。',
      error: true,
    }
  } finally {
    pending.value = null
  }
}

function selectCompactionProfile(profile: CompactionProfileSpec) {
  if (!form.value) return
  form.value.compaction.profile = profile.name
  form.value.compaction.stages = { ...profile.stages }
}

function toggleStage(stageName: string) {
  if (!form.value || !catalog.value) return
  const next = !form.value.compaction.stages[stageName]
  const updatedStages = { ...form.value.compaction.stages, [stageName]: next }
  form.value.compaction.stages = updatedStages

  const matched = catalog.value.compaction.profiles.find((prof) =>
    catalog.value!.compaction.stages.every((s) => Boolean(prof.stages[s.name]) === Boolean(updatedStages[s.name])),
  )
  form.value.compaction.profile = matched ? matched.name : 'custom'
}

function selectMemoryMode(modeName: string) {
  if (!form.value) return
  const typed = (modeName === 'keyword' || modeName === 'off' ? modeName : 'hybrid') as ContextSettings['memory']['mode']
  form.value.memory.mode = typed
  if (typed === 'off') {
    form.value.memory.repository = 'null'
  } else if (form.value.memory.repository === 'null') {
    form.value.memory.repository = 'markdown'
  }
}

function toggleFilter(filterName: string) {
  if (!form.value) return
  form.value.memory.filters = {
    ...form.value.memory.filters,
    [filterName]: !form.value.memory.filters[filterName],
  }
}

async function saveSettings() {
  if (!form.value || pending.value) return
  pending.value = 'save'
  feedback.value = null
  try {
    const res = await api.saveContextSettings(form.value)
    applyResponse(res)
    if (recordsOpen.value) {
      await fetchMemoryRecords()
    }
    feedback.value = { text: '已保存上下文工程配置并热生效，下一轮对话将按新组件管线运行。', error: false }
  } catch (error) {
    feedback.value = {
      text: error instanceof ApiError ? error.message : '保存上下文工程配置失败。',
      error: true,
    }
  } finally {
    pending.value = null
  }
}

async function resetDefaults() {
  if (pending.value) return
  pending.value = 'reset'
  feedback.value = null
  try {
    const res = await api.resetContextSettings()
    applyResponse(res)
    feedback.value = { text: '已恢复出厂默认上下文工程配置。', error: false }
  } catch (error) {
    feedback.value = {
      text: error instanceof ApiError ? error.message : '恢复默认配置失败。',
      error: true,
    }
  } finally {
    pending.value = null
  }
}

async function clearCache() {
  if (pending.value) return
  pending.value = 'cache'
  feedback.value = null
  try {
    const res = await api.clearMemoryCache()
    stats.value = res.stats
    feedback.value = { text: '已清空回合级记忆召回缓存。', error: false }
  } catch (error) {
    feedback.value = {
      text: error instanceof ApiError ? error.message : '清空缓存失败。',
      error: true,
    }
  } finally {
    pending.value = null
  }
}

async function fetchMemoryRecords() {
  recordsLoading.value = true
  try {
    const res = await api.memoryRecords()
    records.value = res.records
    stats.value = res.stats
  } catch (error) {
    feedback.value = {
      text: error instanceof ApiError ? error.message : '读取记忆列表失败。',
      error: true,
    }
  } finally {
    recordsLoading.value = false
  }
}

async function toggleRecordsDrawer() {
  recordsOpen.value = !recordsOpen.value
  if (recordsOpen.value) {
    await fetchMemoryRecords()
  }
}

async function removeRecord(filename: string) {
  if (confirmingDelete.value !== filename) {
    confirmingDelete.value = filename
    return
  }
  if (pending.value) return
  pending.value = 'delete'
  try {
    const res = await api.deleteMemoryRecord(filename)
    records.value = res.records
    stats.value = res.stats
    confirmingDelete.value = null
    if (expandedRecord.value === filename) expandedRecord.value = null
    feedback.value = { text: `已删除记忆条目「${filename}」。`, error: false }
  } catch (error) {
    feedback.value = {
      text: error instanceof ApiError ? error.message : '删除记忆失败。',
      error: true,
    }
  } finally {
    pending.value = null
  }
}

async function runConsolidate() {
  if (pending.value) return
  pending.value = 'consolidate'
  feedback.value = null
  try {
    const res = await api.consolidateMemory()
    records.value = res.records
    stats.value = res.stats
    feedback.value = {
      text: res.consolidated > 0
        ? `已完成记忆合并整理，当前保留 ${res.consolidated} 条高质量记忆。`
        : '当前记忆条数尚未达到自动合并阈值，无需合并。',
      error: false,
    }
  } catch (error) {
    feedback.value = {
      text: error instanceof ApiError ? error.message : '执行记忆合并失败。',
      error: true,
    }
  } finally {
    pending.value = null
  }
}

onMounted(loadAll)
</script>

<template>
  <section class="settings-content context-settings">
    <header class="settings-header">
      <div>
        <h2>上下文工程 · 记忆与压缩管线</h2>
        <p>可插拔配置消息压缩责任链、预算估算器、外部存储与长期记忆检索组件，保存后无需重启立即热生效。</p>
      </div>
      <div class="settings-header-actions">
        <button class="icon-button" type="button" :disabled="!!pending" @click="loadAll">↻ 刷新</button>
        <button class="icon-button" type="button" aria-label="关闭设置" @click="emit('close')">✕</button>
      </div>
    </header>

    <div v-if="stats" class="context-metrics-bar" aria-label="上下文组件实时状态">
      <span>启用压缩阶段：<strong>{{ stats.active_stages.length }} / {{ totalStageCount }}</strong></span>
      <span>手动 compact 工具：<strong>{{ stats.compact_tool_bound ? '已绑定' : '已卸载' }}</strong></span>
      <span>已沉淀记忆：<strong>{{ stats.memory.record_count }} 条</strong> <small>(rev {{ stats.memory.revision }})</small></span>
      <span>回合召回缓存：<strong>{{ cacheHitRate }}</strong></span>
      <button
        v-if="stats.memory.enabled"
        class="context-inline-btn"
        type="button"
        :disabled="!!pending"
        @click="clearCache"
      >清空召回缓存</button>
    </div>

    <p v-if="feedback" class="skills-feedback" :class="{ error: feedback.error }" role="status">
      {{ feedback.text }}
    </p>

    <p v-if="pending === 'load' && !form" class="skill-placeholder" role="status">正在读取上下文工程组件目录…</p>

    <form v-if="form && catalog" class="context-scroll-body" @submit.prevent="saveSettings">
      <!-- Part 1: Compaction Engine -->
      <section class="context-card" aria-labelledby="compaction-heading">
        <div class="context-card-head">
          <div>
            <h3 id="compaction-heading">1. 压缩引擎管线（CompactionEngine）</h3>
            <p>按优先级顺序执行已勾选的 CompactionStage 阶段，一旦预算达标即短路跳过后续高成本阶段（后端新增注册阶段会自动显示在此处）。</p>
          </div>
          <span class="skill-tier-tag tier-workspace">
            {{ form.compaction.profile === 'custom' ? '自定义阶段组合' : `预设 · ${form.compaction.profile}` }}
            ({{ enabledStageCount }}/{{ totalStageCount }})
          </span>
        </div>

        <div class="context-preset-grid">
          <button
            v-for="prof in catalog.compaction.profiles"
            :key="prof.name"
            type="button"
            class="context-preset-btn"
            :class="{ active: form.compaction.profile === prof.name }"
            :disabled="!!pending"
            @click="selectCompactionProfile(prof)"
          >
            <strong>{{ prof.label }}</strong>
            <small>{{ prof.description }}</small>
          </button>
        </div>

        <div class="context-stages-list" role="group" aria-label="可插拔压缩阶段链">
          <button
            v-for="(stage, idx) in catalog.compaction.stages"
            :key="stage.name"
            type="button"
            class="context-stage-card"
            :class="{ enabled: !!form.compaction.stages[stage.name] }"
            :aria-pressed="!!form.compaction.stages[stage.name]"
            :disabled="!!pending"
            @click="toggleStage(stage.name)"
          >
            <div class="context-stage-top">
              <span class="context-stage-order">#{{ idx + 1 }} · order {{ stage.order }}</span>
              <span v-if="stage.requires_llm" class="context-llm-tag">需 LLM</span>
              <span class="context-switch-pill">{{ form.compaction.stages[stage.name] ? '启用' : '停用' }}</span>
            </div>
            <strong>{{ stage.label }}</strong>
            <small>{{ stage.description }}</small>
          </button>
        </div>

        <div class="context-slots-grid">
          <label class="skill-field">
            <span>预算估算器 (BudgetEstimator)</span>
            <select v-model="form.compaction.estimator" :disabled="!!pending">
              <option v-for="opt in catalog.compaction.estimators" :key="opt.name" :value="opt.name">
                {{ opt.label }}
              </option>
            </select>
            <small>{{ catalog.compaction.estimators.find(o => o.name === form!.compaction.estimator)?.description }}</small>
          </label>

          <label class="skill-field">
            <span>大结果外溢存储 (SpillStore)</span>
            <select v-model="form.compaction.spill_store" :disabled="!!pending">
              <option v-for="opt in catalog.compaction.spill_stores" :key="opt.name" :value="opt.name">
                {{ opt.label }}
              </option>
            </select>
            <small>{{ catalog.compaction.spill_stores.find(o => o.name === form!.compaction.spill_store)?.description }}</small>
          </label>

          <label class="skill-field">
            <span>历史归档策略 (TranscriptArchiver)</span>
            <select v-model="form.compaction.archiver" :disabled="!!pending">
              <option v-for="opt in catalog.compaction.archivers" :key="opt.name" :value="opt.name">
                {{ opt.label }}
              </option>
            </select>
            <small>{{ catalog.compaction.archivers.find(o => o.name === form!.compaction.archiver)?.description }}</small>
          </label>
        </div>

        <div class="context-thresholds-grid">
          <label class="skill-field">
            <span>上下文总预算上限 (context_limit)</span>
            <input v-model.number="form.compaction.context_limit" type="number" min="2000" max="500000" step="1000" :disabled="!!pending" required />
            <small>会自动扣除系统提示词（记忆目录+技能）占用的预留预算</small>
          </label>

          <label class="skill-field">
            <span>单条大结果外溢阈值 (persist_threshold)</span>
            <input v-model.number="form.compaction.persist_threshold" type="number" min="500" max="200000" step="500" :disabled="!!pending" required />
            <small>超过该长度的单条 ToolMessage 立即触发外溢</small>
          </label>

          <label class="skill-field">
            <span>保护最近完整工具输出条数</span>
            <input v-model.number="form.compaction.keep_recent_tool_results" type="number" min="0" max="20" :disabled="!!pending" required />
            <small>旧工具折叠阶段保持最近 N 条工具结果原样不折叠</small>
          </label>
        </div>

        <label class="context-check-row">
          <input v-model="form.compaction.teammate_compaction" type="checkbox" :disabled="!!pending" />
          <span><strong>为 Teammate 队友启用轻量防爆压缩</strong>（自动复用无 LLM 的前 4 级本地裁剪阶段，防止队友读大文件爆窗口）</span>
        </label>
      </section>

      <!-- Part 2: Memory Engine -->
      <section class="context-card" aria-labelledby="memory-heading">
        <div class="context-card-head">
          <div>
            <h3 id="memory-heading">2. 记忆引擎组件（MemoryEngine）</h3>
            <p>组合存储仓库、检索策略、回合缓存装饰器与准入过滤责任链，控制跨会话知识的召回与自动沉淀。</p>
          </div>
          <span class="skill-tier-tag" :class="form.memory.mode === 'off' ? 'tier-global' : 'tier-builtin'">
            {{ form.memory.mode === 'hybrid' ? 'LLM 目录语义 + 兜底' : (form.memory.mode === 'keyword' ? '纯关键词零延迟' : '已关闭') }}
          </span>
        </div>

        <div class="context-preset-grid">
          <button
            v-for="m in catalog.memory.modes"
            :key="m.name"
            type="button"
            class="context-preset-btn"
            :class="{ active: form.memory.mode === m.name }"
            :disabled="!!pending"
            @click="selectMemoryMode(m.name)"
          >
            <strong>{{ m.label }}</strong>
            <small>{{ m.description }}</small>
          </button>
        </div>

        <div class="context-slots-grid">
          <label class="skill-field">
            <span>记忆存储仓库 (MemoryRepository)</span>
            <select v-model="form.memory.repository" :disabled="!!pending || form.memory.mode === 'off'">
              <option v-for="repo in catalog.memory.repositories" :key="repo.name" :value="repo.name">
                {{ repo.label }}
              </option>
            </select>
            <small>{{ catalog.memory.repositories.find(r => r.name === form!.memory.repository)?.description }}</small>
          </label>

          <label class="skill-field">
            <span>单次召回注入上限 (字符)</span>
            <input v-model.number="form.memory.recall_char_limit" type="number" min="1000" max="100000" step="1000" :disabled="!!pending || form.memory.mode === 'off'" required />
            <small>召回的相关记忆正文拼入 SystemMessage 的最大字符预算</small>
          </label>

          <label class="skill-field">
            <span>自动合并去重阈值 (条数)</span>
            <input v-model.number="form.memory.consolidate_threshold" type="number" min="2" max="100" :disabled="!!pending || form.memory.mode === 'off'" required />
            <small>记忆总条数达到此值时自动触发合并纠偏（失败自动快照回滚）</small>
          </label>
        </div>

        <label class="context-check-row">
          <input v-model="form.memory.enable_turn_cache" type="checkbox" :disabled="!!pending || form.memory.mode === 'off'" />
          <span><strong>启用 TurnCachedRetriever 回合级缓存装饰器</strong>（同一请求的多步工具调用循环仅首轮筛选 1 次记忆，新提问或写入新记忆自动刷新）</span>
        </label>

        <div class="context-filter-section">
          <span class="context-sub-label">记忆写入准入过滤责任链（MemoryFilterChain）：</span>
          <div class="context-filter-chips">
            <button
              v-for="flt in catalog.memory.filters"
              :key="flt.name"
              type="button"
              class="context-filter-chip"
              :class="{ enabled: !!form.memory.filters[flt.name] }"
              :aria-pressed="!!form.memory.filters[flt.name]"
              :title="flt.description"
              :disabled="!!pending || form.memory.mode === 'off'"
              @click="toggleFilter(flt.name)"
            >
              <span>{{ form.memory.filters[flt.name] ? '✓' : '○' }}</span>
              <span>{{ flt.label }}</span>
            </button>
          </div>
        </div>
      </section>

      <!-- Part 3: Inspect & Manage Stored Memory Records -->
      <section class="context-card">
        <div class="context-card-head">
          <button class="context-drawer-toggle" type="button" @click="toggleRecordsDrawer">
            <strong>3. 已沉淀记忆库管理（当前 {{ stats?.memory.record_count ?? 0 }} 条）</strong>
            <span>{{ recordsOpen ? '收起 ▲' : '展开查看与清理 ▼' }}</span>
          </button>
          <div v-if="recordsOpen" class="skill-viewer-actions">
            <button class="icon-button" type="button" :disabled="recordsLoading || !!pending" @click="fetchMemoryRecords">↻ 刷新列表</button>
            <button
              class="icon-button"
              type="button"
              :disabled="!!pending || form.memory.mode === 'off' || records.length < 2"
              @click="runConsolidate"
            >{{ pending === 'consolidate' ? '合并中…' : '✦ 立即合并整理' }}</button>
          </div>
        </div>

        <div v-if="recordsOpen" class="memory-records-panel">
          <p v-if="recordsLoading" class="skill-empty">正在读取记忆条目…</p>
          <p v-else-if="!records.length" class="skill-empty">当前仓库中暂无已沉淀记忆条目。</p>
          <div v-else class="memory-records-list">
            <article v-for="rec in records" :key="rec.filename" class="memory-record-item">
              <div class="memory-record-head">
                <div class="memory-record-title">
                  <span class="skill-tier-tag tier-builtin">{{ MEMORY_TYPE_LABELS[rec.type] || rec.type }}</span>
                  <strong>{{ rec.name }}</strong>
                  <code>{{ rec.filename }}</code>
                </div>
                <div class="skill-viewer-actions">
                  <button
                    class="icon-button"
                    type="button"
                    @click="expandedRecord = expandedRecord === rec.filename ? null : rec.filename"
                  >{{ expandedRecord === rec.filename ? '收起正文' : '查看正文' }}</button>
                  <template v-if="confirmingDelete === rec.filename">
                    <button class="skill-danger-btn" type="button" :disabled="!!pending" @click="removeRecord(rec.filename)">确认删除</button>
                    <button class="icon-button" type="button" :disabled="!!pending" @click="confirmingDelete = null">取消</button>
                  </template>
                  <button v-else class="icon-button skill-delete-trigger" type="button" :disabled="!!pending" @click="removeRecord(rec.filename)">删除</button>
                </div>
              </div>
              <p class="memory-record-desc">{{ rec.description }}</p>
              <pre v-if="expandedRecord === rec.filename" class="memory-record-body">{{ rec.body }}</pre>
            </article>
          </div>
        </div>
      </section>

      <footer class="context-footer">
        <button class="icon-button" type="button" :disabled="!!pending" @click="resetDefaults">
          {{ pending === 'reset' ? '重置中…' : '恢复出厂默认' }}
        </button>
        <div class="context-footer-right">
          <span v-if="dirty" class="context-dirty-hint">有未保存的组件修改</span>
          <button class="accent" type="submit" :disabled="!!pending || !dirty">
            {{ pending === 'save' ? '保存热生效中…' : '保存并热生效' }}
          </button>
        </div>
      </footer>
    </form>
  </section>
</template>
