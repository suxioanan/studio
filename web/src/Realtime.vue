<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { getVoiceprintState, type VoiceprintState } from './speakerApi'

defineEmits<{ 'configure-voice': [], 'configure-speaker': [] }>()

const active = ref(false), connecting = ref(false), error = ref(''), final = ref(''), partial = ref('')
const filterSpeaker = ref(false), speakerNotice = ref(''), speakerReady = ref<VoiceprintState>()
const focusMode = ref(false), focusActive = ref(false)
const loopback = ['localhost', '[::1]', '::1'].includes(location.hostname) ||
  /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(location.hostname)
const focusStats = ref({ rejected: 0, short: 0, acknowledgement: 0, unclear: 0, interrupted: 0,
  early: 0, unavailable: 0, decisionMs: null as number | null })
const speakerStatusFailure = ref(false)
const speakerStatusRequest = new AbortController()
const roomBusy = computed(() => active.value || connecting.value)
const speakerFilterReady = computed(() => speakerReady.value?.available === true && speakerReady.value.enrolled)
let connectionVersion = 0
let disposed = false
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
  void getVoiceprintState(speakerStatusRequest.signal).then(
    state => { speakerReady.value = state },
    () => { if (!speakerStatusRequest.signal.aborted) speakerStatusFailure.value = true },
  )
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
  connectionVersion++
  const connection = socket
  socket = undefined
  connection?.close()
  connecting.value = false
  tracks?.getTracks().forEach(track => track.stop())
  tracks = undefined
  if (capture) void capture.close()
  capture = undefined
  if (!drainAudio) stopPlayback()
  else answer.value += pendingReply
  preparingReply.value = false
  pendingReply = ''
  inputStatus.value = ''
  if (!drainAudio) speakerNotice.value = ''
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
  const version = ++connectionVersion
  connecting.value = true
  const gated = mode.value === 'dialog' && filterSpeaker.value
  const focused = gated && loopback && focusMode.value
  focusActive.value = false
  focusStats.value = { rejected: 0, short: 0, acknowledgement: 0, unclear: 0, interrupted: 0,
    early: 0, unavailable: 0, decisionMs: null }
  if (gated && !speakerFilterReady.value) throw new Error('请先登记声纹并确认服务可用。')
  stopPlayback()
  error.value = ''
  inputStatus.value = ''
  speakerNotice.value = ''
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
  if (disposed || version !== connectionVersion) throw new Error('实时连接已取消')
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
  const path = mode.value === 'dialog' ? '/v1/realtime' : '/v1/audio/transcriptions/realtime'
  const connection = new WebSocket(protocol + '//' + location.host + path + (focused ? '?speaker_filter=1&speaker_focus=1' : gated ? '?speaker_filter=1' : ''))
  socket = connection
  connection.binaryType = 'arraybuffer'
  await new Promise<void>((resolve, reject) => {
    let ready = false
    const settle = (failure?: Error) => {
      clearTimeout(timer)
      if (failure) reject(failure)
      else resolve()
    }
    const timer = setTimeout(() => settle(new Error('实时连接超时')), 5000)
    connection.onerror = () => settle(new Error('无法连接实时服务'))
    connection.onclose = () => {
      if (!ready) settle(new Error(gated
        ? '实时声纹过滤未能启动，请检查声纹状态。'
        : '实时服务连接已关闭'))
      if (socket === connection) {
        if (ready) error.value ||= replyComplete
          ? '实时连接已断开，已收到的回复音频会继续播完。'
          : '实时连接已断开。已收到的音频会继续播放，后续语音可能未送达。'
        close(ready)
      }
    }
    connection.onmessage = event => {
      if (socket !== connection) return
      if (typeof event.data !== 'string') {
        if (ready && mutedTurn !== currentTurn) play(event.data)
        return
      }
      let message
      try { message = JSON.parse(event.data) }
      catch { return }
      if (!message || typeof message !== 'object' || (!ready && message.type !== 'ready')) return
      if (message.type === 'ready' && !ready) {
        if (gated && message.speaker_filter !== true) {
          settle(new Error('服务端未确认声纹过滤，已停止连接。'))
          close()
          return
        }
        if (focused && message.speaker_focus !== true) {
          settle(new Error('服务端未确认专注对话，已停止连接。'))
          close()
          return
        }
        ready = true
        focusActive.value = focused
        playbackGuard = message.playback_guard === true
        expectsReply = message.llm === true
        manualInterrupt.value = message.button_interrupt === true
        active.value = true
        connecting.value = false
        settle()
      } else if (message.type === 'speaker.rejected' && gated) {
        // 拒绝方语音不是新轮次；旧轮次的回复和音频播放不能被清空。
        const descriptions: Record<string, string> = {
          no_match: '这段声音与登记声纹不匹配，未交给助手。',
          too_short: '这段声音太短，未交给助手。请说一句较完整的话。',
          unavailable: '声纹服务不可用，这段声音未交给助手。',
          not_enrolled: '未找到本人声纹，这段声音未交给助手。',
        }
        speakerNotice.value = descriptions[message.reason] || '未能通过声纹验证，这段声音未交给助手。'
      } else if (message.type === 'focus.outcome' && focused) {
        const stats = focusStats.value
        switch (message.result) {
          case 'no_match': stats.rejected++; break
          case 'too_short': stats.short++; break
          case 'acknowledgement': stats.acknowledgement++; break
          case 'unclear': stats.unclear++; break
          case 'not_enrolled':
          case 'unavailable': stats.unavailable++; break
          case 'interrupted':
            stats.interrupted++
            if (message.early === true) stats.early++
            if (typeof message.decision_ms === 'number' && Number.isFinite(message.decision_ms)
              && message.decision_ms >= 0) stats.decisionMs = message.decision_ms
            break
        }
        if (message.input_ended === true) {
          inputStatus.value = message.result === 'stopped' ? '已停止播报。' : ''
        }
      } else if (message.type === 'speech.start') {
        speakerNotice.value = ''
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
  } catch (failure) {
    if (!disposed) { error.value = (failure as Error).message; close() }
  } finally { input.value = '' }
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
  } catch (failure) {
    if (!disposed) { error.value = (failure as Error).message; close() }
  }
}

onBeforeUnmount(() => {
  disposed = true
  speakerStatusRequest.abort()
  close()
  if (playback) void playback.close()
})
</script>

<template>
  <p>{{ enabled ? 'LLM 已配置 · ' + model : 'LLM 待配置，可以独立使用实时转录。' }}</p>
  <button type="button" @click="$emit('configure-voice')">配置回复声音</button>
  <label>模式<select v-model="mode" :disabled="roomBusy"><option value="dialog">实时对话</option><option value="transcribe">实时转录</option></select></label>
  <template v-if="mode === 'dialog'">
    <label><input v-model="filterSpeaker" type="checkbox" :disabled="roomBusy || !speakerFilterReady">只响应已登记的声音</label>
    <small v-if="speakerStatusFailure">暂时无法读取声纹状态。</small>
    <small v-else-if="speakerReady && !speakerFilterReady">
      {{ speakerReady.available ? '需要先登记本人声纹。' : '声纹服务未就绪；普通实时对话仍可用。' }}
    </small>
    <small v-else>默认关闭。开启后不匹配或太短的语音不会交给助手。</small>
    <template v-if="loopback && filterSpeaker">
      <label><input v-model="focusMode" type="checkbox" :disabled="roomBusy || !speakerFilterReady">专注对话</label>
      <small>播报中，未匹配的声音和「嗯」「好的」不会主动停播。清楚的本人停播指令可提前生效；太短时请用「打断回复」。不是身份认证。</small>
    </template>
    <button type="button" :disabled="roomBusy" @click="$emit('configure-speaker')">管理声纹</button>
  </template>
  <button :disabled="roomBusy || !microphone" @click="startMic">开始麦克风</button>
  <button v-if="manualInterrupt" :disabled="!active || !canStopReply" @click="interruptReply">打断回复</button>
  <button :disabled="!active" @click="close()">断开</button>
  <p v-if="playbackGuard && active"><small>回复播放时，可以直接提问，或点击「打断回复」立即停播。</small></p>
  <label>使用音频文件调试<input type="file" accept="audio/*" :disabled="connecting" @change="testFile"></label>
  <small v-if="!microphone">当前浏览器地址无法使用麦克风，可用音频文件或在 Mac 上打开 127.0.0.1。</small>
  <p v-if="inputStatus" role="status">{{ inputStatus }}</p>
  <p v-if="speakerNotice" role="status">{{ speakerNotice }}</p>
  <p v-if="error" class="error" role="alert">{{ error }}</p>
  <p v-if="final" style="white-space: pre-wrap">{{ final }}</p>
  <p v-if="partial"><em>{{ partial }}</em></p>
  <p v-if="preparingReply" role="status">正在生成语音…</p>
  <p v-if="answer">{{ answer }}</p>
  <details v-if="focusActive" open>
    <summary>专注对话验收（本次会话）</summary>
    <dl>
      <dt>拒绝的未匹配语音</dt><dd data-testid="focus-rejected">{{ focusStats.rejected }}</dd>
      <dt>忽略的简短应声</dt><dd data-testid="focus-ack">{{ focusStats.acknowledgement }}</dd>
      <dt>未判断为插话</dt><dd>{{ focusStats.unclear }}</dd>
      <dt>太短，无法判断</dt><dd>{{ focusStats.short }}</dd>
      <dt>声纹或识别服务不可用</dt><dd>{{ focusStats.unavailable }}</dd>
      <dt>确认插话</dt><dd data-testid="focus-interrupted">{{ focusStats.interrupted }}（提前 {{ focusStats.early }}）</dd>
      <template v-if="focusStats.decisionMs !== null">
        <dt>最近一次：服务端检测语音至发出停播事件</dt>
        <dd data-testid="focus-decision">{{ focusStats.decisionMs.toFixed(1) }} ms</dd>
      </template>
    </dl>
    <small>这些是系统判定次数，不是准确率；浏览器真正清空音源的耗时见下方「实时链路计时」。</small>
  </details>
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
