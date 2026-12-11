<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import NarrationStudio from './NarrationStudio.vue'
import { AUDIO_TYPES, useLocalVoiceCapture } from './localVoiceCapture'

const route = '/api/voice-replicas'
type Consent = '' | 'self' | 'authorized'
type Voice = { id: string, name: string, consent_kind: Consent, created_at: number }
const messages: Record<string,string> = {
  replica_local_console_only: '声音复刻只允许从本机管理控制台使用。不支持第三方 API 密钥或局域网访问。',
  replica_consent_required: '请先选择授权来源，并确认拥有复刻授权。',
  replica_reference_duration: '参考录音须为 3–15 秒，建议 5–10 秒单人讲话。',
  replica_reference_quiet: '录音太安静或有效声音不足，请换一段清晰录音。',
  replica_invalid_audio: '无法读取参考录音，请换成 WAV、M4A 或 WebM。',
  replica_invalid_text: '请检查名称、参考原文或待合成文字，不要填写控制字符。',
  replica_model_unavailable: '本机复刻模型未通过完整性校验，请重新安装模型。系统不会改用预置音色。',
  replica_output_limit: '这次生成达到了长度上限，可能没说完，未返回音频。请缩短文案或分段生成。',
  replica_invalid_upload: '无法读取上传内容，请重新选择参考音频。',
  replica_upload_too_large: '参考录音超过 8 MiB，请缩短后重新上传。',
  replica_generation_failed: '复刻未生成有效音频，请缩短文案或更换参考录音。',
  replica_key_unavailable: '本地音色加密密钥不可用，原音色不会用新密钥覆盖。',
  replica_reference_storage_disabled: '系统设置关闭了音频保存，因此不能录入新音色。',
  replica_profile_limit: '最多保存 8 个音色。请先撤销不再使用的音色。',
  replica_storage_quota: '本机音频存储已达到额度。',
  replica_not_found: '音色不存在或已撤销。',
  replica_revoked_during_generation: '音色在生成过程中已撤销，这次音频未返回。',
  replica_busy: '正在生成另一段复刻语音，请稍后重试。',
}

const available = ref<boolean>(), canStore = ref(false), voices = ref<Voice[]>([])
const narrationRunning = ref(false)
const busy = ref(false), error = ref(''), notice = ref('')
const name = ref(''), transcript = ref(''), source = ref<Consent>(''), consent = ref(false)
const reference = shallowRef<File>(), referenceUrl = ref('')
const target = ref(''), text = ref(''), lang = ref('chinese')
const output = ref(''), deleteTarget = ref('')
let controller: AbortController | undefined
let disposed = false

function accept(_target: 'reference', candidate: File) {
  error.value = ''
  if (!consent.value || !source.value) return
  if (!candidate.size || candidate.size > 8 * 1024 * 1024) {
    error.value = '请选非空且不超过 8 MiB 的音频。'
    return
  }
  reference.value = candidate
}
const { recording, microphone, capture, discard } = useLocalVoiceCapture<'reference'>(accept, message => { error.value = message })
const working = computed(() => busy.value || narrationRunning.value || Boolean(recording.value))
const ready = computed(() => available.value && canStore.value && name.value.trim() && transcript.value.trim()
  && source.value && consent.value && reference.value)

async function api(path: string, signal: AbortSignal, method = 'GET', data?: FormData | Record<string, string>) {
  const json = data !== undefined && !(data instanceof FormData)
  const result = await fetch(route + path, { method, signal, cache: 'no-store', credentials: 'same-origin', redirect: 'error',
    body: json ? JSON.stringify(data) : data as FormData | undefined,
    headers: json ? { 'Content-Type': 'application/json' } : undefined })
  if (!result.ok) {
    const body = await result.json().catch(() => null)
    const code = body?.error?.message
    throw new Error(Object.hasOwn(messages, code) ? messages[code] :
      result.status === 429 ? '操作太频繁或推理队列忙，请稍后继续。'  : '操作失败（HTTP ' + result.status + '）。')
  }
  return result
}

