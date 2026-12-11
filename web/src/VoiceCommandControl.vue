<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { useLocalVoiceCapture } from './localVoiceCapture'
import { markVoiceCommandPending, voiceCommandContext } from './voiceCommandTools'

const props = defineProps<{ page: string, enabled: boolean }>()
const loopback = ['localhost', '::1', '[::1]'].includes(window.location.hostname)
  || /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(window.location.hostname)
const transcript = ref(''), message = ref(''), error = ref('')
const holder = shallowRef<number | string>(), processing = ref(false)
const retry = shallowRef<() => Promise<string>>()
const inputs = shallowRef<MediaDeviceInfo[]>([]), device = ref('')
const peak = ref(0), muted = ref(false), inputName = ref('')
const meterReady = ref(false)
const announcementUrl = ref(''), announcementNote = ref('')
const announcementPlayer = ref<HTMLAudioElement>()
const weatherCity = ref(''), weatherDemo = ref(false), weatherSource = ref(false)
try {
  weatherCity.value = (localStorage.getItem('studio.weather.city') || '').slice(0, 32)
  weatherDemo.value = localStorage.getItem('studio.weather.demo') === '1'
} catch { /* Storage may be unavailable; the fields can still be used for this page. */ }
watch(weatherCity, value => {
  try { localStorage.setItem('studio.weather.city', value.trim().slice(0, 32)) } catch { /* optional */ }
})
watch(weatherDemo, value => {
  try { localStorage.setItem('studio.weather.demo', value ? '1' : '0') } catch { /* optional */ }
})

function clearAnnouncement() {
  announcementPlayer.value?.pause()
  if (announcementUrl.value) URL.revokeObjectURL(announcementUrl.value)
  announcementUrl.value = announcementNote.value = ''
}

async function announce(encoded: unknown, signal: AbortSignal) {
  const unavailable = '暂时无法播报，查询结果已显示。'
  if (typeof encoded !== 'string' || encoded.length > 1398104) {
    announcementNote.value = unavailable
    return
  }
  try {
    const pcm = Uint8Array.from(atob(encoded), value => value.charCodeAt(0))
    announcementUrl.value = URL.createObjectURL(new Blob([pcm], { type: 'audio/wav' }))
  } catch {
    announcementNote.value = unavailable
    return
  }
  const url = announcementUrl.value
  await nextTick()
  if (signal.aborted || announcementUrl.value !== url) return
  // Do not let an autoplay prompt keep the command locked. Native controls can replay.
  void announcementPlayer.value?.play().catch(failure => {
    if (signal.aborted || announcementUrl.value !== url) return
    announcementNote.value = failure?.name === 'NotAllowedError'
      ? '浏览器阻止了自动播报，请点下方播放。' : unavailable
  })
}
let audioContext: AudioContext | undefined
let frame = 0

async function refreshDevices() {
  try {
    inputs.value = (await navigator.mediaDevices?.enumerateDevices?.() ?? [])
      .filter(item => item.kind === 'audioinput' && item.deviceId && !['default','communications'].includes(item.deviceId))
  } catch { inputs.value = [] }
}

function inspectStream(stream?: MediaStream) {
  cancelAnimationFrame(frame)
  const previous = audioContext
  audioContext = undefined
  if (previous) void previous.close().catch(() => {})
  peak.value = 0
  muted.value = false
  meterReady.value = false
  if (!stream) return
  const track = stream.getAudioTracks?.()[0]
  inputName.value = track?.label || '系统默认输入'
  void refreshDevices()
  if (!window.AudioContext || !track) return
  try {
    const context = new AudioContext()
    audioContext = context
    const analyser = context.createAnalyser()
    analyser.fftSize = 1024
    context.createMediaStreamSource(stream).connect(analyser)
    // Keep the analyser actively pulled by the graph without monitoring the mic aloud.
    const silent = context.createGain()
    silent.gain.value = 0
    analyser.connect(silent)
    silent.connect(context.destination)
    const data = new Float32Array(analyser.fftSize)
    void context.resume().catch(() => {})
    const sample = () => {
      if (audioContext !== context) return
      analyser.getFloatTimeDomainData(data)
      let sum = 0
      for (const value of data) sum += value * value
      peak.value = Math.min(100, Math.round(1600 * Math.sqrt(sum / data.length)))
      muted.value = track.muted || track.readyState === 'ended'
      meterReady.value = context.state === 'running'
      frame = requestAnimationFrame(sample)
    }
    frame = requestAnimationFrame(sample)
  } catch {
    meterReady.value = false
  }
}

