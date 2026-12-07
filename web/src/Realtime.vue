<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

defineEmits<{ 'configure-voice': [] }>()

const active = ref(false), error = ref(''), final = ref(''), partial = ref('')
const inputStatus = ref('')
const canStopReply = ref(false), manualInterrupt = ref(false)
const answer = ref(''), preparingReply = ref(false), enabled = ref(false), model = ref(''), mode = ref('dialog')
const timing = ref<Record<string, number>>({})
const playbackTiming = ref<{ scheduledMs: number, outputEstimateMs: number | null }>()
const stopTiming = ref<{ ms: number, sources: number }>()
const timingRows = computed(() => {
  const marks = timing.value
  const span = (end: string, start: string) => marks[end] !== undefined && marks[start] !== undefined
    ? Math.round(marks[end] - marks[start]) : undefined
  return [
    ['VAD 尾段', marks.vad_tail_ms],
    ['ASR 排队', span('asr_start', 'asr_queued')],
    ['ASR 推理', span('asr_text', 'asr_start')],
    ['LLM 首词', span('llm_first_text', 'llm_request')],
    ['首词至首短语', span('first_phrase', 'llm_first_text')],
    ['TTS 排队', span('tts_start', 'tts_queued')],
    ['TTS 合成', span('tts_audio', 'tts_start')],
    ['断句至首段发送', marks.pcm_sent],
  ].filter(([, value]) => value !== undefined)
})
const microphone = Boolean(navigator.mediaDevices?.getUserMedia)
let socket: WebSocket | undefined
let capture: AudioContext | undefined
let playback: AudioContext | undefined
let tracks: MediaStream | undefined
let position = 0
const playing = new Map<AudioBufferSourceNode, { start: number, end: number }>()
let firstPcm = true
let pendingReply = ''
let replyComplete = false
let receivedChunks = 0
let stopMeasurement = 0
let currentTurn = 0
let mutedTurn: number | undefined
let playbackGuard = false
let expectsReply = false

onMounted(async () => {
  try {
    const response = await fetch('/api/realtime/status')
    if (response.ok) ({ enabled: enabled.value, model: model.value } = await response.json())
  } catch { error.value = '读取实时服务状态失败' }
})

function reportPlayback(active: boolean) {
  if (playbackGuard && socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ type: 'playback', active, turn: currentTurn }))
  }
}

function stopPlayback(measure = false) {
  const number = ++stopMeasurement
  const received = performance.now()
  const sources = Array.from(playing.entries())
  const current = playback?.currentTime ?? 0
  const audible = sources.filter(([, range]) => range.start <= current && current < range.end)
  const tracked = new Set(audible.map(([source]) => source))
  if (measure && tracked.size) {
    for (const source of tracked) {
      source.addEventListener('ended', () => {
        tracked.delete(source)
        if (!tracked.size && number === stopMeasurement) {
          stopTiming.value = { ms: performance.now() - received, sources: sources.length }
        }
      }, { once: true })
    }
  }
  for (const [source] of sources) source.stop()
  playing.clear()
  if (sources.length) reportPlayback(false)
  position = 0
}

function interruptReply() {
  if (!manualInterrupt.value || !canStopReply.value || socket?.readyState !== WebSocket.OPEN) return
  mutedTurn = currentTurn
  stopPlayback()
  canStopReply.value = false
  preparingReply.value = false
  pendingReply = ''
  inputStatus.value = '已打断，请继续说话。'
  socket.send(JSON.stringify({ type: 'interrupt', turn: currentTurn }))
}

function close(drainAudio = false) {
  socket?.close()
  socket = undefined
  tracks?.getTracks().forEach(track => track.stop())
  tracks = undefined
  if (capture) void capture.close()
  capture = undefined
  if (!drainAudio) stopPlayback()
  else answer.value += pendingReply
  preparingReply.value = false
  pendingReply = ''
  inputStatus.value = ''
  canStopReply.value = false
  active.value = false
}

function play(raw: ArrayBuffer) {
  if (!playback) return
  const received = performance.now()
  const values = new Int16Array(raw)
  const buffer = playback.createBuffer(1, values.length, 24000)
  buffer.copyToChannel(Float32Array.from(values, sample => sample / 32768), 0)
  const source = playback.createBufferSource()
  source.buffer = buffer
  source.connect(playback.destination)
  position = Math.max(position, playback.currentTime + 0.02)
  source.start(position)
  receivedChunks++
  canStopReply.value = true
  if (firstPcm) {
    const output = playback.getOutputTimestamp?.()
    const outputEstimate = output?.performanceTime && output.contextTime !== undefined
      ? output.performanceTime + (position - output.contextTime) * 1000 - received : null
    playbackTiming.value = {
      scheduledMs: (position - playback.currentTime) * 1000 + performance.now() - received,
      outputEstimateMs: outputEstimate !== null ? Math.max(0, outputEstimate) : null,
    }
    firstPcm = false
    answer.value += pendingReply
    pendingReply = ''
    preparingReply.value = false
  }
  if (!playing.size) reportPlayback(true)
  playing.set(source, { start: position, end: position + buffer.duration })
  position += buffer.duration
  source.onended = () => {
    if (playing.delete(source) && !playing.size) {
      reportPlayback(false)
      if (replyComplete) canStopReply.value = false
    }
  }
}

