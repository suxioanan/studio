<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import JobSubtitles from './JobSubtitles.vue'

type Status = 'queued' | 'running' | 'cancelling' | 'cancelled' | 'failed' | 'completed'
interface Job {id: string; name: string; status: Status; language: string; done: number; total: number | null;
  error: string | null; retryable: boolean; created_at: number; expires_at: number}
type Cue = {start: number; end: number; text: string}
interface Result {text: string; segments: Cue[]; cues?: Cue[]; subtitle_timing?: string}
interface Selection {file: File; key: string; problem?: string}
const route = '/v1/audio/transcription-jobs'
const statusName: Record<Status, string> = { queued: '排队中', running: '转录中', cancelling: '取消中',
  cancelled: '已取消', failed: '失败', completed: '已完成' }
const errors: Record<string, string> = {
  async_storage_disabled: '异步转录需要暂存录音和结果。当前系统关闭了音频或文本保存，请按你的数据保留要求选择是否启用。',
  job_owner_queue_full: '当前身份最多同时排队或处理 4 条任务。等一条完成再提交，已提交的任务不受影响。',
  job_storage_full: '任务目录达到容量限制，暂时不能提交。',
  job_key_conflict: '这个提交编号已用于不同音频或语言。',
  job_key_expired: '这个提交编号已过期，请重新选取文件。',
  audio_too_long: '音频超过 30 分钟。',
  invalid_audio: '无法解码音频，请换成可播放的音频文件。',
  audio_unavailable: '服务器已找不到这段音频，需要重新上传。',
  job_processing_failed: '转录未完成，可以重试。',
  job_result_not_ready: '结果还没准备好。',
  job_not_found: '任务不存在，或已到期。',
}
const jobs = ref<Job[]>([])
const active = computed(() => jobs.value.some(j => ['queued', 'running', 'cancelling'].includes(j.status)))
const files = shallowRef<Selection[]>([])
const language = ref('zh'), busy = ref(false), reading = ref(false)
const error = ref(''), notice = ref(''), result = shallowRef<Result>(), resultId = ref('')
const controllers = new Set<AbortController>()
const originalFiles = new Map<string, File>()
let stopped = false
let timer: ReturnType<typeof setTimeout> | undefined
let generation = 0

async function api<T>(uri: string, method = 'GET', body?: BodyInit, headers?: HeadersInit): Promise<T> {
  const controller = new AbortController()
  controllers.add(controller)
  try {
    const response = await fetch(uri, { method, body, headers, signal: controller.signal, cache: 'no-store',
      credentials: 'same-origin', redirect: 'error' })
    const data = response.status === 204 ? undefined : await response.json().catch(() => null)
    if (!response.ok) {
      const code = data?.error?.message
      throw new Error(Object.hasOwn(errors, code) ? errors[code] :
        response.status === 413 ? '音频超过上传大小限制。' : '请求未完成（HTTP ' + response.status + '）。')
    }
    return data as T
  } finally { controllers.delete(controller) }
}

function choose(event: Event) {
  const target = event.target as HTMLInputElement
  const selected = [...(target.files ?? [])]
  target.value = ''
  error.value = notice.value = ''
  if (selected.length > 10) { error.value = '单次最多选 10 个文件。'; return }
  if (selected.some(file => !file.size || file.size > 64 * 1024 * 1024)) {
    error.value = '请选择非空、单个不超过 64 MiB 的音频。'
    return
  }
  files.value = selected.map(file => ({
    file, key: Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join(''),
  }))
}

async function load() {
  if (stopped || reading.value) return
  reading.value = true
  const current = generation
  try {
    const data = await api<{jobs: Job[]}>(route)
    if (!stopped && current === generation) {
      jobs.value = data.jobs
      if (resultId.value && !jobs.value.some(job => job.id === resultId.value)) {
        result.value = undefined
        resultId.value = ''
      }
    }
  } catch (failure) {
    if (!stopped && current === generation) error.value = (failure as Error).message
  } finally {
    reading.value = false
    if (!stopped) {
      clearTimeout(timer)
      timer = setTimeout(load, active.value ? 3500 : 12000)
    }
  }
}

