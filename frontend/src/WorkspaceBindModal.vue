<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api, ApiError } from './api'
import type { DirectoryEntryItem, DirectoryRootItem } from './api'

const emit = defineEmits<{
  close: []
  bind: [path: string, name: string, createIfMissing: boolean]
}>()

const dialog = ref<HTMLDialogElement>()
const pathInput = ref('')
const nameInput = ref('')
const createIfMissing = ref(false)

const browsing = ref(false)
const submitting = ref(false)
const currentBrowsePath = ref('')
const parentPath = ref<string | null>(null)
const roots = ref<DirectoryRootItem[]>([])
const directories = ref<DirectoryEntryItem[]>([])
const errorMsg = ref('')

const mkdirOpen = ref(false)
const newFolderName = ref('')
const mkdirBusy = ref(false)

const suggestedName = computed(() => {
  const clean = pathInput.value.trim().replace(/[\\/]+$/, '')
  if (!clean) return '新工作区'
  const parts = clean.split(/[\\/]/)
  return parts[parts.length - 1] || clean
})

async function browseTo(targetPath?: string) {
  browsing.value = true
  errorMsg.value = ''
  try {
    const res = await api.browseDirectories(targetPath)
    currentBrowsePath.value = res.current
    parentPath.value = res.parent
    roots.value = res.roots
    directories.value = res.directories
    if (res.current) {
      pathInput.value = res.current
    }
  } catch (err) {
    errorMsg.value = err instanceof ApiError ? err.message : '读取本机目录失败，请检查路径是否存在。'
  } finally {
    browsing.value = false
  }
}

function selectDirectoryRow(dir: DirectoryEntryItem) {
  pathInput.value = dir.path
  errorMsg.value = ''
}

function enterDirectoryRow(dir: DirectoryEntryItem) {
  pathInput.value = dir.path
  void browseTo(dir.path)
}

function goUp() {
  if (parentPath.value === null) return
  void browseTo(parentPath.value || undefined)
}

function locateTypedPath() {
  const clean = pathInput.value.trim()
  void browseTo(clean || undefined)
}

async function handleCreateSubfolder() {
  const folder = newFolderName.value.trim()
  if (!folder || !currentBrowsePath.value || mkdirBusy.value) return
  mkdirBusy.value = true
  errorMsg.value = ''
  try {
    const res = await api.mkdirInDirectory(currentBrowsePath.value, folder)
    currentBrowsePath.value = res.current
    parentPath.value = res.parent
    roots.value = res.roots
    directories.value = res.directories
    pathInput.value = res.created
    newFolderName.value = ''
    mkdirOpen.value = false
  } catch (err) {
    errorMsg.value = err instanceof ApiError ? err.message : '新建文件夹失败。'
  } finally {
    mkdirBusy.value = false
  }
}

function submitBind() {
  const cleanPath = pathInput.value.trim()
  if (!cleanPath || submitting.value) return
  submitting.value = true
  errorMsg.value = ''
  emit('bind', cleanPath, nameInput.value.trim(), createIfMissing.value)
}

defineExpose({
  setSubmitting(val: boolean, err = '') {
    submitting.value = val
    if (err) errorMsg.value = err
  },
})

onMounted(() => {
  dialog.value?.showModal()
  void browseTo()
})
</script>

