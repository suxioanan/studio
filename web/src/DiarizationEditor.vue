<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { registerVoicePlayer } from './voiceCommandTools'
import type { SpeakerSegment } from './speakerApi'
import { anonymousSpeaker, speakerLabel, timelineTime, transcriptFile, type TranscriptFormat, UNKNOWN_SPEAKER } from './diarizationTranscript'

const props = defineProps<{ segments: SpeakerSegment[], audioFile?: File }>()
const rows = ref<SpeakerSegment[]>([])
const editing = ref<number | null>(null)
const fromSpeaker = ref(''), intoSpeaker = ref('')
const notice = ref(''), playbackNotice = ref('')
const audioUrl = ref('')
const player = ref<HTMLAudioElement>()
const downloads = new Map<string, ReturnType<typeof setTimeout>>()

const knownSpeakers = computed(() => [...new Set(rows.value.map(row => row.speaker))]
  .filter(value => value !== UNKNOWN_SPEAKER)
  .sort((a, b) => Number(a.substring(8)) - Number(b.substring(8))))
const speakerOptions = computed(() => [...knownSpeakers.value, UNKNOWN_SPEAKER])
const hasEdits = computed(() => {
  const originals = originalRows()
  return rows.value.some((row, index) => row.speaker !== originals[index]?.speaker || row.text !== originals[index]?.text)
})

function originalRows() {
  return props.segments.map(({ speaker, start, end, text }) => ({
    speaker: anonymousSpeaker(speaker), start, end, text,
  })).sort((a, b) => a.start - b.start || a.end - b.end)
}

function reset() {
  rows.value = originalRows()
  editing.value = null
  fromSpeaker.value = ''
  intoSpeaker.value = ''
  notice.value = ''
}

watch(() => props.segments, reset, { immediate: true })
watch(knownSpeakers, values => {
  if (!values.includes(fromSpeaker.value)) fromSpeaker.value = ''
  if (!values.includes(intoSpeaker.value)) intoSpeaker.value = ''
})

watch(() => props.audioFile, (file, _previous, onCleanup) => {
  playbackNotice.value = ''
  const url = file ? URL.createObjectURL(file) : ''
  audioUrl.value = url
  onCleanup(() => { if (url) URL.revokeObjectURL(url) })
}, { immediate: true })

let dropVoicePlayer: (() => void) | undefined
onMounted(() => {
  dropVoicePlayer = registerVoicePlayer(async index => {
    const row = rows.value[index - 1], url = audioUrl.value
    if (!row) return { message: '当前转录没有第 ' + index + ' 段。' }
    if (!url) return { message: '请先打开有原音的转录结果。' }
    async function play() { return audioUrl.value === url && rows.value[index-1] === row && await playFrom(row.start) }
    if (await play()) return { message: '正在播放第 ' + index + ' 段。' }
    return { message: '没有开始播放，可点击下方按钮重试。',
      retry: async () => await play() ? '正在播放第 ' + index + ' 段。' : '未播放，请检查原录音和时间点。' }
  })
})
onBeforeUnmount(() => {
  dropVoicePlayer?.()
  player.value?.pause()
  for (const [url, timer] of downloads) {
    clearTimeout(timer)
    URL.revokeObjectURL(url)
  }
  downloads.clear()
})

function mergeSpeakers() {
  if (fromSpeaker.value === intoSpeaker.value || !knownSpeakers.value.includes(fromSpeaker.value)
      || !knownSpeakers.value.includes(intoSpeaker.value)) return
  const source = fromSpeaker.value, target = intoSpeaker.value
  let changed = 0
  for (const row of rows.value) {
    if (row.speaker === source) { row.speaker = target; changed++ }
  }
  fromSpeaker.value = ''
  intoSpeaker.value = ''
  notice.value = '已将 ' + speakerLabel(source) + ' 的 ' + changed + ' 段并入 ' + speakerLabel(target) + '。时间与文字不变。'
}

function restore() {
  if (window.confirm('放弃文字和说话人修改，恢复本次原始转录结果？')) {
    reset()
    notice.value = '已恢复本次原始转录结果。'
  }
}

async function playFrom(start: number) {
  const current = player.value, url = audioUrl.value
  if (!current || !url) return false
  playbackNotice.value = ''
  try {
    current.currentTime = Number.isFinite(current.duration) ? Math.min(start, current.duration) : start
    await current.play()
    return true
  } catch {
    if (current === player.value && url === audioUrl.value) {
      playbackNotice.value = current.error ? '浏览器不能播放此音频。仍可编辑和导出文字。' : '暂时无法自动播放，请使用音频播放器重试。'
    }
  }
  return false
}

async function copy() {
  try {
    await navigator.clipboard.writeText(transcriptFile(rows.value, 'txt').content)
    notice.value = '已复制编辑后的分段。'
  } catch {
    notice.value = '未能复制，请使用导出。'
  }
}

