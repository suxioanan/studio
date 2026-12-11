<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'

type Cue = { start: number, end: number, text: string, speaker: string }
type Version = { id: string, version: number, created_at: number, restored_from: string | null }
type Full = Version & { cues: Cue[] }
type App = { id: string, name: string }
type Publication = { recipient: string, version_id: string, published_at: number }

const props = defineProps<{ jobId: string, cues: Cue[] | null }>()
const emit = defineEmits<{ apply: [cues: Cue[]] }>()
const models = shallowRef<Version[]>([])
const published = shallowRef<Publication[]>([])
const applications = shallowRef<App[]>([])
const current = ref<Version>(), from = ref(''), recipient = ref('')
const pending = ref(false), ready = ref(false), message = ref(''), error = ref('')
const baseline = ref('')
const serialized = computed(() => props.cues ? JSON.stringify(props.cues) : '')
const changed = computed(() => baseline.value !== serialized.value)
const mayPublish = computed(() => Boolean(ready.value && !pending.value && current.value && !changed.value && recipient.value
  && props.cues?.some(row => row.text.trim())))
const prefix = '/api/transcription-jobs/' + encodeURIComponent(props.jobId)
const formats = '/v1/audio/transcription-jobs/' + encodeURIComponent(props.jobId) + '/published-subtitle'
let controller: AbortController | undefined
const names: Record<string, string> = {
  subtitle_version_changed: '其他页面已保存更新版本。当前编辑未覆盖，请先备份你的文字，再加载最新稿。',
  subtitle_version_not_found: '该版本不存在，或任务已过期。',
  subtitle_text_limit: '字幕内容超过保存上限。',
  subtitle_version_limit: '已保存 30 个版本，请导出需要保留的内容。',
  subtitle_application_not_found: '该应用不存在或没有转录权限。',
  subtitle_empty: '没有可发布的字幕文字。',
  job_not_found: '找不到此任务，或任务已过期。',
  async_storage_disabled: '异步转录的保存设置已关闭。',
}

async function api<T>(path: string, signal: AbortSignal, method = 'GET', data?: unknown): Promise<T> {
  const response = await fetch(prefix + path, {
    method, signal, cache: 'no-store', credentials: 'same-origin', redirect: 'error',
    ...(data !== undefined ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) } : {}),
  })
  if (response.status === 204) return undefined as T
  const answer = await response.json().catch(() => null)
  if (!response.ok) {
    const reason = answer?.error?.message
    throw new Error(Object.hasOwn(names, reason) ? names[reason] :
      response.status === 422 ? '字幕格式或起止时间无效。' : '版本操作失败（HTTP ' + response.status + '）。')
  }
  return answer as T
}

async function task(operation: (signal: AbortSignal) => Promise<void>) {
  if (pending.value) return
  pending.value = true
  error.value = message.value = ''
  const next = new AbortController()
  controller = next
  try { await operation(next.signal) }
  catch (failure) { if (!next.signal.aborted) error.value = (failure as Error).message }
  finally {
    if (controller === next) { pending.value = false; controller = undefined }
  }
}

async function list(signal: AbortSignal) {
  const data = await api<{versions: Version[], publications: Publication[], applications: App[]}>('/subtitle-versions', signal)
  if (signal.aborted) return
  models.value = data.versions
  published.value = data.publications
  applications.value = data.applications
  ready.value = true
}

function apply(version: Full) {
  const { cues, ...info } = version
  current.value = info
  baseline.value = JSON.stringify(cues)
  emit('apply', cues)
  from.value = ''
}

async function loadLatest(signal: AbortSignal, first: boolean) {
  const before = serialized.value
  await list(signal)
  if (!models.value.length) return
  const latest = await api<Full>('/subtitle-versions/' + models.value[0].id, signal)
  if (signal.aborted) return
  if (before !== serialized.value) {
    message.value = '读取期间你修改了字幕，没有覆盖。可以手动加载最新稿。'
    return
  }
  apply(latest)
  if (!first) message.value = '已加载最新保存稿。'
}

function loadNewest() {
  if (changed.value && !window.confirm('当前修改未保存，加载最新保存稿会覆盖当前页面的编辑。继续？')) return
  void task(signal => loadLatest(signal, false))
}

async function save(signal: AbortSignal) {
  if (!ready.value || !props.cues || !changed.value && current.value) return
  const sent = serialized.value
  const revision = await api<Full>('/subtitle-versions', signal, 'POST', {
    base_version: current.value?.id ?? null, cues: JSON.parse(sent),
  })
  if (signal.aborted) return
  const { cues, ...info } = revision
  current.value = info
  baseline.value = JSON.stringify(cues)
  message.value = '已保存版本 ' + info.version + '。'
  await list(signal)
}

