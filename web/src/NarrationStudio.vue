<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowReactive, watch } from 'vue'
import { registerNarrationPause, registerVoicePlayer, voiceCommandPending } from './voiceCommandTools'
import { joinNarration, narrationPCM, splitNarration, NARRATION_TEXT_LIMIT, NARRATION_SEGMENT_TEXT_LIMIT } from './narration'

type Voice = { id: string, name: string }
type Piece = { id: number, text: string, audio: string, pcm?: ArrayBuffer, problem?: string }
const props = defineProps<{
  voices: Voice[], available: boolean, blocked: boolean,
  generate: (voice: string, text: string, language: string, signal: AbortSignal) => Promise<Blob>
}>()
const emit = defineEmits<{ running: [value: boolean] }>()
const draft = ref(''), selection = ref(''), language = ref('chinese'), gap = ref(200)
const queue = ref<Piece[]>([])
const running = ref(false), pause = ref(false), current = ref<number>()
const notice = ref(''), error = ref(''), merged = ref('')
const completed = computed(() => queue.value.filter(row => row.pcm).length)
const allDone = computed(() => queue.value.length > 0 && completed.value === queue.value.length)
const canRun = computed(() => props.available && !props.blocked && !running.value && props.voices.some(voice => voice.id === selection.value))
let controller: AbortController | undefined
let disposed = false
let nextId = 0

function clearMix() {
  if (merged.value) URL.revokeObjectURL(merged.value)
  merged.value = ''
}
function removeAudio(row: Piece) {
  if (row.audio) URL.revokeObjectURL(row.audio)
  row.audio = ''
  row.pcm = undefined
}
function resetAudio() {
  clearMix()
  queue.value.forEach(row => { removeAudio(row); row.problem = '' })
}

watch(() => props.voices.map(voice => voice.id), ids => {
  if (!ids.includes(selection.value)) selection.value = ids[0] || ''
}, { immediate: true })
watch([selection, language], () => {
  if (running.value) { pause.value = true; controller?.abort() }
  if (queue.value.length && completed.value) notice.value = '音色或语言已更换，已有分段音频已清除。'
  resetAudio()
})
watch(gap, clearMix)

function prepare() {
  if (running.value) return
  error.value = notice.value = ''
  try {
    const pieces = splitNarration(draft.value)
    if (queue.value.length && !window.confirm('重新拆分会替换当前分段和试听结果。确定继续？')) return
    resetAudio()
    queue.value = pieces.map(text => shallowReactive({ id: nextId++, text, audio: '' }) as Piece)
    notice.value = '已拆成 ' + pieces.length + ' 段。请核对文字后开始生成。'
  } catch (failure) { error.value = (failure as Error).message }
}

function edit(row: Piece, event: Event) {
  const text = (event.target as HTMLTextAreaElement).value
  if (text !== row.text) {
    row.text = text
    row.problem = ''
    removeAudio(row)
    clearMix()
    notice.value = '只更新了这一段，请重新生成这段音频。'
  }
}

async function run(pieces: Piece[]) {
  if (!canRun.value || !pieces.length) return
  const invalid = pieces.find(row => !row.text.trim() || row.text.trim().length > NARRATION_SEGMENT_TEXT_LIMIT)
  if (invalid) {
    invalid.problem = '请填写 1–120 字的待合成文字。'
    error.value = '请先修改有提示的段落。'
    return
  }
  error.value = notice.value = ''
  pause.value = false
  running.value = true
  emit('running', true)
  const active = new AbortController()
  controller = active
  const voice = selection.value, lang = language.value
  try {
    for (const row of pieces) {
      while (voiceCommandPending() && !paused()) await new Promise<void>(resolve => setTimeout(resolve, 70))
      if (paused()) break
      current.value = row.id
      row.problem = ''
      try {
        const blob = await props.generate(voice, row.text.trim(), lang, active.signal)
        const pcm = narrationPCM(await blob.arrayBuffer())
        // A pause keeps the just-finished segment; a changed/revoked voice never does.
        if (disposed || active.signal.aborted || voice !== selection.value || lang !== language.value) break
        removeAudio(row)
        clearMix()
        row.pcm = pcm
        row.audio = URL.createObjectURL(blob)
      } catch (failure) {
        if (!disposed && !active.signal.aborted) {
          row.problem = (failure as Error).message
          notice.value = '已停在第 ' + (queue.value.indexOf(row) + 1) + ' 段，其他已生成的段落保留。'
        }
        break
      }
    }
    if (!disposed && pause.value) notice.value = '已暂停，完成的段落保留，随时可以继续。'
    else if (!disposed && allDone.value && !notice.value) notice.value = '全部段落已生成，可以合并 WAV。'
  } finally {
    if (controller === active) controller = undefined
    if (!disposed) {
      current.value = undefined
      running.value = false
      emit('running', false)
    }
  }

  function paused() { return disposed || pause.value || active.signal.aborted || voice !== selection.value || lang !== language.value }
}

