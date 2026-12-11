<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import {
  deleteVoiceprint, enrollVoiceprint, getVoiceprintState, SpeakerRequestError, verifyVoiceprint, type VoiceprintState,
} from './speakerApi'

type RecordingTarget = 'enroll' | 'verify'
const SAMPLE_COUNT = 3
const RECORDING_LIMIT_MS = 8000
const MAX_SAMPLE_BYTES = 4 * 1024 * 1024
const AUDIO_TYPES = 'audio/*,.m4a,.flac,.webm'
const model = ref<VoiceprintState>()
const samples = shallowRef<File[]>([])
const candidate = shallowRef<File>()
const consent = ref(false)
const feedback = ref('')
const error = ref('')
const loading = ref(false)
const recording = ref<RecordingTarget>()
const microphone = typeof navigator.mediaDevices?.getUserMedia === 'function' && typeof MediaRecorder !== 'undefined'
const busy = computed(() => loading.value || Boolean(recording.value))
let controller: AbortController | undefined
let liveRecorder: MediaRecorder | undefined
let activeStream: MediaStream | undefined
let stopTimer: ReturnType<typeof setTimeout> | undefined
let captureVersion = 0
let nextFile = 0
let disposed = false

function discardRecording() {
  captureVersion++
  clearTimeout(stopTimer)
  if (liveRecorder) {
    liveRecorder.ondataavailable = liveRecorder.onstop = liveRecorder.onerror = null
    if (liveRecorder.state !== 'inactive') liveRecorder.stop()
    liveRecorder = undefined
  }
  activeStream?.getTracks().forEach(track => track.stop())
  activeStream = undefined
  recording.value = undefined
}

function acceptSample(target: RecordingTarget, file: File) {
  feedback.value = ''
  error.value = ''
  if (!file.size) {
    error.value = '没有录到音频，请重试。'
    return
  }
  if (file.size > MAX_SAMPLE_BYTES) {
    error.value = '单段音频不能超过 4 MiB，请使用较短录音。'
    return
  }
  if (target === 'enroll' && consent.value && samples.value.length < SAMPLE_COUNT) {
    samples.value = [...samples.value, file]
  } else if (target === 'verify') candidate.value = file
}

function selectFile(target: RecordingTarget, event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) acceptSample(target, file)
}

async function record(target: RecordingTarget) {
  if (recording.value === target) {
    if (liveRecorder && liveRecorder.state !== 'inactive') liveRecorder.stop()
    else discardRecording() // 也可取消尚未获得授权的录音。
    return
  }
  if (busy.value || !model.value?.available || (target === 'enroll' && !consent.value)) return
  const version = ++captureVersion
  feedback.value = ''
  error.value = ''
  recording.value = target
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    if (version !== captureVersion) {
      stream.getTracks().forEach(track => track.stop())
      return
    }
    activeStream = stream
    const recorder = new MediaRecorder(stream)
    liveRecorder = recorder
    const chunks: Blob[] = []
    recorder.ondataavailable = event => { if (event.data.size) chunks.push(event.data) }
    recorder.onerror = () => {
      if (version !== captureVersion) return
      discardRecording()
      error.value = '录音失败，请重试或选择现有文件。'
    }
    recorder.onstop = () => {
      if (version !== captureVersion) return
      discardRecording()
      const extension = recorder.mimeType.includes('mp4') ? 'm4a'
        : recorder.mimeType.includes('ogg') ? 'ogg' : 'webm'
      acceptSample(target, new File(chunks, 'voice-' + ++nextFile + '.' + extension, { type: recorder.mimeType }))
    }
    recorder.start()
    stopTimer = setTimeout(() => { if (recorder.state !== 'inactive') recorder.stop() }, RECORDING_LIMIT_MS)
  } catch {
    if (version !== captureVersion) return
    discardRecording()
    error.value = '无法启动麦克风，请检查权限，或选择现有文件。'
  }
}

async function task(operation: (signal: AbortSignal) => Promise<void>) {
  if (busy.value || disposed) return
  loading.value = true
  error.value = ''
  feedback.value = ''
  const active = new AbortController()
  controller = active
  try { await operation(active.signal) }
  catch (failure) {
    if (!active.signal.aborted) error.value = (failure as Error).message
  } finally {
    if (controller === active) {
      controller = undefined
      if (!disposed) loading.value = false
    }
  }
}

async function refresh(signal: AbortSignal) {
  model.value = await getVoiceprintState(signal)
}

async function enroll(signal: AbortSignal) {
  if (!consent.value || samples.value.length !== SAMPLE_COUNT || !model.value?.available) return
  try {
    model.value = await enrollVoiceprint(samples.value, signal)
    feedback.value = '声纹已登记。'
    consent.value = false
    samples.value = []
  } catch (failure) {
    // Only the rejected clip is removed. Drafts stay in this tab, never in browser storage.
    if (failure instanceof SpeakerRequestError && failure.sampleIndex) {
      const failed = failure.sampleIndex - 1
      samples.value = samples.value.filter((_, index) => index !== failed)
    }
    throw failure
  }
}

