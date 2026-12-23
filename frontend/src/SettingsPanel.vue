<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from './api'
import type { SkillDetail, SkillListing, SkillSummary } from './api'
import { renderMarkdown } from './markdown'
import ContextSettings from './ContextSettings.vue'
import CronSettings from './CronSettings.vue'
import ModelSettings from './ModelSettings.vue'
import { SKILL_NAME_PATTERN, SKILL_SOURCE_LABELS, skillStatus, useSkills } from './useSkills'

export type SettingsTab = 'skills' | 'model' | 'context' | 'cron'

const props = defineProps<{
  initialSkill?: SkillSummary
  initialTab?: SettingsTab
  currentThreadId?: string
  workspaceName?: string
  setup?: boolean
}>()
const emit = defineEmits<{
  close: []
  modelSaved: []
  openSession: [threadId: string]
  cronChanged: [count: number]
}>()
const tab = ref<SettingsTab>(props.initialTab ?? (props.setup ? 'model' : 'skills'))
const cronCount = ref(0)
const dialog = ref<HTMLDialogElement>()
let selectionVersion = 0

const {
  roots,
  skills,
  loading,
  detailLoading,
  saving,
  feedback,
  builtinSkills,
  workspaceSkills,
  globalSkills,
  builtinNames,
  effectiveCount,
  loadCatalog,
  fetchDetail,
  save,
  toggle,
  remove,
  copy,
} = useSkills()

type EditorMode = 'idle' | 'view' | 'edit' | 'create'
const mode = ref<EditorMode>('idle')
const selected = ref<SkillDetail | null>(null)
const currentListing = computed(() => skills.value.find(isSelected))
const groups = computed(() => [
  { source: 'builtin', items: builtinSkills.value, scope: '只读' },
  { source: 'workspace', items: workspaceSkills.value, scope: '当前工作区' },
  { source: 'global', items: globalSkills.value, scope: '全部工作区' },
] as const)
const formSource = ref<'workspace' | 'global'>('workspace')
const formName = ref('')
const formDescription = ref('')
const formBody = ref('')
const previewTab = ref<'edit' | 'preview'>('edit')
const rawView = ref(false)
const confirmDelete = ref(false)
const confirmCopyOverwrite = ref<'workspace' | 'global' | null>(null)

const DEFAULT_TEMPLATE = `## 适用场景
说明何时应加载并遵循此 Skill。

## 执行步骤
1. 第一步检查项
2. 第二步操作规范
3. 验证与输出格式
`

const nameValidationError = computed(() => {
  if (mode.value !== 'create') return ''
  const clean = formName.value.trim()
  if (!clean) return ''
  if (!SKILL_NAME_PATTERN.test(clean)) {
    return '仅允许小写字母、数字和连字符（1–64 位，以字母或数字开头）。'
  }
  if (builtinNames.value.has(clean)) {
    return `「${clean}」是系统内置保留 Skill 名称，不可覆盖，请换一个名称。`
  }
  return ''
})

const existingCollisionWarning = computed(() => {
  if (mode.value !== 'create' || nameValidationError.value) return ''
  const clean = formName.value.trim()
  if (!clean) return ''
  const list = formSource.value === 'workspace' ? workspaceSkills.value : globalSkills.value
  return list.some((item) => item.name === clean)
    ? `${SKILL_SOURCE_LABELS[formSource.value]}中已存在「${clean}」，保存将覆盖更新。`
    : ''
})

const canSubmitForm = computed(() => {
  if (saving.value) return false
  const cleanName = mode.value === 'edit' ? selected.value?.name ?? '' : formName.value.trim()
  if (!SKILL_NAME_PATTERN.test(cleanName) || builtinNames.value.has(cleanName)) return false
  return !!formDescription.value.trim() && !!formBody.value.trim()
})

const renderedPreview = computed(() => {
  const src = mode.value === 'view' ? selected.value?.body ?? '' : formBody.value
  return renderMarkdown(src || '*暂无内容*')
})

function resetTransientConfirms() {
  confirmDelete.value = false
  confirmCopyOverwrite.value = null
}

async function openSkill(item: SkillSummary) {
  const version = ++selectionVersion
  resetTransientConfirms()
  feedback.value = null
  const detail = await fetchDetail(item.source, item.name)
  if (!detail || version !== selectionVersion) return
  selected.value = detail
  if (detail.editable) {
    mode.value = 'edit'
    formSource.value = detail.source === 'global' ? 'global' : 'workspace'
    formName.value = detail.name
    formDescription.value = detail.description
    formBody.value = detail.body
    previewTab.value = 'edit'
  } else {
    mode.value = 'view'
    rawView.value = false
  }
}

