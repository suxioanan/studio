<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { registerVoicePlayer } from './voiceCommandTools'
import SubtitleVersionsPanel from './SubtitleVersionsPanel.vue'
import { timelineTime, subtitleTime, subtitleLines } from './diarizationTranscript'

type Cue = { start: number, end: number, text: string }
type Draft = { id: number, start: number | string, end: number | string, text: string, speaker: string }
type Format = 'srt' | 'vtt' | 'txt' | 'json'
const props = defineProps<{ jobId: string, result: { text: string, segments: Cue[], cues?: Cue[], subtitle_timing?: string }, original?: File }>()
const SIZE = 25
let serial = 0
const rows = ref<Draft[]>([]), page = ref(0)
const source = shallowRef<File>(), player = ref<HTMLAudioElement>(), audio = ref('')
const error = ref(''), note = ref('')
const from = ref(''), into = ref('')
const names = Array.from({length: 8}, (_, i) => '说话人 ' + (i+1))
const used = computed(() => [...new Set(rows.value.map(row => row.speaker).filter(Boolean))])
const pages = computed(() => Math.max(1, Math.ceil(rows.value.length / SIZE)))
const shown = computed(() => rows.value.slice(page.value * SIZE, (page.value + 1) * SIZE))
const downloads = new Map<string, ReturnType<typeof setTimeout>>()
const quality = computed(() => props.result.subtitle_timing === 'model_segments' ? '使用转写模型的分段时间戳。'
  : props.result.subtitle_timing === 'mixed' ? '部分字幕只有粗时间范围，请听原音校对。' : '结果只有粗分段时间戳，可手动校对。')

function valid(row: {start: unknown, end: unknown}) {
  return typeof row.start === 'number' && typeof row.end === 'number' && Number.isFinite(row.start)
    && Number.isFinite(row.end) && row.start >= 0 && row.end > row.start && row.end <= 1800
}

const versionCues = computed(() => rows.value.every(valid) ? rows.value.map(row => ({
  start: Number(row.start), end: Number(row.end), text: row.text, speaker: row.speaker,
})) : null)

function applyVersion(cues: (Cue & { speaker: string })[]) {
  rows.value = cues.map(row => ({ ...row, id: serial++ }))
  page.value = 0
  from.value = into.value = ''
  note.value = error.value = ''
}

watch(() => props.result, value => {
  rows.value = (value.cues ?? value.segments).filter(row => row.text.trim() && valid(row))
    .map(row => ({ ...row, id: serial++, speaker: '' }))
  page.value = 0
  source.value = undefined
  error.value = note.value = ''
  from.value = into.value = ''
}, { immediate: true })

watch(() => source.value ?? props.original, (file, _before, cleanup) => {
  const url = file ? URL.createObjectURL(file) : ''
  audio.value = url
  cleanup(() => { if (url) URL.revokeObjectURL(url) })
}, { immediate: true })

let dropVoicePlayer: (() => void) | undefined
onMounted(() => {
  dropVoicePlayer = registerVoicePlayer(async index => {
    const row = rows.value[index - 1], url = audio.value
    if (!row) return { message: '当前字幕没有第 ' + index + ' 段。' }
    if (!url) return { message: '请先为当前字幕选择原录音。' }
    async function play() { return audio.value === url && rows.value[index-1] === row && await seek(row) }
    if (await play()) return { message: '正在播放第 ' + index + ' 段。' }
    return { message: '没有开始播放，可点击下方按钮重试。',
      retry: async () => await play() ? '正在播放第 ' + index + ' 段。' : '未播放，请检查原录音和时间点。' }
  })
})
onBeforeUnmount(() => {
  dropVoicePlayer?.()
  player.value?.pause()
  downloads.forEach((timer, url) => { clearTimeout(timer); URL.revokeObjectURL(url) })
})

function attach(event: Event) {
  const input = event.target as HTMLInputElement
  source.value = input.files?.[0]
  input.value = ''
  error.value = ''
}

async function seek(row: Draft) {
  const element = player.value
  if (!element || typeof row.start !== 'number' || row.start < 0) return false
  error.value = ''
  try {
    if (Number.isFinite(element.duration) && row.start >= element.duration) {
      error.value = '时间点超出录音长度，请确认选择的是原文件。'
      return false
    }
    element.currentTime = row.start
    await element.play()
    return true
  } catch { if (element === player.value) error.value = '浏览器无法播放此音频，仍可校对和导出。' }
  return false
}

function add(row?: Draft) {
  if (rows.value.length >= 2000) return
  const index = row ? rows.value.findIndex(value => value.id === row.id) + 1 : rows.value.length
  const at = Number(row?.end ?? rows.value.at(-1)?.end ?? 0)
  const start = Number.isFinite(at) ? Math.max(0, at) : 0
  rows.value.splice(index, 0, { id: serial++, start, end: Math.min(1800, start+2), text: '', speaker: row?.speaker ?? '' })
  page.value = Math.floor(index / SIZE)
}

function remove(row: Draft) {
  rows.value = rows.value.filter(value => value.id !== row.id)
  page.value = Math.min(page.value, pages.value-1)
}

function merge() {
  if (!from.value || !into.value || from.value === into.value || !used.value.includes(from.value)) return
  for (const row of rows.value) if (row.speaker === from.value) row.speaker = into.value
  from.value = into.value = ''
  note.value = '已合并匿名标签，跨页字幕也一并更新。'
}