async function task(operation: (signal: AbortSignal) => Promise<void>) {
  if (working.value || disposed) return
  error.value = notice.value = ''
  const next = new AbortController()
  controller = next
  busy.value = true
  try { await operation(next.signal) }
  catch (failure) { if (!next.signal.aborted) error.value = (failure as Error).message }
  finally { if (!disposed) busy.value = false }
}

async function refresh(signal: AbortSignal) {
  const reply = await (await api('', signal)).json()
  if (signal.aborted) return
  available.value = reply.available
  canStore.value = reply.can_store_reference
  voices.value = reply.voices
  if (!voices.value.some(voice => voice.id === target.value)) target.value = voices.value[0]?.id ?? ''
}

function choose(event: Event) {
  const input = event.target as HTMLInputElement
  const candidate = input.files?.[0]
  input.value = ''
  if (candidate) accept('reference', candidate)
}

async function save(signal: AbortSignal) {
  if (!ready.value || !reference.value) return
  const data = new FormData()
  data.append('name', name.value.trim())
  data.append('transcript', transcript.value.trim())
  data.append('consent_kind', source.value)
  data.append('consent', 'true')
  data.append('file', reference.value, 'reference')
  const voice = await (await api('', signal, 'POST', data)).json()
  if (signal.aborted) return
  voices.value = [voice, ...voices.value]
  target.value = voice.id
  resetEnrollment()
  notice.value = '音色已保存在本机加密的复刻库。'
}

function clearOutput() {
  if (output.value) URL.revokeObjectURL(output.value)
  output.value = ''
}

async function synthesize(voice: string, value: string, language: string, signal: AbortSignal) {
  const result = await api('/' + encodeURIComponent(voice) + '/speech', signal, 'POST', { text: value, language })
  const data = await result.blob()
  if (result.headers.get('X-Studio-Synthetic') !== 'voice-replica' || data.type !== 'audio/wav' || !data.size)
    throw new Error('服务未返回标明为合成语音的 WAV。')
  return data
}

async function render(signal: AbortSignal) {
  if (!available.value || !target.value || !text.value.trim()) return
  clearOutput()
  const data = await synthesize(target.value, text.value.trim(), lang.value, signal)
  if (signal.aborted) return
  output.value = URL.createObjectURL(data)
  notice.value = '已生成 AI 合成音频。请将试听或下载的结果明确标注为合成。'
}

async function remove(voice: Voice, signal: AbortSignal) {
  if (deleteTarget.value !== voice.id) return
  await api('/' + encodeURIComponent(voice.id), signal, 'DELETE')
  if (signal.aborted) return
  if (target.value === voice.id) clearOutput()
  voices.value = voices.value.filter(row => row.id !== voice.id)
  if (target.value === voice.id) target.value = voices.value[0]?.id ?? ''
  deleteTarget.value = ''
  notice.value = '已撤销音色并删除本机保存的参考样本。此前下载的文件不会被收回。'
}

function resetEnrollment() {
  discard()
  name.value = transcript.value = ''
  source.value = ''
  consent.value = false
  reference.value = undefined
}

watch(source, () => { consent.value = false; reference.value = undefined; discard() })
watch(consent, allowed => { if (!allowed) { discard(); reference.value = undefined } })
watch(reference, (file, _old, cleanup) => {
  const url = file ? URL.createObjectURL(file) : ''
  referenceUrl.value = url
  cleanup(() => { if (url) URL.revokeObjectURL(url) })
})
watch(target, clearOutput)
onMounted(() => task(refresh))
onBeforeUnmount(() => { disposed = true; controller?.abort(); clearOutput(); reference.value = undefined })
</script>