function microphoneError(failure: unknown) {
  const name = failure instanceof Error ? failure.name : ''
  if (name === 'NotAllowedError' || name === 'SecurityError') return '浏览器未获麦克风权限。请在此站点允许麦克风后重试。'
  if (name === 'NotFoundError' || name === 'OverconstrainedError') return '所选麦克风不可用，请换输入设备或改用系统默认。'
  if (name === 'NotReadableError') return '麦克风无法打开。请检查系统权限，或关闭占用麦克风的应用后重试。'
  return '无法启动麦克风，请检查输入设备和浏览器权限。'
}
let study: ReturnType<typeof voiceCommandContext> | undefined
let request: AbortController | undefined

const messages: Record<string, string> = {
  voice_command_too_long: '指令太长，未执行。请重说一句短指令。',
  voice_command_too_quiet: '收到录音，但没有清晰人声。请看输入音量，或换一个麦克风；没有执行。',
  voice_command_invalid_audio: '无法读取指令录音，未执行。',
  voice_command_too_large: '指令录音超过 3 MiB，未执行。',
  voice_command_local_only: '请从本机浏览器登录控制台使用语音指令。',
}

const { capture, discard, microphone, activeRecording } = useLocalVoiceCapture<'command'>(
  (_target, file) => { void interpret(file) },
  failure => { error.value = failure; abort() },
  {
    maxMillis: 7200, discardOnLimit: true, onStream: inspectStream, describeError: microphoneError,
    audioConstraints: () => ({ echoCancellation: true, autoGainControl: true, noiseSuppression: false,
      ...(device.value ? { deviceId: { exact: device.value } } : {}) }),
  },
)
const available = computed(() => props.enabled && loopback && window.isSecureContext && microphone)

function abort() {
  clearAnnouncement()
  holder.value = undefined
  study = undefined
  request?.abort()
  request = undefined
  processing.value = false
  markVoiceCommandPending(false)
  discard()
}
function start(identity: number | string) {
  if (!available.value || holder.value !== undefined || processing.value) return
  clearAnnouncement()
  transcript.value = message.value = error.value = ''
  inputName.value = ''
  weatherSource.value = false
  retry.value = undefined
  holder.value = identity
  study = voiceCommandContext()
  markVoiceCommandPending(true)
  void capture('command')
}
function end(identity: number | string) {
  if (holder.value !== identity) return
  holder.value = undefined
  if (activeRecording.value) void capture('command')
  else {
    error.value = '麦克风还没准备好，未执行。请按住等录音开始再说。'
    abort()
  }
}
function press(event: PointerEvent) {
  if (!event.isPrimary || event.button !== 0) return
  start(event.pointerId)
  if (holder.value === event.pointerId) (event.currentTarget as HTMLButtonElement).setPointerCapture(event.pointerId)
}
function keydown(event: KeyboardEvent) {
  if (event.key !== 'Enter' && event.key !== ' ') return
  event.preventDefault()
  if (!event.repeat) start(event.key)
}
function keyup(event: KeyboardEvent) {
  if (event.key !== 'Enter' && event.key !== ' ') return
  event.preventDefault()
  end(event.key)
}