function download(kind: Format) {
  error.value = ''
  const included = rows.value.filter(row => row.text.trim())
  if (!included.length) { error.value = '没有可导出的字幕。'; return }
  if (included.some(row => !valid(row))) { error.value = '字幕时间无效：结束应晚于开始，且在 0 到 1800 秒之间。'; return }
  const cues = included.map(row => ({
    start: Number(row.start), end: Number(row.end), text: row.text.trim(), ...(row.speaker ? { speaker: row.speaker } : {}),
  })).sort((a, b) => a.start-b.start || a.end-b.end)
  const label = (row: typeof cues[number]) => row.speaker ? row.speaker + '：' + row.text : row.text
  const vtt = kind === 'vtt', separator = vtt ? '.' : ','
  const content = kind === 'json' ? JSON.stringify({ text: cues.map(row => row.text).join('\n'), cues }, null, 2)
    : kind === 'txt' ? cues.map(row => timelineTime(row.start) + '–' + timelineTime(row.end) + ' ' + label(row)).join('\n')
    : (vtt ? 'WEBVTT\n\n' : '') + cues.map((row, i) => {
      const start = Math.round(row.start * 1000), end = Math.max(start+1, Math.round(row.end*1000))
      return (vtt ? '' : String(i+1)+'\n') + subtitleTime(start, separator) + ' --> '
        + subtitleTime(end, separator) + '\n' + subtitleLines(label(row))
    }).join('\n\n') + '\n'
  const mime = { json: 'application/json', txt: 'text/plain', srt: 'application/x-subrip', vtt: 'text/vtt' }[kind]
  const url = URL.createObjectURL(new Blob([content], { type: mime + ';charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = 'studio-transcription.' + kind
  link.click()
  downloads.set(url, setTimeout(() => { URL.revokeObjectURL(url); downloads.delete(url) }, 1000))
}
</script>

<template>
  <section aria-label="转录结果">
    <h2>字幕校对</h2>
    <p>{{ quality }} 修改不会改写原始转录。切换任务或离开前，请保存草稿或导出。</p>
    <details v-if="result.text"><summary>查看原始转录全文</summary><p class="original">{{ result.text }}</p></details>
    <label>选择原录音（只在浏览器内播放）<input type="file" accept="audio/*,.m4a,.flac,.webm" @change="attach"></label>
    <p v-if="!audio">任务完成后服务端不留录音；重开页面，可选择原文件继续校对。</p>
    <audio v-if="audio" ref="player" :src="audio" controls preload="metadata" aria-label="原录音"
      @error="error = '此音频无法在浏览器播放，仍可校对和导出。'"></audio>
    <SubtitleVersionsPanel :job-id="jobId" :cues="versionCues" @apply="applyVersion" />
    <p>匿名说话人标签由你手动分配，系统不会跨段猜测身份。</p>
    <div v-if="used.length > 1" class="controls">
      <label>合并匿名标签<select v-model="from"><option value="">选择</option><option v-for="name in used" :key="name">{{ name }}</option></select></label>
      <label>并入标签<select v-model="into"><option value="">选择</option><option v-for="name in names" :key="name" :disabled="name === from">{{ name }}</option></select></label>
      <button type="button" :disabled="!from || !into || from === into" @click="merge">合并说话人标签</button>
    </div>
    <ol :start="page * SIZE + 1" aria-label="字幕分段">
      <li v-for="(row, i) in shown" :key="row.id">
        <div class="controls">
          <button type="button" :disabled="!audio" :aria-label="'听第 ' + (page * SIZE + i + 1) + ' 段'"
            @click="seek(row)">▶ {{ typeof row.start === 'number' ? timelineTime(row.start) : '无效时间' }}</button>
          <label>开始（秒）<input v-model.number="row.start" type="number" step=".001" min="0" max="1800"></label>
          <label>结束（秒）<input v-model.number="row.end" type="number" step=".001" min="0" max="1800"></label>
          <label>匿名说话人<select v-model="row.speaker"><option value="">未标记</option><option v-for="name in names" :key="name">{{ name }}</option></select></label>
        </div>
        <textarea v-model="row.text" rows="2" :aria-label="'第 ' + (page * SIZE + i + 1) + ' 段字幕'"></textarea>
        <button type="button" @click="add(row)">在此段后新增</button>
        <button type="button" @click="remove(row)">移除此段</button>
      </li>
    </ol>
    <div class="controls">
      <button type="button" :disabled="page === 0" @click="page--">上一页字幕</button>
      <span>{{ page + 1 }} / {{ pages }} 页 · {{ rows.length }} 段</span>
      <button type="button" :disabled="page + 1 >= pages" @click="page++">下一页字幕</button>
      <button type="button" @click="add()">新增字幕</button>
    </div>
    <p v-if="note" role="status">{{ note }}</p><p v-if="error" class="error" role="alert">{{ error }}</p>
    <div class="controls">
      <button v-for="kind in (['srt','vtt','txt','json'] as const)" :key="kind" type="button" @click="download(kind)">导出 {{ kind.toUpperCase() }}</button>
    </div>
  </section>
</template>

<style scoped>
.controls { display: flex; align-items: end; flex-wrap: wrap; gap: .4rem .6rem; }
.controls label { margin: 0; }
input[type=number] { width: 6rem; }
textarea { width: 100%; margin: .5rem 0; }
li { padding: .6rem 0; border-bottom: 1px solid #36494c; }
.original { white-space: pre-wrap; }
</style>