async function connect() {
  stopPlayback()
  error.value = ''
  inputStatus.value = ''
  partial.value = final.value = answer.value = ''
  preparingReply.value = false
  pendingReply = ''
  replyComplete = false
  receivedChunks = 0
  timing.value = {}
  playbackTiming.value = stopTiming.value = undefined
  firstPcm = true
  currentTurn = 0
  mutedTurn = undefined
  canStopReply.value = false
  manualInterrupt.value = false
  playbackGuard = false
  expectsReply = false
  playback ??= new AudioContext()
  await playback.resume()
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
  const path = mode.value === 'dialog' ? '/v1/realtime' : '/v1/audio/transcriptions/realtime'
  const connection = new WebSocket(protocol + '//' + location.host + path)
  socket = connection
  connection.binaryType = 'arraybuffer'
  connection.onclose = () => {
    if (socket === connection) {
      error.value ||= replyComplete
        ? '实时连接已断开，已收到的回复音频会继续播完。'
        : '实时连接已断开。已收到的音频会继续播放，后续语音可能未送达。'
      close(true)
    }
  }
  await new Promise<void>((resolve, reject) => {
    connection.onerror = () => reject(new Error('无法连接实时服务'))
    const timer = setTimeout(() => reject(new Error('实时连接超时')), 5000)
    connection.onmessage = event => {
      if (socket !== connection) return
      if (typeof event.data !== 'string') {
        if (mutedTurn !== currentTurn) play(event.data)
        return
      }
      const message = JSON.parse(event.data)
      if (message.type === 'ready') {
        clearTimeout(timer)
        playbackGuard = message.playback_guard === true
        expectsReply = message.llm === true
        manualInterrupt.value = message.button_interrupt === true
        active.value = true
        resolve()
      } else if (message.type === 'speech.start') {
        stopPlayback(true)
        currentTurn = message.turn
        mutedTurn = undefined
        canStopReply.value = false
        inputStatus.value = '正在听…'
        firstPcm = true
        timing.value = {}
        playbackTiming.value = undefined
        partial.value = answer.value = ''
        preparingReply.value = false
        pendingReply = ''
        replyComplete = false
        receivedChunks = 0
      } else if (message.type === 'reply.interrupted') {
        if (message.turn === mutedTurn && message.status === 'ignored') mutedTurn = undefined
      } else if (typeof message.turn === 'number' && (message.turn !== currentTurn || message.turn === mutedTurn)) return
      else if (message.type === 'speech.end') inputStatus.value = '正在识别语音…'
      else if (message.type === 'metrics.turn') timing.value = message.timings_ms
      else if (message.type === 'transcript.partial') partial.value = message.text
      else if (message.type === 'transcript.final') {
        final.value += (final.value ? '\n' : '') + message.text
        partial.value = ''
        canStopReply.value = expectsReply && Boolean(message.text)
        inputStatus.value = expectsReply && message.text ? '正在等待模型回复…' : ''
      } else if (message.type === 'reply.delta') {
        inputStatus.value = ''
        if (firstPcm) {
          pendingReply += message.text
          preparingReply.value = true
        } else {
          answer.value += message.text
        }
      } else if (message.type === 'reply.done') {
        replyComplete = true
        if (!playing.size) canStopReply.value = false
        if (typeof message.audio_chunks === 'number' && receivedChunks !== message.audio_chunks) {
          error.value = '语音片段未完整接收，已收到的音频会继续播放。'
        }
      } else if (message.type === 'error') {
        answer.value += pendingReply
        pendingReply = ''
        preparingReply.value = false
        inputStatus.value = ''
        canStopReply.value = playing.size > 0
        error.value = message.message
      }
    }
  })
}

function send(frame: Float32Array) {
  if (socket?.readyState !== WebSocket.OPEN) return
  if (socket.bufferedAmount > 32768) throw new Error('实时连接拥堵')
  const pcm = new Int16Array(512)
  frame.forEach((value, index) => { pcm[index] = Math.round(Math.max(-1, Math.min(1, value)) * 32767) })
  socket.send(pcm.buffer)
}