function toggle() {
  if (holder.value === 'toggle') end('toggle')
  else start('toggle')
}
function hide() { if (document.hidden) abort() }
function windowBlur() {
  // The browser permission dialog can briefly take focus before the recorder starts.
  if (activeRecording.value || processing.value) abort()
}
onMounted(() => {
  window.addEventListener('blur', windowBlur)
  document.addEventListener('visibilitychange', hide)
  navigator.mediaDevices?.addEventListener?.('devicechange', refreshDevices)
  void refreshDevices()
})
watch(() => [props.page, props.enabled], () => { abort(); weatherSource.value = false; retry.value = undefined; transcript.value = message.value = error.value = '' })
onBeforeUnmount(() => {
  window.removeEventListener('blur', windowBlur)
  document.removeEventListener('visibilitychange', hide)
  navigator.mediaDevices?.removeEventListener?.('devicechange', refreshDevices)
  abort()
})

const states: Record<string, string> = { queued: '排队中', running: '转录中', cancelling: '取消中',
  cancelled: '已取消', failed: '失败', completed: '已完成' }

async function progress(signal: AbortSignal) {
  const response = await fetch('/v1/audio/transcription-jobs', {
    signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
  })
  if (!response.ok) throw new Error(response.status === 403 ? '当前异步转录未启用或无权查询。' : '无法读取转录进度。')
  const result = await response.json()
  const job = Array.isArray(result?.jobs) ? result.jobs[0] : undefined
  if (!job) return '最近没有未过期的转录任务。'
  const state = states[job.status] ?? '未知状态'
  const detail = Number.isInteger(job.done) && Number.isInteger(job.total) && job.total > 0
    ? '（' + job.done + ' / ' + job.total + ' 段）' : ''
  return '最近任务「' + String(job.name ?? '').slice(0,100) + '」：' + state + detail + '。'
}

async function interpret(file: File) {
  const context = study
  if (!context || holder.value !== undefined) { abort(); return }
  if (file.size > 3 * 1024 * 1024) { error.value = messages.voice_command_too_large; abort(); return }
  const next = new AbortController()
  request = next
  processing.value = true
  try {
    const headers: Record<string, string> = { 'Content-Type': 'application/octet-stream' }
    const city = weatherCity.value.trim()
    if (/^[\p{L} -]{2,32}$/u.test(city)) headers['X-Studio-Weather-City'] = encodeURIComponent(city)
    if (weatherDemo.value) headers['X-Studio-Weather-Demo'] = '1'
    const response = await fetch('/api/voice-command/transcribe', {
      method: 'POST', signal: next.signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
      headers, body: file,
    })
    const payload = await response.json().catch(() => null)
    if (!response.ok) {
      const code = payload?.error?.message
      throw new Error(Object.hasOwn(messages, code) ? messages[code] :
        response.status === 429 ? '指令过于频繁或模型正忙，请稍后再试。' : '指令识别失败，未执行。')
    }
    if (next.signal.aborted || study !== context) return
    transcript.value = typeof payload?.transcript === 'string' ? payload.transcript.slice(0,100) : ''
    const command = payload?.command
    const live = voiceCommandContext()
    if (command?.action === 'pause_narration') {
      message.value = context.pause && live.pause === context.pause ? context.pause() : '没有正在运行的长文配音队列。'
    } else if (command?.action === 'play_segment' && Number.isInteger(command.index) && command.index >= 1 && command.index <= 2000) {
      if (!context.play || live.play !== context.play) message.value = '请先打开要播放的字幕结果或已生成的长文配音。'
      else {
        const answer = await context.play(command.index)
        if (next.signal.aborted || study !== context) return
        message.value = answer.message
        retry.value = answer.retry
      }
    } else if (command?.action === 'transcription_progress') {
      const detail = await progress(next.signal)
      if (!next.signal.aborted) message.value = detail
    } else if (['local_date', 'local_time', 'local_weekday', 'weather'].includes(command?.action)
      && typeof payload?.answer === 'string' && payload.answer.length <= 128) {
      message.value = payload.answer
      weatherSource.value = command.action === 'weather' && payload.weather_source === 'open_meteo'
      await announce(payload.announcement_wav, next.signal)
    } else message.value = '未匹配到支持的指令，没有执行任何操作。'
  } catch (failure) {
    if (!next.signal.aborted) error.value = (failure as Error).message
  } finally {
    if (request === next) {
      request = undefined
      processing.value = false
      study = undefined
      markVoiceCommandPending(false)
    }
  }
}