async function submit() {
  const selections = files.value
  if (!selections.length || busy.value) return
  busy.value = true
  error.value = notice.value = ''
  let done = 0
  const rest: Selection[] = []
  try {
    for (const entry of selections) {
      if (stopped) return
      const data = new FormData()
      data.append('file', entry.file)
      data.append('language', language.value)
      try {
        const job = await api<Job>(route, 'POST', data, { 'Idempotency-Key': entry.key })
        if (!stopped) {
          originalFiles.set(job.id, entry.file)
          if (originalFiles.size > 4) {
            const oldest = originalFiles.keys().next().value
            if (oldest) originalFiles.delete(oldest)
          }
        }
        done++
      } catch (failure) {
        if (!stopped) rest.push({ ...entry, problem: (failure as Error).message })
      }
    }
    if (!stopped) {
      files.value = rest
      if (done) notice.value = '已提交 ' + done + ' 个任务，关掉页面也会继续转录。'
      await load()
    }
  } finally { if (!stopped) busy.value = false }
}

async function act(job: Job, action: 'cancel' | 'retry' | 'result') {
  if (busy.value) return
  busy.value = true
  generation++
  error.value = notice.value = ''
  try {
    const url = route + '/' + encodeURIComponent(job.id) + '/' + action
    if (action === 'result') {
      const value = await api<Result>(url)
      if (!stopped) { result.value = value; resultId.value = job.id }
    } else {
      const updated = await api<Job>(url, 'POST')
      if (!stopped) jobs.value = jobs.value.map(row => row.id === job.id ? updated : row)
    }
  } catch (failure) { if (!stopped) error.value = (failure as Error).message }
  finally { if (!stopped) busy.value = false }
}

onMounted(load)
onBeforeUnmount(() => {
  stopped = true
  clearTimeout(timer)
  controllers.forEach(controller => controller.abort())
  originalFiles.clear()
  files.value = []
  result.value = undefined
})
</script>

<template>
  <p>本页用于长录音普通转录，不识别说话人的身份。每个文件最多 30 分钟、64 MiB；单次可选 10 个，各文件独立排队。</p>
  <p>任务和结果最多保留 24 小时，请及时导出。完成或取消后删除上传音频；可重试的失败任务只在该期限内暂存音频。</p>
  <p v-if="error" class="error" role="alert">{{ error }}</p>
  <p v-if="notice" role="status">{{ notice }}</p>
  <form @submit.prevent="submit">
    <label>转录语言<select v-model="language" :disabled="busy || files.some(entry => Boolean(entry.problem))">
      <option value="zh">中文</option><option value="en">英语</option><option value="ja">日语</option>
    </select></label>
    <label>选择录音文件<input type="file" accept="audio/*,.m4a,.flac,.webm" multiple :disabled="busy" @change="choose"></label>
    <ul v-if="files.length">
      <li v-for="entry in files" :key="entry.key">{{ entry.file.name }}<small v-if="entry.problem">：{{ entry.problem }}</small></li>
    </ul>
    <button :disabled="busy || !files.length">提交转录任务</button>
    <button v-if="files.length" type="button" :disabled="busy" @click="files = []">清空待提交文件</button>
  </form>
  <button type="button" :disabled="reading" @click="load">刷新任务</button>
  <p v-if="!jobs.length">暂无任务。</p>
  <article v-for="job in jobs" :key="job.id" :aria-label="'任务：' + job.name">
    <h2>{{ job.name }}</h2>
    <p>{{ statusName[job.status] }}<span v-if="job.total"> · {{ job.done }} / {{ job.total }} 段</span>
      · 到期 {{ new Date(job.expires_at * 1000).toLocaleString() }}
    </p>
    <small v-if="job.error">{{ errors[job.error] ?? '转录未完成。' }}</small>
    <progress v-if="job.total" :value="job.done" :max="job.total" aria-label="已转录进度"></progress>
    <button v-if="job.status === 'queued' || job.status === 'running'" type="button" :disabled="busy" @click="act(job,'cancel')">取消任务</button>
    <button v-if="job.retryable" type="button" :disabled="busy" @click="act(job,'retry')">重试任务</button>
    <button v-if="job.status === 'completed' && job.id !== resultId" type="button" :disabled="busy" @click="act(job,'result')">查看结果</button>
    <JobSubtitles v-if="job.id === resultId && result" :key="job.id" :job-id="job.id" :result="result" :original="originalFiles.get(job.id)" />
  </article>
</template>

<style scoped>
h2 { font-size: 1.12rem; overflow-wrap: anywhere; }
.transcript { white-space: pre-wrap; overflow-wrap: anywhere; }
progress { display: block; margin: .55rem 0; }
</style>