async function testFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  try {
    if (file.size > 100 * 1024 * 1024) throw new Error('音频文件过大')
    close()
    await connect()
    const connection = socket
    const context = new AudioContext({ sampleRate: 16000 })
    try {
      const decoded = await context.decodeAudioData(await file.arrayBuffer())
      if (decoded.duration > 120) throw new Error('请选择不超过 120 秒的音频')
      const mix = new OfflineAudioContext(1, decoded.length, 16000)
      const source = mix.createBufferSource()
      source.buffer = decoded
      source.connect(mix.destination)
      source.start()
      const samples = (await mix.startRendering()).getChannelData(0)
      for (let i = 0; socket === connection && i < samples.length; i += 512) {
        send(samples.subarray(i, i + 512))
        await new Promise(resolve => setTimeout(resolve, 32))
      }
      if (socket === connection) connection?.send(JSON.stringify({ type: 'commit' }))
    } finally {
      await context.close()
    }
  } catch (failure) { error.value = (failure as Error).message; close() }
  finally { input.value = '' }
}

async function startMic() {
  try {
    const context = new AudioContext({ sampleRate: 16000 })
    capture = context
    await Promise.all([context.resume(), connect()])
    const connection = socket
    inputStatus.value = '正在启用麦克风…'
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true } })
    if (socket !== connection || capture !== context) {
      stream.getTracks().forEach(track => track.stop())
      return
    }
    tracks = stream
    const source = context.createMediaStreamSource(stream)
    const processor = context.createScriptProcessor(512, 1, 1)
    processor.onaudioprocess = event => {
      try {
        send(event.inputBuffer.getChannelData(0))
        if (inputStatus.value === '正在启用麦克风…') inputStatus.value = '麦克风已开启，请说话。'
      }
      catch (failure) { error.value = (failure as Error).message + '，已收到的音频会继续播放。'; close(true) }
    }
    source.connect(processor)
    processor.connect(context.destination)
  } catch (failure) { error.value = (failure as Error).message; close() }
}

onBeforeUnmount(() => { close(); if (playback) void playback.close() })
</script>

<template>
  <p>{{ enabled ? 'LLM 已配置 · ' + model : 'LLM 待配置，可以独立使用实时转录。' }}</p>
  <button type="button" @click="$emit('configure-voice')">配置回复声音</button>
  <label>模式<select v-model="mode" :disabled="active"><option value="dialog">实时对话</option><option value="transcribe">实时转录</option></select></label>
  <button :disabled="active || !microphone" @click="startMic">开始麦克风</button>
  <button v-if="manualInterrupt" :disabled="!active || !canStopReply" @click="interruptReply">打断回复</button>
  <button :disabled="!active" @click="close()">断开</button>
  <p v-if="playbackGuard && active"><small>回复播放时，可以直接提问，或点击「打断回复」立即停播。</small></p>
  <label>使用音频文件调试<input type="file" accept="audio/*" @change="testFile"></label>
  <small v-if="!microphone">当前浏览器地址无法使用麦克风，可用音频文件或在 Mac 上打开 127.0.0.1。</small>
  <p v-if="inputStatus" role="status">{{ inputStatus }}</p>
  <p v-if="error" class="error" role="alert">{{ error }}</p>
  <p v-if="final" style="white-space: pre-wrap">{{ final }}</p>
  <p v-if="partial"><em>{{ partial }}</em></p>
  <p v-if="preparingReply" role="status">正在生成语音…</p>
  <p v-if="answer">{{ answer }}</p>
  <details v-if="timingRows.length || playbackTiming || stopTiming" open>
    <summary>实时链路计时</summary>
    <dl>
      <template v-for="[label, value] in timingRows" :key="label">
        <dt>{{ label }}</dt><dd>{{ value }} ms</dd>
      </template>
      <template v-if="playbackTiming">
        <dt>收到首段至排定播放</dt><dd>{{ Math.round(playbackTiming.scheduledMs) }} ms</dd>
        <dt v-if="playbackTiming.outputEstimateMs !== null">收到首段至设备输出估计</dt>
        <dd v-if="playbackTiming.outputEstimateMs !== null">{{ Math.round(playbackTiming.outputEstimateMs) }} ms</dd>
      </template>
      <template v-if="stopTiming">
        <dt>收到打断事件至浏览器音源结束</dt>
        <dd data-testid="playback-stop">{{ stopTiming.ms.toFixed(1) }} ms（清空 {{ stopTiming.sources }} 个音源）</dd>
      </template>
    </dl>
  </details>
</template>