async function restore(signal: AbortSignal) {
  if (!from.value || !current.value || !window.confirm('恢复旧稿将创建一个新版本。未保存的编辑会被替换，已发布版不变。确定恢复？')) return
  const before = serialized.value
  const version = await api<Full>('/subtitle-versions/' + from.value + '/restore', signal, 'POST', { base_version: current.value.id })
  if (signal.aborted) return
  if (before !== serialized.value) {
    message.value = '旧稿已另存为新版本。恢复期间有编辑，当前页面未覆盖，请加载最新稿。'
  } else {
    apply(version)
    message.value = '已恢复为新版本 ' + version.version + '；发布版未改变。'
  }
  await list(signal)
}

async function publish(signal: AbortSignal) {
  if (!current.value || !recipient.value || changed.value || !props.cues?.some(row => row.text.trim())) return
  const app = applications.value.find(row => row.id === recipient.value)
  if (!app || !window.confirm('确认向「' + app.name + '」发布版本 ' + current.value.version + '？该应用之前的发布版将被替换。')) return
  await api('/subtitle-publications/' + encodeURIComponent(app.id), signal, 'PUT', { version_id: current.value.id })
  if (signal.aborted) return
  message.value = '已发布给「' + app.name + '」。以后保存草稿不会自动替换它。'
  await list(signal)
}

async function revoke(grant: Publication, signal: AbortSignal) {
  const name = applicationName(grant.recipient)
  if (!window.confirm('撤回「' + name + '」的发布字幕？已下载文件无法收回。')) return
  await api('/subtitle-publications/' + encodeURIComponent(grant.recipient), signal, 'DELETE')
  if (signal.aborted) return
  message.value = '已撤回该应用的发布。'
  await list(signal)
}

function applicationName(id: string) {
  return applications.value.find(entry => entry.id === id)?.name ?? id
}

async function copyPath() {
  try { await navigator.clipboard.writeText(formats); message.value = '已复制发布字幕接口路径，不含密钥。' }
  catch { error.value = '无法自动复制，请手动选中接口路径。' }
}

onMounted(() => { baseline.value = serialized.value; void task(signal => loadLatest(signal, true)) })
onBeforeUnmount(() => controller?.abort())
</script>

<template>
  <section aria-label="字幕草稿和发布">
    <h3>字幕草稿和发布</h3>
    <p>保存后可在任务的 24 小时保留期内继续。历史稿不覆盖原始转录，已发布稿也不会随编辑变化。</p>
    <p v-if="message" role="status">{{ message }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-if="pending" role="status">正在处理字幕版本…</p>
    <p v-if="current">当前保存稿：版本 {{ current.version }}<span v-if="changed"> · 有未保存修改</span></p>
    <p v-else>未加载保存稿<span v-if="changed"> · 有未保存修改</span>。</p>
    <p v-if="!cues">起止时间有效后才能保存：结束应晚于开始，且在 0–1800 秒以内。</p>
    <button type="button" :disabled="!ready || pending || !cues || (!!current && !changed)" @click="task(save)">保存字幕草稿</button>
    <button type="button" :disabled="pending" @click="loadNewest">加载最新保存稿</button>
    <div v-if="current && models.length > 1">
      <label>要恢复的版本<select v-model="from" :disabled="pending">
        <option value="">请选择</option>
        <option v-for="version of models.filter(row => row.id !== current?.id)" :key="version.id" :value="version.id">
          版本 {{ version.version }} · {{ new Date(version.created_at * 1000).toLocaleString() }}
        </option>
      </select></label>
      <button type="button" :disabled="!from || pending" @click="task(restore)">恢复为新版本</button>
    </div>
    <h4>发布给第三方应用</h4>
    <p>只将已保存版本发布给指定应用。应用用业务密钥访问发布接口，不会获得任务原文、录音或草稿。</p>
    <p v-if="!applications.length">没有可发布的应用。请先到「第三方应用」创建有普通转录权限的应用。</p>
    <label v-else>接收字幕的应用<select v-model="recipient" :disabled="pending">
      <option value="">请选择</option><option v-for="app of applications" :key="app.id" :value="app.id">{{ app.name }}</option>
    </select></label>
    <button type="button" :disabled="!mayPublish" @click="task(publish)">发布已保存版本</button>
    <ul v-if="published.length">
      <li v-for="grant of published" :key="grant.recipient">
        {{ applicationName(grant.recipient) }} · 版本 {{ models.find(row => row.id === grant.version_id)?.version ?? '?' }}
        <button type="button" :disabled="pending" @click="task(signal => revoke(grant, signal))">撤回发布</button>
      </li>
    </ul>
    <template v-if="published.length">
      <code>{{ formats }}</code>
      <button type="button" @click="copyPath">复制发布接口路径</button>
    </template>
  </section>
</template>

<style scoped>
section { margin-block: 1rem; padding: .8rem; border: 1px solid #36494c; }
h3 { margin: 0; }
code { overflow-wrap: anywhere; }
</style>
