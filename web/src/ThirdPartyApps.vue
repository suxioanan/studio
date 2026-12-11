<script setup lang="ts">
import { onBeforeUnmount, onMounted, reactive, ref, shallowRef } from 'vue'
import { speakerAccessName, type SpeakerAccess } from './speakerApi'

interface Credential { id: string; created_at: number; expires_at: number; revoked_at: number | null }
interface Application { id: string; name: string; access: SpeakerAccess; requests_per_minute: number; keys: Credential[] }
interface Issued { application_id: string; id: string; key: string; expires_at: number; previous_expires_at?: number | null }

const applications = ref<Application[]>([])
const name = ref(''), access = ref<SpeakerAccess>('identify'), newLimit = ref(60), days = ref(90)
const changes = reactive<Record<string, number>>({})
const issued = shallowRef<Issued>()
const shown = ref(false), busy = ref(false), error = ref(''), notice = ref('')
const editing = ref(''), rotationDays = ref(90), grace = ref(60)
const secure = window.isSecureContext
let request: AbortController | undefined
let disposed = false
function address(id: string) { return '/api/integrations/' + encodeURIComponent(id) }
function localDate(value: number) { return value === -1 ? '永久有效' : new Date(value * 1000).toLocaleString() }
function activeKey(key: Credential) { return key.revoked_at == null && (key.expires_at === -1 || key.expires_at > Date.now() / 1000) }
function validSetting(value: unknown, maximum: number) {
  return typeof value === 'number' && Number.isInteger(value) && (value === -1 || (value >= 1 && value <= maximum))
}

async function api<T>(path: string, signal: AbortSignal, method = 'GET', data?: Record<string, unknown>): Promise<T> {
  const response = await fetch(path, { signal, method, cache: 'no-store', credentials: 'same-origin', redirect: 'error',
    ...(data ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) } : {}) })
  if (response.status === 204) return undefined as T
  const payload = await response.json().catch(() => null)
  if (!response.ok) throw new Error(typeof payload?.error?.message === 'string' ? payload.error.message : '操作失败（HTTP ' + response.status + '）')
  return payload as T
}

async function task(operation: (signal: AbortSignal) => Promise<void>) {
  if (busy.value || disposed) return
  busy.value = true
  error.value = notice.value = ''
  const next = new AbortController()
  request = next
  try { await operation(next.signal) }
  catch (failure) { if (!next.signal.aborted) error.value = (failure as Error).message }
  finally { if (!disposed) busy.value = false }
}

async function reload(signal: AbortSignal) {
  const entries = await api<Application[]>('/api/integrations', signal)
  if (signal.aborted) return
  applications.value = entries
  for (const app of entries) changes[app.id] = app.requests_per_minute
}

function showCredential(result: Issued, signal: AbortSignal) {
  if (signal.aborted || disposed) return
  issued.value = result
  shown.value = false
}

function mayIssue(): boolean {
  return secure && (!issued.value || window.confirm('当前页面还有一把仅显示一次的密钥。确认已妥善保存，再继续签发？'))
}

async function create(signal: AbortSignal) {
  if (!name.value.trim() || !validSetting(newLimit.value, 600) || !validSetting(days.value, 365) || !mayIssue()) return
  showCredential(await api<Issued>('/api/integrations', signal, 'POST', {
    name: name.value.trim(), speaker_access: access.value, requests_per_minute: newLimit.value, expires_in_days: days.value,
  }), signal)
  name.value = ''
  notice.value = '应用已创建，密钥只在当前页面提供一次。'
  await reload(signal)
}

async function saveLimit(app: Application, signal: AbortSignal) {
  if (!validSetting(changes[app.id], 600)) return
  await api<void>(address(app.id), signal, 'PATCH', { requests_per_minute: changes[app.id] })
  notice.value = '已更新此应用的调用额度。'
  await reload(signal)
}

function openRotation(app: Application) {
  editing.value = app.id
  rotationDays.value = 90
  grace.value = 60
}

async function rotate(app: Application, signal: AbortSignal) {
  if (!validSetting(rotationDays.value, 365) || !mayIssue() || (grace.value === 0 && !window.confirm('旧密钥会立即失效。确定现在切换？'))) return
  const result = await api<Issued>(address(app.id) + '/rotate', signal, 'POST', {
    expires_in_days: rotationDays.value, grace_minutes: grace.value,
  })
  showCredential(result, signal)
  editing.value = ''
  notice.value = result.previous_expires_at != null
    ? '新密钥已生效。旧密钥到期时间：' + localDate(result.previous_expires_at)
    : '新密钥已生效，没有仍有效的旧密钥。'
  await reload(signal)
}

async function revoke(app: Application, key: Credential, signal: AbortSignal) {
  if (!window.confirm('撤销后，使用这把密钥的新请求会失败。确定撤销？')) return
  await api<void>(address(app.id) + '/keys/' + encodeURIComponent(key.id), signal, 'DELETE')
  if (issued.value?.id === key.id) hideCredential()
  notice.value = '已撤销该密钥。应用和声纹授权未变更。'
  await reload(signal)
}