function makeMix() {
  if (!allDone.value || running.value) return
  error.value = ''
  clearMix()
  try {
    merged.value = URL.createObjectURL(joinNarration(queue.value.map(row => row.pcm!), gap.value))
    notice.value = '已合并全部段落。导出的 WAV 标注为 AI 合成。'
  } catch (failure) { error.value = (failure as Error).message }
}

const playback = new Map<number, HTMLAudioElement>()
function setPlayback(id: number, element: unknown) {
  if (element instanceof HTMLAudioElement) playback.set(id, element)
  else playback.delete(id)
}
let dropPause: (() => void) | undefined, dropPlay: (() => void) | undefined
onMounted(() => {
  dropPause = registerNarrationPause(() => {
    if (!running.value) return '没有正在运行的长文配音队列。'
    pause.value = true
    return '已请求暂停：当前段生成完后不再继续。'
  })
  dropPlay = registerVoicePlayer(async index => {
    const row = queue.value[index - 1]
    if (!row) return { message: '当前配音没有第 ' + index + ' 段。' }
    const url = row.audio, element = playback.get(row.id)
    if (!element || !url) return { message: '第 ' + index + ' 段还没有生成音频。' }
    async function play() {
      if (!element || disposed || queue.value[index-1] !== row || row.audio !== url) return false
      try { element.currentTime = 0; await element.play(); return true }
      catch { return false }
    }
    if (await play()) return { message: '正在播放第 ' + index + ' 段。' }
    return { message: '浏览器没有自动播放，可以点击下方按钮重试。',
      retry: async () => await play() ? '正在播放第 ' + index + ' 段。' : '未播放，请检查当前配音。' }
  })
})

onBeforeUnmount(() => {
  dropPause?.()
  dropPlay?.()
  playback.clear()
  disposed = true
  controller?.abort()
  resetAudio()
  emit('running', false)
})
</script>

<template>
  <details class="narration">
    <summary>长文分段配音</summary>
    <p>稿件、分段和试听只保留在当前页面。可以暂停，不支持离开页面后继续生成；退出前请下载合并音频。</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <label>长文配音稿<textarea v-model="draft" rows="5" :maxlength="NARRATION_TEXT_LIMIT" :disabled="running"></textarea></label>
    <small>最多 1600 字、32 段。优先按换行、句号或标点拆分。</small>
    <button type="button" :disabled="running || !draft.trim()" @click="prepare">拆分长文</button>
    <template v-if="queue.length">
      <div class="toolbar">
        <label>长文音色<select v-model="selection" :disabled="running">
          <option v-for="voice of voices" :key="voice.id" :value="voice.id">{{ voice.name }}</option>
        </select></label>
        <label>长文语言<select v-model="language" :disabled="running">
          <option value="chinese">中文</option><option value="english">英语</option><option value="japanese">日语</option><option value="auto">自动</option>
        </select></label>
        <label>段间停顿<select v-model.number="gap">
          <option :value="0">不停顿</option><option :value="200">0.2 秒</option><option :value="450">0.45 秒</option>
        </select></label>
      </div>
      <p>已生成 {{ completed }} / {{ queue.length }} 段</p>
      <button v-if="running" type="button" :disabled="pause" @click="pause = true">{{ pause ? '当前段结束后暂停' : '暂停队列' }}</button>
      <button v-else type="button" :disabled="!canRun || allDone" @click="run(queue.filter(row => !row.pcm))">生成未完成段落</button>
      <ol aria-label="长文配音分段">
        <li v-for="(row, index) in queue" :key="row.id">
          <label :for="'narration-part-' + row.id">第 {{ index + 1 }} 段</label>
          <textarea :id="'narration-part-' + row.id" :value="row.text" rows="2" :maxlength="NARRATION_SEGMENT_TEXT_LIMIT"
            :disabled="running" @input="edit(row,$event)"></textarea>
          <p v-if="row.problem" class="error" role="alert">{{ row.problem }}</p>
          <span v-if="current === row.id">生成中…</span>
          <button v-else type="button" :disabled="!canRun" @click="run([row])">{{ row.audio ? '重生成这一段' : '只生成这一段' }}</button>
          <audio v-if="row.audio" :ref="node => setPlayback(row.id, node)" :src="row.audio" controls preload="none" :aria-label="'试听第 ' + (index + 1) + ' 段'"></audio>
        </li>
      </ol>
      <button type="button" :disabled="!allDone || running" @click="makeMix">合并长文 WAV</button>
      <div v-if="merged">
        <p>AI 合成长文配音</p>
        <audio :src="merged" controls preload="metadata" aria-label="试听合并配音"></audio>
        <a :href="merged" download="studio-synthetic-narration.wav">下载合并 WAV</a>
      </div>
    </template>
  </details>
</template>

<style scoped>
.narration { margin-block: 1rem; }
summary { cursor: pointer; font-weight: 600; }
.toolbar { display: flex; flex-wrap: wrap; gap: .4rem .7rem; }
textarea { display: block; width: 100%; }
audio { display: block; max-width: 100%; margin: .45rem 0; }
li { padding: .65rem 0; border-bottom: 1px solid #36494c; }
</style>
