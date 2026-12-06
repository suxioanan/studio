<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import Realtime from './Realtime.vue'
import ReplyVoice from './ReplyVoice.vue'


const tabs = ['概览', '语音识别', '语音合成', '历史记录', '模型', 'API 密钥', '系统设置', '回复声音', '实时对话']
const page = ref(tabs[0]), logged = ref(false), initialized = ref(true), error = ref('')
const password = ref(''), setupToken = ref(''), status = ref<any>({}), metrics = ref<any>({})
const policy = ref<{ retention_days: number | null, quota_mb: number | null, audio_bytes: number } | null>(null)
const policyNotice = ref('')
const settings = ref<any>({}), history = ref<any[]>([]), keys = ref<any[]>([]), voices = ref<string[]>([])
const voice = ref('zf_xiaobei'), language = ref('z'), asrLanguage = ref('zh'), speed = ref(1.1)
const languageVoices = computed(() => voices.value.filter(name => name.startsWith(language.value)))
watch(languageVoices, options => {
  if (options.length && !options.includes(voice.value)) voice.value = options[0]
})
const input = ref(''), transcription = ref(''), audio = ref(''), keyName = ref(''), newKey = ref('')
const file = ref<File>(), busy = ref(false), offset = ref(0), filter = ref('')
const recorder = ref<MediaRecorder>(), recording = ref(false)

async function request(path: string, method = 'GET', body?: any) {
  const headers = body && !(body instanceof FormData) ? { 'Content-Type': 'application/json' } : undefined
  const response = await fetch(path, { method, headers, body: headers ? JSON.stringify(body) : body })
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}))
    throw new Error(payload.error?.message || '请求失败 (' + response.status + ')')
  }
  return response
}

async function task(operation: () => Promise<void>) {
  error.value = ''
  busy.value = true
  try { await operation() }
  catch (failure) { error.value = (failure as Error).message }
  finally { busy.value = false }
}

async function refresh() {
  status.value = await (await request('/api/system/status')).json()
  logged.value = true
  metrics.value = await (await request('/api/metrics')).json()
  settings.value = await (await request('/api/settings')).json()
  if (status.value.ready) voices.value = (await (await request('/v1/voices')).json()).voices
}

onMounted(async () => {
  try {
    initialized.value = (await (await request('/api/auth/status')).json()).initialized
    if (initialized.value) await refresh()
  } catch {}
})

async function login() {
  if (!initialized.value) {
    await request('/api/auth/setup', 'POST', { password: password.value, setup_token: setupToken.value.trim() })
    initialized.value = true
    setupToken.value = ''
  }
  await request('/api/auth/login', 'POST', { password: password.value })
  password.value = ''
  await refresh()
}

async function loadHistory() {
  history.value = await (await request('/api/history?' + new URLSearchParams({
    offset: String(offset.value), ...(filter.value ? { kind: filter.value } : {}),
  }))).json()
}

async function loadKeys() {
  keys.value = await (await request('/api/keys')).json()
}

async function switchPage(tab: string) {
  page.value = tab
  if (tab === '历史记录') await loadHistory()
  else if (tab === 'API 密钥') await loadKeys()
  else if (tab === '系统设置') {
    await refresh()
    policy.value = await (await request('/api/storage/policy')).json()
    policyNotice.value = ''
  }
  else if (tab !== '回复声音') await refresh()
}

async function savePolicy() {
  if (!policy.value) return
  const { retention_days, quota_mb } = policy.value
  if (retention_days && !window.confirm('保存后会立即清理超过保留期的历史记录和音频。继续吗？')) return
  const result = await (await request('/api/storage/policy', 'PUT', {
    retention_days: retention_days || null, quota_mb: quota_mb || null,
  })).json()
  policy.value = result
  policyNotice.value = '策略已保存，本次清理 ' + result.expired_removed + ' 条过期记录。'
}

async function recognize() {
  if (!file.value) throw new Error('请选择音频文件')
  const form = new FormData()
  form.append('file', file.value)
  form.append('language', asrLanguage.value)
  transcription.value = (await (await request('/v1/audio/transcriptions', 'POST', form)).json()).text
}

async function synthesize() {
  const result = await request('/v1/audio/speech', 'POST', {
    input: input.value, voice: voice.value, lang_code: language.value, speed: speed.value,
  })
  if (audio.value) URL.revokeObjectURL(audio.value)
  audio.value = URL.createObjectURL(await result.blob())
}