function hideCredential() {
  issued.value = undefined
  shown.value = false
}
async function copy() {
  try { if (issued.value) await navigator.clipboard.writeText(issued.value.key); notice.value = '密钥已复制。' }
  catch { error.value = '无法自动复制，请显示后手动复制。' }
}
onMounted(() => task(reload))
onBeforeUnmount(() => { disposed = true; request?.abort(); hideCredential() })
</script>

<template>
  <p>给每个第三方系统建一个应用。密钥轮换不会改变应用的历史记录和声纹授权；控制台管理权限不会通过 API Key 发放。</p>
  <p>每个应用的新旧密钥共享一个滚动 60 秒额度。WebSocket 握手算一次，音频帧不单独计数。</p>
  <p v-if="!secure" role="alert">通过 HTTPS 或本机回环地址访问，才能签发密钥。</p>
  <p v-if="error" class="error" role="alert">{{ error }}</p>
  <p v-if="notice" role="status">{{ notice }}</p>
  <form @submit.prevent="task(create)">
    <h2>创建第三方应用</h2>
    <label>应用名称<input v-model.trim="name" required maxlength="80" :disabled="busy"></label>
    <label>应用权限<select v-model="access" :disabled="busy">
      <option v-for="(label, scope) in speakerAccessName" :key="scope" :value="scope">{{ label }}</option>
    </select></label>
    <label>调用额度（次/分钟）<input v-model.number="newLimit" required type="number" min="-1" max="600" :disabled="busy"></label>
    <label>首把密钥有效期（天）<input v-model.number="days" required type="number" min="-1" max="365" :disabled="busy"></label>
    <small>额度填 -1 不设每分钟限额（适合本机测试）；有效期填 -1 永久有效，仍可撤销。0 不可用。</small>
    <button :disabled="busy || !secure || !validSetting(newLimit,600) || !validSetting(days,365)">创建应用并签发密钥</button>
  </form>
  <section v-if="issued" aria-label="仅显示一次的应用密钥">
    <p>请安全保存本次签发的密钥。页面不会再次从服务器取回明文。</p>
    <code>{{ shown ? issued.key : '••••••••••••••••' }}</code>
    <button type="button" @click="shown = !shown">{{ shown ? '隐藏新密钥' : '显示新密钥' }}</button>
    <button type="button" @click="copy">复制新密钥</button>
    <button type="button" @click="hideCredential">清除页面上的密钥</button>
  </section>
  <button type="button" :disabled="busy" @click="task(reload)">刷新应用列表</button>
  <p v-if="!applications.length">暂无第三方应用。</p>
  <article v-for="app in applications" :key="app.id" :aria-label="'应用：' + app.name">
    <h2>{{ app.name }}</h2>
    <p>{{ speakerAccessName[app.access] }} · {{ app.requests_per_minute === -1 ? '不限速' : app.requests_per_minute + ' 次/分钟' }} · 应用 ID：<code>{{ app.id }}</code></p>
    <form @submit.prevent="task(signal => saveLimit(app, signal))">
      <label>应用调用额度<input v-model.number="changes[app.id]" required type="number" min="-1" max="600" :disabled="busy"></label>
      <small>填 -1 不设每分钟限额。</small>
      <button :disabled="busy || !validSetting(changes[app.id],600) || changes[app.id] === app.requests_per_minute">保存额度</button>
    </form>
    <button v-if="editing !== app.id" type="button" :disabled="busy || !secure" @click="openRotation(app)">轮换密钥</button>
    <form v-else @submit.prevent="task(signal => rotate(app, signal))">
      <label>新密钥有效期（天）<input v-model.number="rotationDays" required type="number" min="-1" max="365" :disabled="busy"></label>
      <label>旧密钥并行时间<select v-model.number="grace" :disabled="busy">
        <option :value="15">15 分钟</option><option :value="60">1 小时</option><option :value="1440">24 小时</option><option :value="0">不并行，立即失效</option>
      </select></label>
      <p>旧密钥不会因轮换延长原到期时间。请用新密钥在接入测试台验证，再切换业务系统。</p>
      <small>新密钥有效期填 -1 永久有效。旧密钥即使原本永久，轮换后仍按并行期到期。</small>
      <button :disabled="busy || !secure || !validSetting(rotationDays,365)">确认轮换</button>
      <button type="button" :disabled="busy" @click="editing = ''">取消</button>
    </form>
    <ul>
      <li v-for="key in app.keys" :key="key.id">
        <code>{{ key.id }}</code> · {{ key.revoked_at != null ? '已撤销' : activeKey(key) ? '有效' : '已到期' }}
        · {{ key.expires_at === -1 ? '永久有效' : '到期 ' + localDate(key.expires_at) }}
        <button v-if="activeKey(key)" type="button" :disabled="busy" @click="task(signal => revoke(app, key, signal))">撤销此密钥</button>
      </li>
    </ul>
  </article>
</template>

<style scoped>
h2 { font-size: 1.13rem; }
article, section { margin: .8rem 0; padding: .8rem; overflow-wrap: anywhere; }
li { margin: .5rem 0; }
</style>