async function verify(signal: AbortSignal) {
  if (!candidate.value || !model.value?.enrolled || !model.value.available) return
  try {
    const result = await verifyVoiceprint(candidate.value, signal)
    feedback.value = ({
      match: '与已登记声纹匹配。',
      no_match: '与已登记声纹不匹配。',
      too_short: '有效说话时间太短，请录一段更长、更清晰的样本。',
    })[result.status] || '无法判断是否匹配，请重试。'
  } finally { candidate.value = undefined }
}

async function remove(signal: AbortSignal) {
  if (!model.value?.enrolled) return
  model.value = await deleteVoiceprint(signal)
  samples.value = []
  candidate.value = undefined
  consent.value = false
  feedback.value = '已删除已登记声纹。'
}

watch(consent, enabled => {
  if (!enabled) {
    if (recording.value === 'enroll') discardRecording()
    samples.value = []
  }
})
onMounted(() => task(refresh))
onBeforeUnmount(() => {
  disposed = true
  discardRecording()
  controller?.abort()
  samples.value = []
  candidate.value = undefined
})
</script>

<template>
  <p>声纹可用于本人验证和可选的实时对话过滤，不用于登录或代替身份认证。登记、验证不会保存原始录音；退出本页会清空留在当前页面的录音样本。</p>
  <p v-if="model" role="status">
    {{ model.enrolled ? '已登记声纹' : '尚未登记声纹' }} · {{ model.available ? '声纹服务可用' : '声纹服务未就绪' }}
  </p>
  <p v-else-if="loading" role="status">正在读取声纹状态…</p>
  <button type="button" :disabled="busy" @click="task(refresh)">刷新声纹状态</button>
  <p v-if="feedback" role="status">{{ feedback }}</p>
  <p v-if="error" class="error" role="alert">{{ error }}</p>

  <form @submit.prevent="task(enroll)">
    <h2>{{ model?.enrolled ? '重新登记' : '登记本人声纹' }}</h2>
    <p>录制三段单人语音，每段建议 3–8 秒，麦克风到 8 秒自动停止；上传文件每段最多 20 秒。不要提交他人录音。</p>
    <label><input v-model="consent" type="checkbox" :disabled="loading || !model?.available">
      我同意 Studio 为本人验证处理这些录音并加密保存声纹模板。
    </label>
    <template v-if="consent">
      <label>添加登记样本（{{ samples.length }}/{{ SAMPLE_COUNT }}）
        <input type="file" :accept="AUDIO_TYPES" :disabled="busy || samples.length >= SAMPLE_COUNT"
          @change="selectFile('enroll', $event)">
      </label>
      <button v-if="microphone" type="button"
        :disabled="loading || (recording === 'verify') || samples.length >= SAMPLE_COUNT"
        @click="record('enroll')">{{ recording === 'enroll' ? '结束本段录音' : '录制登记样本' }}</button>
      <ol v-if="samples.length">
        <li v-for="(sample, index) in samples" :key="index">{{ sample.name }}
          <button type="button" :disabled="busy" :aria-label="'移除样本 ' + (index + 1)"
            @click="samples = samples.filter((_, position) => position !== index)">移除</button>
        </li>
      </ol>
      <button :disabled="busy || !model?.available || samples.length !== SAMPLE_COUNT">
        {{ model?.enrolled ? '替换本人声纹' : '登记声纹' }}
      </button>
    </template>
  </form>

  <form v-if="model?.enrolled" @submit.prevent="task(verify)">
    <h2>验证本人声纹</h2>
    <p>使用没有参与登记的另一段本人录音。</p>
    <label>选择验证音频<input type="file" :accept="AUDIO_TYPES"
      :disabled="busy || !model.available" @change="selectFile('verify', $event)"></label>
    <button v-if="microphone" type="button"
      :disabled="loading || !model.available || recording === 'enroll'" @click="record('verify')">
      {{ recording === 'verify' ? '结束验证录音' : '录制验证音频' }}
    </button>
    <small v-if="candidate">待验证：{{ candidate.name }}</small>
    <button :disabled="busy || !model.available || !candidate">验证声纹</button>
  </form>
  <template v-if="model?.enrolled">
    <h2>删除登记</h2>
    <p>删除后，后续声纹验证不再使用这个模板，已开始的回复不受影响。</p>
    <button type="button" :disabled="busy" @click="task(remove)">删除声纹</button>
  </template>
  <small v-if="!microphone">浏览器麦克风不可用，可在本机或 HTTPS 地址访问，也可以选择自己的音频文件。</small>
</template>