function startCreate(initialSource: 'workspace' | 'global' = 'workspace', template?: SkillDetail) {
  selectionVersion++
  resetTransientConfirms()
  feedback.value = null
  selected.value = null
  mode.value = 'create'
  formSource.value = initialSource
  formName.value = template ? `${template.name}-custom` : ''
  formDescription.value = template ? template.description : ''
  formBody.value = template ? template.body : DEFAULT_TEMPLATE
  previewTab.value = 'edit'
}

async function submitSkill() {
  if (!canSubmitForm.value) return
  const targetName = mode.value === 'edit' && selected.value ? selected.value.name : formName.value.trim()
  const saved = await save(formSource.value, targetName, formDescription.value, formBody.value, true)
  if (saved) {
    await openSkill(saved)
  }
}

async function handleDelete() {
  const cur = selected.value
  if (!cur || !cur.editable || (cur.source !== 'workspace' && cur.source !== 'global')) return
  if (!confirmDelete.value) {
    confirmDelete.value = true
    return
  }
  if (await remove(cur.source, cur.name)) {
    selected.value = null
    mode.value = 'idle'
    resetTransientConfirms()
  }
}

async function handleCopy(toSource: 'workspace' | 'global', overwrite = false) {
  const cur = selected.value
  if (!cur) return
  const { item, conflict } = await copy(cur.name, cur.source, toSource, overwrite)
  if (conflict) {
    confirmCopyOverwrite.value = toSource
    return
  }
  confirmCopyOverwrite.value = null
  if (item) {
    await openSkill(item)
  }
}

onMounted(async () => {
  dialog.value?.showModal()
  void api.crons().then((res) => { cronCount.value = res.jobs.length }).catch(() => {})
  await loadCatalog()
  if (selectionVersion) return
  const first = props.initialSkill ?? workspaceSkills.value[0] ?? globalSkills.value[0] ?? builtinSkills.value[0]
  if (first) {
    await openSkill(first)
  }
})

function isSelected(item: SkillListing): boolean {
  return (
    mode.value !== 'create' &&
    selected.value?.source === item.source &&
    selected.value?.name === item.name
  )
}
</script>