<template>
  <p>只录入自己的声音或明确授权给你的配音员声音。音色和声纹库互不相通，不能从声纹档案生成声音。生成内容须告知听众是 AI 合成，不可冒用身份。</p>
  <p>参考录音和逐字原文加密保存在本机；试听或下载生成音频，不会自动写入语音历史。撤销不影响此前已下载的文件。</p>
  <p v-if="available === false" role="status">本机不支持声音复刻，或模型缺失、未通过完整性校验。仍可撤销已有音色。</p>
  <p v-if="available && !canStore" role="status">系统设置关闭了音频保存，因此不能录入新的参考录音。</p>
  <p v-if="error" class="error" role="alert">{{ error }}</p>
  <p v-if="notice" role="status">{{ notice }}</p>
  <button type="button" :disabled="working" @click="task(refresh)">刷新声音复刻</button>

  <form @submit.prevent="task(save)">
    <h2>创建授权音色</h2>
    <label>音色名称<input v-model.trim="name" required maxlength="60" :disabled="busy || !available || !canStore"></label>
    <label>授权来源<select v-model="source" :disabled="busy || !available || !canStore">
      <option value="">请选择</option>
      <option value="self">我的声音</option>
      <option value="authorized">已取得本人明确授权的配音员</option>
    </select></label>
    <label v-if="source"><input v-model="consent" type="checkbox" :disabled="busy || !available || !canStore">
      我确认本人同意用此录音生成合成语音，并同意在本机加密保存参考录音及原文。
    </label>
    <template v-if="source && consent">
      <label>参考录音<input type="file" :accept="AUDIO_TYPES" :disabled="working || !available || !canStore" @change="choose"></label>
      <small>单人清晰语音，3–15 秒、最多 8 MiB。麦克风录音到 8 秒自动停止。</small>
      <button v-if="microphone" type="button" :disabled="busy || !available || !canStore" @click="capture('reference')">
        {{ recording ? '结束参考录音' : '录制参考录音' }}
      </button>
      <audio v-if="referenceUrl" :src="referenceUrl" controls preload="metadata" aria-label="试听参考录音"></audio>
      <label>参考录音逐字原文<textarea v-model.trim="transcript" required maxlength="420" rows="2" :disabled="busy"></textarea></label>
      <button :disabled="working || !ready">保存授权音色</button>
    </template>
  </form>

  <form v-if="voices.length" @submit.prevent="task(render)">
    <h2>生成并试听</h2>
    <label>选择音色<select v-model="target" :disabled="working">
      <option v-for="voice in voices" :key="voice.id" :value="voice.id">{{ voice.name }}</option>
    </select></label>
    <label>合成语言<select v-model="lang" :disabled="working">
      <option value="chinese">中文</option><option value="english">英语</option>
      <option value="japanese">日语</option><option value="auto">自动</option>
    </select></label>
    <label>待合成文字<textarea v-model.trim="text" required maxlength="120" rows="3" :disabled="working"></textarea></label>
    <small>每次最多 120 字。第一次会加载本机模型，时间可能略长。</small>
    <button :disabled="working || !available || !target || !text.trim()">{{ busy ? '处理中…' : '生成合成语音' }}</button>
    <div v-if="output">
      <p>AI 合成音频，不是原声录音</p>
      <audio :src="output" controls preload="metadata" aria-label="试听合成音频"></audio>
      <a :href="output" download="studio-synthetic-voice.wav">下载合成 WAV</a>
    </div>
  </form>

  <NarrationStudio v-if="voices.length" :voices="voices" :available="Boolean(available)"
    :blocked="busy || Boolean(recording)" :generate="synthesize" @running="narrationRunning = $event" />

  <h2>本机音色</h2>
  <p v-if="!voices.length">暂无音色。</p>
  <article v-for="voice in voices" :key="voice.id" :aria-label="'音色：' + voice.name">
    {{ voice.name }} · {{ voice.consent_kind === 'self' ? '本人授权' : '配音员授权' }}
    <button v-if="deleteTarget !== voice.id" type="button" :disabled="working" @click="deleteTarget = voice.id">撤销音色</button>
    <template v-else>
      <p>撤销后不能再使用此音色，同时删除本机参考样本。</p>
      <button type="button" :disabled="working" @click="task(signal => remove(voice, signal))">确认撤销音色</button>
      <button type="button" :disabled="working" @click="deleteTarget = ''">取消</button>
    </template>
  </article>
</template>

<style scoped>
audio { display: block; margin: .5rem 0; max-width: 100%; }
form { margin: 1rem 0; }
small { display: block; }
</style>