async function retryPlayback() {
  const play = retry.value
  retry.value = undefined
  if (play) message.value = await play()
}
</script>

<template>
  <details class="command">
    <summary>语音指令</summary>
    <p>按住后说一句，松开才识别。录音和文字不写入历史，不交给对话模型。</p>
    <p>试试「今天几月几号」「现在几点」「今天星期几」，查询结果会播报。</p>
    <p>查天气：说「北京今天天气怎么样」或「上海明天天气」。设默认城市后，可以只说「今天天气怎么样」。</p>
    <details v-if="loopback" class="weather-settings">
      <summary>天气设置</summary>
      <label>默认天气城市 <input v-model.trim="weatherCity" maxlength="32" placeholder="例如：广州" /></label>
      <label><input v-model="weatherDemo" type="checkbox" /> 启用个人非商用天气试用</label>
      <p>查询会把城市名发送给 Open-Meteo，不发送录音或完整指令，也不请求定位权限。
        <a href="https://open-meteo.com/en/terms" target="_blank" rel="noopener noreferrer">查看服务条款</a>。商用由管理员配置密钥，无需勾选试用。</p>
    </details>
    <p>也可以说「暂停配音」「播放第二段」「查询转录进度」。播放针对当前打开的结果。</p>
    <p v-if="!loopback || !microphone || !available">需要用本机浏览器和麦克风，模型需就绪。实时对话或普通录音期间不可同时使用。</p>
    <label v-if="microphone">指令麦克风<select v-model="device" :disabled="holder !== undefined || processing">
      <option value="">系统默认</option>
      <option v-for="(choice, index) in inputs" :key="choice.deviceId" :value="choice.deviceId">
        {{ choice.label || '麦克风 ' + (index + 1) }}
      </option>
    </select></label>
    <button type="button" aria-label="按住说指令" :aria-pressed="holder !== undefined && holder !== 'toggle'"
      :disabled="!available || processing || holder === 'toggle'" @pointerdown.prevent="press" @pointerup.prevent="end($event.pointerId)"
      @pointercancel="abort" @lostpointercapture="holder !== undefined && abort()" @keydown="keydown" @keyup="keyup"
      @blur="holder !== undefined && abort()">
      {{ processing ? '正在识别指令…' : holder !== undefined && holder !== 'toggle' ? (activeRecording ? '正在听，松开执行' : '正在打开麦克风…') : '按住说指令' }}
    </button>
    <button type="button" :disabled="!available || processing || (holder !== undefined && holder !== 'toggle')" @click="toggle">
      {{ holder === 'toggle' ? (activeRecording ? '结束录音并识别' : '取消等待麦克风') : '点按开始录音' }}
    </button>
    <template v-if="activeRecording">
      <p>正在录音 · {{ inputName }}</p>
      <label v-if="meterReady">输入音量<meter :value="peak" min="0" max="100"></meter></label>
      <p v-if="muted" role="status">麦克风输入当前静音或已断开。</p>
    </template>
    <p v-if="transcript">识别到：{{ transcript }}</p>
    <p v-if="message" role="status">{{ message }}</p>
    <p v-if="weatherSource">预报数据：<a href="https://open-meteo.com/" target="_blank" rel="noopener noreferrer">Open-Meteo</a> ·
      <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noopener noreferrer">CC BY 4.0</a>（已转换为中文摘要）</p>
    <p v-if="announcementNote" role="status">{{ announcementNote }}</p>
    <audio v-if="announcementUrl" ref="announcementPlayer" :src="announcementUrl" controls aria-label="查询结果播报"
      @playing="announcementNote = ''"></audio>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <button v-if="retry" type="button" @click="retryPlayback">手动播放该段</button>
  </details>
</template>

<style scoped>
.command { margin: 0 0 .8rem; padding: .65rem; border: 1px solid #36494c; border-radius: .4rem; }
.command summary { cursor: pointer; }
.weather-settings { margin: .5rem 0; }
button { touch-action: none; }
</style>