<template>
  <dialog ref="dialog" class="settings-backdrop" aria-labelledby="settings-title" @cancel.prevent="emit('close')" @mousedown.self="emit('close')">
    <section class="settings-modal">
      <aside class="settings-nav" aria-label="设置分类">
        <div class="settings-brand">
          <span aria-hidden="true">⚙</span>
          <div>
            <strong id="settings-title">AstraOps 设置</strong>
            <small v-if="workspaceName" class="settings-ws-subtitle">📁 {{ workspaceName }}</small>
          </div>
        </div>
        <button class="settings-tab" :class="{ active: tab === 'skills' }" type="button" @click="tab = 'skills'">
          <span>✦ Skills 技能库</span>
          <small class="settings-count">{{ effectiveCount }}</small>
        </button>
        <button class="settings-tab" :class="{ active: tab === 'model' }" type="button" @click="tab = 'model'">
          <span>模型与连接</span>
        </button>
        <button class="settings-tab" :class="{ active: tab === 'context' }" type="button" @click="tab = 'context'">
          <span>上下文工程</span>
          <small>记忆·压缩</small>
        </button>
        <button class="settings-tab" :class="{ active: tab === 'cron' }" type="button" @click="tab = 'cron'">
          <span>⏱ 定时任务</span>
          <small class="settings-count">{{ cronCount }}</small>
        </button>
      </aside>

      <ModelSettings v-show="tab === 'model'" @close="emit('close')" @saved="emit('modelSaved')" />
      <ContextSettings v-show="tab === 'context'" @close="emit('close')" />
      <CronSettings
        v-show="tab === 'cron'"
        :current-thread-id="currentThreadId"
        :active="tab === 'cron'"
        @close="emit('close')"
        @open-session="emit('openSession', $event)"
        @changed="(n) => { cronCount = n; emit('cronChanged', n) }"
      />
      <div v-show="tab === 'skills'" class="settings-content">
        <header class="settings-header">
          <div>
            <h2>三层 Skills 配置中心</h2>
            <p>内置技能按工作区启停。自定义技能同名时，优先使用已启用的工作区版本。</p>
          </div>
          <div class="settings-header-actions">
            <button class="icon-button" type="button" :disabled="loading || saving" @click="loadCatalog">↻ 刷新</button>
            <button class="accent" type="button" :disabled="saving" @click="startCreate('workspace')">＋ 新建 Skill</button>
            <button class="icon-button" type="button" aria-label="关闭设置" @click="emit('close')">✕</button>
          </div>
        </header>

        <div class="skills-roots" aria-label="Skills 存储目录">
          <div><span>工作区目录：</span><code>{{ roots.workspace || '—' }}</code></div>
          <div><span>外部全局目录：</span><code>{{ roots.global || '未配置（默认 ~/.astraops/skills）' }}</code></div>
        </div>

        <p v-if="feedback" class="skills-feedback" :class="{ error: feedback.error }" role="status">
          {{ feedback.text }}
        </p>

        <div class="skills-workspace">
          <div class="skills-list-pane" aria-label="已安装 Skills 列表">
            <section v-for="group in groups" :key="group.source" class="skill-group">
              <header>
                <strong>{{ SKILL_SOURCE_LABELS[group.source] }} Skills</strong>
                <div class="skill-group-actions">
                  <span class="skill-tier-tag" :class="'tier-' + group.source">{{ group.scope }} ({{ group.items.length }})</span>
                  <button v-if="group.source !== 'builtin'" class="skill-mini-add" type="button"
                    :title="'新建' + SKILL_SOURCE_LABELS[group.source] + ' Skill'" :disabled="saving"
                    @click="startCreate(group.source)">＋</button>
                </div>
              </header>
              <p v-if="!group.items.length" class="skill-empty">暂无{{ SKILL_SOURCE_LABELS[group.source] }}技能</p>
              <button v-for="item in group.items" :key="item.name" class="skill-row"
                :class="{ active: isSelected(item) }" type="button" :disabled="saving" @click="openSkill(item)">
                <div class="skill-row-top">
                  <strong>{{ item.name }}</strong>
                  <span class="skill-state-badge" :class="{ active: item.effective, shadowed: item.enabled && !item.effective }">
                    {{ skillStatus(item) }}
                  </span>
                </div>
                <p>{{ item.description }}</p>
              </button>
            </section>
          </div>

          <div class="skills-detail-pane">
            <div v-if="currentListing && !detailLoading" class="skill-enable-row">
              <span>{{ skillStatus(currentListing) }} · {{ currentListing.source === 'global' ? '影响全部工作区' : '仅当前工作区' }}</span>
              <button type="button" role="switch" class="skill-switch" :aria-checked="currentListing.enabled"
                :aria-label="'启用 ' + currentListing.name" :disabled="loading || saving"
                @click="resetTransientConfirms(); toggle(currentListing)">
                <span aria-hidden="true"></span>{{ currentListing.enabled ? '已启用' : '已停用' }}
              </button>
            </div>
            <div v-if="detailLoading" class="skill-placeholder">正在读取 Skill 内容…</div>

            <div v-else-if="mode === 'idle'" class="skill-placeholder">
              <p>从左侧选择一个 Skill 查看或编辑，或点击右上角「＋ 新建 Skill」。</p>
            </div>

            <div v-else-if="mode === 'view' && selected" class="skill-viewer">
              <div class="skill-viewer-head">
                <div>
                  <h3>{{ selected.name }}</h3>
                  <p class="skill-path"><code>{{ selected.path }}</code></p>
                </div>
                <div class="skill-viewer-actions">
                  <span class="skill-tier-tag tier-builtin">内置 · 只读</span>
                  <button class="icon-button" type="button" @click="rawView = !rawView">
                    {{ rawView ? '渲染预览' : '查看源码' }}
                  </button>
                  <button class="icon-button" type="button" @click="startCreate('workspace', selected)">
                    以此为模板新建
                  </button>
                </div>
              </div>
              <p class="skill-viewer-desc">{{ selected.description }}</p>
              <pre v-if="rawView" class="skill-raw">{{ selected.body }}</pre>
              <div v-else class="markdown skill-markdown-box" v-html="renderedPreview"></div>
            </div>

            <form v-else class="skill-form" @submit.prevent="submitSkill">
              <div class="skill-viewer-head">
                <h3>{{ mode === 'create' ? '新建自定义 Skill' : `编辑 Skill · ${selected?.name}` }}</h3>
                <div v-if="mode === 'edit' && selected" class="skill-viewer-actions">
                  <button
                    v-if="selected.source === 'workspace'"
                    class="icon-button"
                    type="button"
                    :disabled="saving"
                    @click="handleCopy('global', false)"
                  >↑ 复制到全局</button>
                  <button
                    v-else-if="selected.source === 'global'"
                    class="icon-button"
                    type="button"
                    :disabled="saving"
                    @click="handleCopy('workspace', false)"
                  >↓ 复制到工作区</button>

                  <template v-if="confirmDelete">
                    <button class="skill-danger-btn" type="button" :disabled="saving" @click="handleDelete">确认删除</button>
                    <button class="icon-button" type="button" :disabled="saving" @click="confirmDelete = false">取消</button>
                  </template>
                  <button v-else class="icon-button skill-delete-trigger" type="button" :disabled="saving" @click="handleDelete">
                    删除
                  </button>
                </div>
              </div>

              <div v-if="confirmCopyOverwrite" class="skills-Overwrite-box">
                <span>{{ SKILL_SOURCE_LABELS[confirmCopyOverwrite] }}目录中已存在同名 Skill「{{ selected?.name }}」，是否覆盖？</span>
                <div>
                  <button class="accent" type="button" :disabled="saving" @click="handleCopy(confirmCopyOverwrite, true)">确认覆盖</button>
                  <button class="icon-button" type="button" :disabled="saving" @click="confirmCopyOverwrite = null">取消</button>
                </div>
              </div>

              <div v-if="confirmDelete" class="skills-shadow-warning">
                确认后将删除{{ SKILL_SOURCE_LABELS[formSource] }}技能「{{ selected?.name }}」及其目录内的脚本和附件。
              </div>
              <div v-if="currentListing?.enabled && currentListing.shadowed_by" class="skills-shadow-warning">
                同名的<strong>{{ SKILL_SOURCE_LABELS[currentListing.shadowed_by] }}</strong>技能优先，当前版本未生效。
              </div>

              <div class="skill-form-grid">
                <label class="skill-field">
                  <span>存储层级</span>
                  <div class="skill-scope-switch">
                    <button
                      type="button"
                      :class="{ active: formSource === 'workspace' }"
                      :disabled="mode === 'edit'"
                      @click="formSource = 'workspace'"
                    >工作区（当前项目共享）</button>
                    <button
                      type="button"
                      :class="{ active: formSource === 'global' }"
                      :disabled="mode === 'edit'"
                      @click="formSource = 'global'"
                    >外部全局（所有 Agent 通用）</button>
                  </div>
                </label>

                <label class="skill-field">
                  <span>Skill 名称 <small>（小写字母、数字、连字符，如 <code>deploy-check</code>）</small></span>
                  <input
                    v-model="formName"
                    type="text"
                    maxlength="64"
                    placeholder="例如：api-regression-check"
                    :disabled="mode === 'edit' || saving"
                    required
                  />
                  <small v-if="nameValidationError" class="skill-field-error">{{ nameValidationError }}</small>
                  <small v-else-if="existingCollisionWarning" class="skill-field-warn">{{ existingCollisionWarning }}</small>
                </label>
              </div>

              <label class="skill-field">
                <span>简短描述 <small>（注入在 Agent 系统提示的技能目录摘要中，帮助模型判断何时按需调用）</small></span>
                <input
                  v-model="formDescription"
                  type="text"
                  maxlength="500"
                  placeholder="一句话描述该 Skill 的触发场景与用途…"
                  :disabled="saving"
                  required
                />
              </label>

              <div class="skill-field skill-body-field">
                <div class="skill-body-toolbar">
                  <span>SKILL.md 指令正文（Markdown）</span>
                  <div class="skill-preview-tabs">
                    <button type="button" :class="{ active: previewTab === 'edit' }" @click="previewTab = 'edit'">编辑</button>
                    <button type="button" :class="{ active: previewTab === 'preview' }" @click="previewTab = 'preview'">预览</button>
                  </div>
                </div>
                <textarea
                  v-if="previewTab === 'edit'"
                  v-model="formBody"
                  rows="12"
                  maxlength="64000"
                  placeholder="编写详细的步骤、约束与参考命令…"
                  :disabled="saving"
                  required
                ></textarea>
                <div v-else class="markdown skill-markdown-box" v-html="renderedPreview"></div>
              </div>

              <div class="skill-form-footer">
                <span v-if="mode === 'edit' && selected" class="skill-path"><code>{{ selected.path }}</code></span>
                <span v-else class="skill-path">将保存为 <code>{{ roots[formSource] || '未配置的目录' }}/{{ formName.trim() || '<name>' }}/SKILL.md</code></span>
                <button class="accent" type="submit" :disabled="!canSubmitForm">
                  {{ saving ? '保存中…' : (mode === 'create' ? '创建 Skill' : '保存修改') }}
                </button>
              </div>
            </form>
          </div>
        </div>
      </div>
    </section>
  </dialog>
</template>
