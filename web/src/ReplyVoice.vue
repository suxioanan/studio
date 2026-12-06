<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

const voices = ref<string[]>([])
const selected = ref(''), saved = ref('')
const audio = ref(''), busy = ref(false), error = ref(''), notice = ref('')
const genderGroups = [
  { label: '女声', prefix: 'zf_' },
  { label: '男声', prefix: 'zm_' },
]
const names: Record<string, string> = {
  zf_xiaobei: '小北', zf_xiaoni: '小妮', zf_xiaoxiao: '晓晓', zf_xiaoyi: '小艺',
  zm_yunjian: '云健', zm_yunxi: '云希', zm_yunxia: '云夏', zm_yunyang: '云扬',
}
const dirty = computed(() => Boolean(selected.value && selected.value !== saved.value))
let disposed = false

async function request(path = '', method = 'GET') {
  const options = method === 'GET' ? undefined : {
    method, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ voice: selected.value }),
  }
  const response = await fetch('/api/realtime/voice' + path, options)
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}))
    throw new Error(payload.error?.message || '操作失败，请检查登录和模型状态')
  }
  return response
}

async function work(action: () => Promise<void>) {
  error.value = notice.value = ''
  busy.value = true
  try { await action() }
  catch (failure) { error.value = (failure as Error).message }
  finally { busy.value = false }
}

function clearPreview() {
  if (audio.value) URL.revokeObjectURL(audio.value)
  audio.value = ''
}

watch(selected, () => {
  clearPreview()
  notice.value = ''
})

onMounted(() => work(async () => {
  const config = await (await request()).json()
  voices.value = config.voices
  saved.value = config.voice
  selected.value = voices.value.includes(config.voice) ? config.voice : voices.value[0] || ''
}))

onBeforeUnmount(() => { disposed = true; clearPreview() })

async function preview() {
  clearPreview()
  const response = await request('/preview', 'POST')
  const clip = await response.blob()
  if (!disposed) audio.value = URL.createObjectURL(clip)
}

async function save() {
  const config = await (await request('', 'PUT')).json()
  saved.value = config.voice
  notice.value = '已保存。下一轮实时回复将使用此音色。'
}
</script>

<template>
  <p>选择实时对话的中文播报音色。此设置对所有实时对话生效。</p>
  <p v-if="error" role="alert" class="error">{{ error }}</p>
  <p v-if="!busy && !error && !voices.length">未找到已安装的中文音色。</p>
  <form v-if="voices.length" @submit.prevent="work(save)">
    <label>播报音色
      <select v-model="selected" :disabled="busy">
        <optgroup v-for="group in genderGroups" :key="group.prefix" :label="group.label">
          <option v-for="key in voices.filter(voice => voice.startsWith(group.prefix))" :key="key" :value="key">
            {{ names[key] || key }} · {{ key }}
          </option>
        </optgroup>
      </select>
    </label>
    <p v-if="saved">当前生效音色 {{ names[saved] || saved }}</p>
    <button type="button" :disabled="busy || !selected" @click="work(preview)">试听</button>
    <button :disabled="busy || !dirty">保存音色</button>
    <audio v-if="audio" :src="audio" controls aria-label="音色试听"></audio>
    <p v-if="notice" role="status">{{ notice }}</p>
  </form>
</template>