function download(format: TranscriptFormat) {
  const { content, mime } = transcriptFile(rows.value, format)
  const url = URL.createObjectURL(new Blob([content], { type: mime }))
  const link = document.createElement('a')
  link.href = url
  link.download = 'studio-voice.' + format
  link.click()
  downloads.set(url, setTimeout(() => {
    URL.revokeObjectURL(url)
    downloads.delete(url)
  }, 30_000))
}
</script>

<template>
  <p v-if="!rows.length" role="status">没有检测到可转录的说话片段。</p>
  <div v-else class="editor" role="region" aria-label="分角色转录编辑器">
    <h2>分角色转录</h2>
    <p class="context">编辑只保存在当前页面。离开、换文件或重新转录前，请先导出。说话人标签仅用于本次转录。</p>
    <audio v-if="audioUrl" ref="player" :src="audioUrl" controls preload="metadata" aria-label="原始音频"
      @error="playbackNotice = '浏览器不能播放此音频。仍可编辑和导出文字。'"></audio>
    <p v-if="playbackNotice" role="status">{{ playbackNotice }}</p>
    <details v-if="knownSpeakers.length >= 2" class="merge">
      <summary>合并说话人标签</summary>
      <p>将两组标签合为一组，不合并文字或时间段。未确定的片段可以单独改标签。</p>
      <div class="controls">
        <label>将
          <select v-model="fromSpeaker" aria-label="被合并的说话人">
            <option value="">选择说话人</option>
            <option v-for="speaker in knownSpeakers" :key="speaker" :value="speaker" :disabled="speaker === intoSpeaker">{{ speakerLabel(speaker) }}</option>
          </select>
        </label>
        <label>并入
          <select v-model="intoSpeaker" aria-label="保留的说话人">
            <option value="">选择说话人</option>
            <option v-for="speaker in knownSpeakers" :key="speaker" :value="speaker" :disabled="speaker === fromSpeaker">{{ speakerLabel(speaker) }}</option>
          </select>
        </label>
        <button type="button" :disabled="!fromSpeaker || !intoSpeaker || fromSpeaker === intoSpeaker" @click="mergeSpeakers">合并标签</button>
      </div>
    </details>
    <ol aria-label="分角色转录结果">
      <li v-for="(row, index) in rows" :key="index">
        <div class="controls">
          <strong>{{ speakerLabel(row.speaker) }}</strong>
          <button type="button" class="timestamp" :disabled="!audioUrl"
            :aria-label="'从时间戳播放第 ' + (index + 1) + ' 段'"
            @click="playFrom(row.start)">{{ timelineTime(row.start) }}–{{ timelineTime(row.end) }}</button>
          <select v-model="row.speaker" :aria-label="'第 ' + (index + 1) + ' 段说话人'" @change="notice = ''">
            <option v-for="speaker in speakerOptions" :key="speaker" :value="speaker">{{ speakerLabel(speaker) }}</option>
          </select>
          <button type="button" :aria-expanded="editing === index" :aria-controls="'transcript-text-' + index"
            @click="editing = editing === index ? null : index">{{ editing === index ? '完成' : '编辑文字' }}</button>
        </div>
        <textarea v-if="editing === index" :id="'transcript-text-' + index" v-model="row.text" rows="3"
          :aria-label="'第 ' + (index + 1) + ' 段文字'" spellcheck="false" @input="notice = ''"></textarea>
        <p v-else :id="'transcript-text-' + index" class="transcript-text output">{{ row.text }}</p>
      </li>
    </ol>
    <div class="controls">
      <button type="button" @click="copy">复制分段</button>
      <button type="button" @click="download('txt')">导出 TXT</button>
      <button type="button" @click="download('srt')">导出 SRT</button>
      <button type="button" @click="download('vtt')">导出 VTT</button>
      <button type="button" @click="download('json')">导出 JSON</button>
      <button v-if="hasEdits" type="button" @click="restore">恢复原始结果</button>
    </div>
    <p v-if="notice" role="status">{{ notice }}</p>
  </div>
</template>

<style scoped>
.editor { margin-top: 1.25rem; border-top: 1px solid #36494c; }
.editor h2 { font-size: 1.15rem; }
.context, .merge p { color: #abc1c4; }
.merge { margin: .8rem 0; }
.merge summary { cursor: pointer; width: fit-content; }
.controls { display: flex; align-items: center; flex-wrap: wrap; gap: .4rem .65rem; }
.merge label { margin: 0; }
.merge .controls { align-items: end; }
.editor ol { padding-inline-start: 1.35rem; }
.editor li { padding: .65rem 0; border-bottom: 1px solid #36494c; }
.transcript-text { white-space: pre-wrap; margin: .45rem 0; min-height: 1.5em; }
.timestamp { font-variant-numeric: tabular-nums; }
</style>
