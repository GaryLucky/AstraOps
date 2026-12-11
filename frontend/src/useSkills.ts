import { computed, ref } from 'vue'
import { api, ApiError } from './api'
import type { SkillDetail, SkillListing, SkillSource } from './api'

export const SKILL_NAME_PATTERN = /^[a-z0-9][a-z0-9-]{0,63}$/

export const SKILL_SOURCE_LABELS: Readonly<Record<SkillSource, string>> = {
  builtin: '内置',
  workspace: '工作区',
  global: '全局',
}

export function useSkills() {
  const roots = ref<Record<SkillSource, string | null>>({
    builtin: null,
    workspace: null,
    global: null,
  })
  const skills = ref<SkillListing[]>([])
  const loading = ref(false)
  const detailLoading = ref(false)
  const saving = ref(false)
  const feedback = ref<{ text: string; error: boolean } | null>(null)

  const builtinSkills = computed(() => skills.value.filter((item) => item.source === 'builtin'))
  const workspaceSkills = computed(() => skills.value.filter((item) => item.source === 'workspace'))
  const globalSkills = computed(() => skills.value.filter((item) => item.source === 'global'))
  const builtinNames = computed(() => new Set(builtinSkills.value.map((item) => item.name)))
  const effectiveCount = computed(() => skills.value.filter((item) => item.effective).length)

  async function loadCatalog() {
    loading.value = true
    try {
      const res = await api.skills()
      roots.value = res.roots
      skills.value = res.skills
    } catch (error) {
      const text = error instanceof ApiError ? error.message : '读取 Skills 列表失败。'
      feedback.value = { text, error: true }
    } finally {
      loading.value = false
    }
  }

  async function fetchDetail(source: SkillSource, name: string): Promise<SkillDetail | null> {
    detailLoading.value = true
    try {
      return await api.skillDetail(source, name)
    } catch (error) {
      const text = error instanceof ApiError ? error.message : '读取 Skill 详情失败。'
      feedback.value = { text, error: true }
      return null
    } finally {
      detailLoading.value = false
    }
  }

  async function save(
    source: 'workspace' | 'global',
    name: string,
    description: string,
    body: string,
    overwrite = true,
  ): Promise<SkillListing | null> {
    saving.value = true
    feedback.value = null
    try {
      const saved = await api.saveSkill(source, name, description, body, overwrite)
      await loadCatalog()
      feedback.value = {
        text: `已保存${SKILL_SOURCE_LABELS[source]} Skill「${saved.name}」，下一轮对话立即生效。`,
        error: false,
      }
      return saved
    } catch (error) {
      const text = error instanceof ApiError ? error.message : '保存 Skill 失败。'
      feedback.value = { text, error: true }
      return null
    } finally {
      saving.value = false
    }
  }

  async function remove(source: 'workspace' | 'global', name: string): Promise<boolean> {
    saving.value = true
    feedback.value = null
    try {
      await api.deleteSkill(source, name)
      await loadCatalog()
      feedback.value = {
        text: `已删除${SKILL_SOURCE_LABELS[source]} Skill「${name}」。`,
        error: false,
      }
      return true
    } catch (error) {
      const text = error instanceof ApiError ? error.message : '删除 Skill 失败。'
      feedback.value = { text, error: true }
      return false
    } finally {
      saving.value = false
    }
  }

  async function copy(
    name: string,
    fromSource: SkillSource,
    toSource: 'workspace' | 'global',
    overwrite = false,
  ): Promise<{ item: SkillListing | null; conflict: boolean }> {
    saving.value = true
    feedback.value = null
    try {
      const copied = await api.copySkill(name, fromSource, toSource, overwrite)
      await loadCatalog()
      feedback.value = {
        text: `已将「${copied.name}」复制到${SKILL_SOURCE_LABELS[toSource]}目录。`,
        error: false,
      }
      return { item: copied, conflict: false }
    } catch (error) {
      if (error instanceof ApiError && error.code === 'SKILL_EXISTS') {
        return { item: null, conflict: true }
      }
      const text = error instanceof ApiError ? error.message : '复制 Skill 失败。'
      feedback.value = { text, error: true }
      return { item: null, conflict: false }
    } finally {
      saving.value = false
    }
  }

  return {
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
    remove,
    copy,
  }
}