<template>
  <dialog
    ref="dialog"
    class="settings-backdrop ws-bind-backdrop"
    aria-labelledby="ws-bind-title"
    @cancel.prevent="emit('close')"
    @mousedown.self="emit('close')"
  >
    <section class="ws-bind-modal">
      <header class="settings-header">
        <div>
          <h2 id="ws-bind-title">绑定新的本机工作区</h2>
          <p>新工作区将拥有独立的会话上下文、文件沙箱、长期记忆与定时任务，并自动继承已配置的模型连接。</p>
        </div>
        <button class="icon-button" type="button" aria-label="关闭" @click="emit('close')">✕</button>
      </header>

      <p v-if="errorMsg" class="skills-feedback error" role="alert">{{ errorMsg }}</p>

      <div class="ws-bind-form">
        <label class="skill-field">
          <span>工作区目录绝对路径</span>
          <div class="ws-path-input-row">
            <input
              v-model="pathInput"
              type="text"
              placeholder="例如 E:\BaiduSyncdisk\github\my-project"
              @keydown.enter.prevent="locateTypedPath"
            />
            <button class="icon-button" type="button" :disabled="browsing" @click="locateTypedPath">
              浏览此路径
            </button>
          </div>
        </label>

        <div class="ws-bind-meta-grid">
          <label class="skill-field">
            <span>工作区显示名称（可选）</span>
            <input
              v-model="nameInput"
              type="text"
              maxlength="80"
              :placeholder="'默认使用目录名：' + suggestedName"
            />
          </label>
          <label class="context-check-row ws-mkdir-check">
            <input v-model="createIfMissing" type="checkbox" />
            <span>若填写的路径尚不存在，自动在磁盘上创建该目录</span>
          </label>
        </div>

        <div class="ws-browser-box">
          <div class="ws-roots-bar" aria-label="快捷位置与盘符">
            <button
              v-for="root in roots"
              :key="root.kind + ':' + root.path"
              type="button"
              class="ws-root-chip"
              :class="{ active: currentBrowsePath.toLowerCase() === root.path.toLowerCase() }"
              @click="browseTo(root.path)"
            >
              {{ root.kind === 'drive' ? '💽 ' : '📁 ' }}{{ root.label }}
            </button>
          </div>

          <div class="ws-browser-toolbar">
            <button
              class="icon-button"
              type="button"
              :disabled="browsing || parentPath === null"
              @click="goUp"
            >↑ 上级目录</button>
            <code class="ws-current-dir">{{ currentBrowsePath || '选择盘符或起始目录' }}</code>
            <button
              v-if="currentBrowsePath"
              class="icon-button"
              type="button"
              @click="mkdirOpen = !mkdirOpen"
            >＋ 新建文件夹</button>
          </div>

          <div v-if="mkdirOpen && currentBrowsePath" class="ws-mkdir-bar">
            <input
              v-model="newFolderName"
              type="text"
              maxlength="120"
              placeholder="输入新子文件夹名称…"
              @keydown.enter.prevent="handleCreateSubfolder"
            />
            <button class="accent" type="button" :disabled="!newFolderName.trim() || mkdirBusy" @click="handleCreateSubfolder">
              创建并选中
            </button>
            <button class="icon-button" type="button" @click="mkdirOpen = false">取消</button>
          </div>

          <div class="ws-dir-list" role="listbox" aria-label="本机子目录列表">
            <p v-if="browsing" class="placeholder">正在读取目录…</p>
            <p v-else-if="!directories.length" class="placeholder">当前目录下没有子文件夹，可直接绑定当前目录或新建文件夹。</p>
            <div
              v-for="dir in directories"
              :key="dir.path"
              class="ws-dir-row"
              :class="{ selected: pathInput.toLowerCase() === dir.path.toLowerCase() }"
              @click="selectDirectoryRow(dir)"
              @dblclick="enterDirectoryRow(dir)"
            >
              <span class="ws-dir-icon" aria-hidden="true">📁</span>
              <span class="ws-dir-name">{{ dir.name }}</span>
              <span v-if="dir.is_git" class="ws-dir-badge git">Git</span>
              <span v-if="dir.is_astraops" class="ws-dir-badge astra">含历史会话</span>
              <button
                class="ws-enter-btn"
                type="button"
                @click.stop="enterDirectoryRow(dir)"
              >进入 →</button>
            </div>
          </div>
        </div>
      </div>

      <footer class="ws-bind-footer">
        <span class="ws-bind-hint">单击目录选中路径，双击或点「进入」展开下级目录</span>
        <div class="context-footer-right">
          <button class="icon-button" type="button" :disabled="submitting" @click="emit('close')">取消</button>
          <button
            class="accent"
            type="button"
            :disabled="!pathInput.trim() || submitting"
            @click="submitBind"
          >{{ submitting ? '正在绑定…' : '绑定并切换到此工作区' }}</button>
        </div>
      </footer>
    </section>
  </dialog>
</template>