async function record() {
  if (recording.value) { recorder.value?.stop(); return }
  if (!navigator.mediaDevices?.getUserMedia) throw new Error('请通过 HTTPS 或本机地址录音')
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
  try {
    const active = new MediaRecorder(stream)
    const chunks: Blob[] = []
    active.ondataavailable = event => chunks.push(event.data)
    active.onstop = () => {
      stream.getTracks().forEach(track => track.stop())
      file.value = new File(chunks, 'recording', { type: active.mimeType })
      recording.value = false
    }
    active.start()
    recorder.value = active
    recording.value = true
  } catch (failure) {
    stream.getTracks().forEach(track => track.stop())
    throw failure
  }
}

function exportText(text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = 'studio-voice.txt'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
</script>

<template>
  <header><strong>Studio Voice</strong><span v-if="logged">{{ status.ready ? '模型就绪' : (status.loading ? '模型加载中' : '模型未就绪') }}</span><button v-if="logged" @click="task(async () => { await request('/api/auth/logout', 'POST'); logged = false; newKey = '' })">退出</button></header>
  <main>
    <p v-if="error && logged" role="alert" class="error">{{ error }}</p>
    <form v-if="!logged" class="login" @submit.prevent="task(login)">
      <h1>{{ initialized ? '管理员登录' : '初始化管理员' }}</h1>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <label v-if="!initialized">初始化令牌<input v-model.trim="setupToken" required type="password" pattern="[a-f0-9]{48}" autocomplete="off" spellcheck="false" title="粘贴 run/setup-token 中完整的 48 位令牌"><small>粘贴 Mac 上 run/setup-token 中完整的 48 位令牌。</small></label>
      <label>管理员密码<input v-model="password" required minlength="12" maxlength="128" type="password" :autocomplete="initialized ? 'current-password' : 'new-password'"></label>
      <button :disabled="busy">{{ initialized ? '登录' : '初始化并登录' }}</button>
    </form>
    <div v-else class="layout">
      <nav aria-label="控制台"><button v-for="tab in tabs" :key="tab" :class="{ selected: page === tab }" @click="task(() => switchPage(tab))">{{ tab }}</button></nav>
      <section>
        <h1>{{ page }}</h1>
        <template v-if="page === '概览'">
          <button @click="task(refresh)">刷新</button>
          <p>推理队列 {{ status.pending }} · {{ status.device }}</p>
          <table v-if="Object.keys(metrics).length"><thead><tr><th>接口</th><th>请求</th><th>失败</th><th>P50</th><th>P95</th></tr></thead><tbody><tr v-for="(row, name) in metrics" :key="name"><td>{{ name }}</td><td>{{ row.requests }}</td><td>{{ row.errors }}</td><td>{{ row.p50_ms }} ms</td><td>{{ row.p95_ms }} ms</td></tr></tbody></table>
          <p v-else>暂无推理记录</p>
        </template>
        <template v-else-if="page === '语音识别'">
          <input type="file" accept="audio/*,.m4a,.flac,.webm" @change="file = ($event.target as HTMLInputElement).files?.[0]">
          <button @click="task(record)">{{ recording ? '停止录音' : '浏览器录音' }}</button>
          <label>语言<select v-model="asrLanguage"><option value="zh">中文</option><option value="en">英语</option><option value="ja">日语</option></select></label>
          <button :disabled="busy || !file || recording" @click="task(recognize)">识别</button>
          <template v-if="transcription"><p class="output">{{ transcription }}</p><button @click="task(async () => { await navigator.clipboard.writeText(transcription) })">复制</button><button @click="exportText(transcription)">导出</button></template>
        </template>
        <form v-else-if="page === '语音合成'" @submit.prevent="task(synthesize)">
          <label>文本<textarea v-model="input" required maxlength="2000" rows="5"></textarea></label>
          <label>语言<select v-model="language"><option value="z">中文</option><option value="a">美式英语</option><option value="b">英式英语</option><option value="j">日语</option></select></label>
          <label>音色<select v-model="voice"><option v-for="item in languageVoices" :key="item">{{ item }}</option></select></label>
          <label>语速<input v-model.number="speed" type="number" min="0.5" max="2" step="0.1"></label>
          <button :disabled="busy">合成</button>
          <div v-if="audio"><audio :src="audio" controls></audio><a :href="audio" download="speech.wav">下载音频</a></div>
        </form>
        <template v-else-if="page === '历史记录'">
          <label>类型<select v-model="filter" @change="task(async () => { offset = 0; await loadHistory() })"><option value="">全部</option><option value="asr">识别</option><option value="tts">合成</option></select></label>
          <p v-if="!history.length">暂无记录</p>
          <article v-for="item in history" :key="item.id"><small>{{ new Date(item.created * 1000).toLocaleString() }} · {{ item.kind.toUpperCase() }}</small><p v-if="item.text">{{ item.text }}</p><audio v-if="item.has_audio" :src="'/api/recordings/' + item.id" controls preload="none"></audio><button v-if="item.text" @click="exportText(item.text)">导出</button><button @click="task(async () => { await request('/api/history/' + item.id, 'DELETE'); await loadHistory() })">删除</button></article>
          <button :disabled="offset === 0" @click="task(async () => { offset -= 50; await loadHistory() })">上一页</button>
          <button :disabled="history.length < 50" @click="task(async () => { offset += 50; await loadHistory() })">下一页</button>
        </template>
        <template v-else-if="page === '模型'"><p v-for="model in status.models" :key="model">{{ model }}</p><button @click="task(refresh)">刷新状态</button><button v-for="action in ['load','warmup','unload']" :key="action" :disabled="busy || status.loading || (action === 'load' ? status.ready : !status.ready)" @click="task(async () => { await request('/api/models/' + action, 'POST'); await refresh() })">{{ ({load:'加载',warmup:'预热',unload:'卸载'} as Record<string,string>)[action] }}</button></template>
        <template v-else-if="page === 'API 密钥'">
          <form @submit.prevent="task(async () => { newKey = (await (await request('/api/keys','POST',{name:keyName})).json()).key; keyName = ''; await loadKeys() })"><label>密钥名称<input v-model="keyName" required maxlength="80"></label><button :disabled="busy">创建</button></form>
          <p v-if="newKey">仅在此处显示 <code>{{ newKey }}</code></p>
          <article v-for="key in keys" :key="key.id">{{ key.name }} <button @click="task(async () => { await request('/api/keys/' + key.id, 'DELETE'); await loadKeys() })">撤销</button></article>
          <a href="/docs">API 文档</a>
        </template>
        <template v-else-if="page === '系统设置'">
        <form @submit.prevent="task(async () => { settings = await (await request('/api/settings','PATCH',settings)).json() })">
          <label><input v-model="settings.save_user_audio" type="checkbox">保存用户录音</label>
          <label><input v-model="settings.save_conversation" type="checkbox">保存文字和合成音频</label>
          <button :disabled="busy">保存</button>
        </form>
        <form v-if="policy" @submit.prevent="task(savePolicy)">
          <h2>历史保留与配额</h2>
          <p>音频占用 {{ (policy.audio_bytes / 1048576).toFixed(2) }} MiB</p>
          <label>保留天数<input v-model.number="policy.retention_days" type="number" min="1" max="36500" placeholder="不限"></label>
          <label>音频配额（MiB）<input v-model.number="policy.quota_mb" type="number" min="1" max="1048576" placeholder="不限"></label>
          <p>达到配额后暂停保存新音频，识别和合成仍可调用。</p>
          <button :disabled="busy">保存保留策略</button>
          <p v-if="policyNotice" role="status">{{ policyNotice }}</p>
        </form>
        </template>
        <ReplyVoice v-else-if="page === '回复声音'" />
        <Realtime v-else @configure-voice="task(() => switchPage('回复声音'))" />
      </section>
    </div>
  </main>
</template>

<style>
:root{font-family:system-ui,sans-serif;color:#e4eef0;background:#101a1d;color-scheme:dark;line-height:1.5}*{box-sizing:border-box}body{margin:0}header{display:flex;align-items:center;gap:1rem;padding:1rem max(1rem,calc((100vw - 72rem)/2));border-bottom:1px solid #36494c}header strong{font-size:1.25rem;color:#a9ece0}header span{margin-left:auto}main{max-width:72rem;margin:auto;padding:1rem}.layout{display:grid;grid-template-columns:11rem minmax(0,1fr);gap:1.3rem}nav{display:flex;flex-direction:column;gap:.4rem}section,.login{background:#182629;border:1px solid #36494c;border-radius:.6rem;padding:1.4rem}.login{max-width:26rem;margin:4rem auto}h1{margin:0 0 1rem;font-size:1.45rem}button,input,textarea,select{font:inherit}button{border:1px solid #517573;background:#213d3d;color:#e4eef0;padding:.45rem .85rem;border-radius:.35rem;cursor:pointer;margin:.2rem .3rem .2rem 0}button:disabled{opacity:.5;cursor:default}button.selected{background:#99ded2;color:#132123}label{display:block;margin:.7rem 0}input:not([type=checkbox]),textarea,select{display:block;max-width:100%;padding:.5rem;background:#111d20;border:1px solid #517573;border-radius:.3rem;color:inherit}textarea{width:100%}a{color:#a9ece0}article{border-bottom:1px solid #36494c;padding:.65rem 0}.error{color:#ffad9e}table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:.45rem;border-bottom:1px solid #36494c}audio{max-width:100%;display:block;margin:.4rem 0}code,.output{overflow-wrap:anywhere}@media(max-width:680px){.layout{display:block}nav{flex-flow:row wrap;margin-bottom:.8rem}}
</style>
