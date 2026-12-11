<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import { getIdentifyMetrics, identifyCurlExample, runIdentifyTest, type IdentifyMetrics } from './speakerIntegrationApi'

const secure = window.isSecureContext
const username = ref('')
const secret = ref('')
const clip = shallowRef<File>()
const permission = ref(false)
const result = shallowRef<Awaited<ReturnType<typeof runIdentifyTest>>>()
const running = ref(false)
const error = ref('')
const notice = ref('')
const stats = shallowRef<IdentifyMetrics>()
const loadingStats = ref(false)
const statsError = ref('')
let testing: AbortController | undefined
let readingStats: AbortController | undefined
let disposed = false
const canRun = computed(() => secure && !running.value && permission.value && Boolean(
  username.value.trim() && secret.value.trim() && clip.value,
))

function selectFile(event: Event) {
  const picker = event.target as HTMLInputElement
  const file = picker.files?.[0]
  picker.value = ''
  clip.value = undefined
  result.value = undefined
  error.value = notice.value = ''
  if (!file) return
  if (file.size < 1 || file.size > 4 * 1024 * 1024) {
    error.value = '请选择不超过 4 MiB 的非空文件。'
    return
  }
  clip.value = file
}

async function reloadMetrics() {
  const fetcher = new AbortController()
  readingStats?.abort()
  readingStats = fetcher
  loadingStats.value = true
  statsError.value = ''
  try { stats.value = await getIdentifyMetrics(fetcher.signal) }
  catch { if (!fetcher.signal.aborted) statsError.value = '无法读取当前调用统计。' }
  finally {
    if (readingStats === fetcher) {
      readingStats = undefined
      if (!disposed) loadingStats.value = false
    }
  }
}

async function run() {
  if (!canRun.value || !clip.value) return
  const value = secret.value.trim()
  // Studio-issued keys are URL-safe; in particular no spaces/control characters.
  if (!/^[A-Za-z0-9_-]{1,256}$/.test(value)) {
    error.value = '请只粘贴 API Key，不要包含 Bearer 前缀、空格或换行。'
    return
  }
  const task = new AbortController()
  testing = task
  running.value = true
  result.value = undefined
  error.value = notice.value = ''
  try {
    result.value = await runIdentifyTest(value, username.value.trim(), clip.value, task.signal)
  } catch {
    if (!task.signal.aborted) error.value = '测试未取得响应。请确认 Studio 可访问且接口没有被重定向。'
  } finally {
    if (testing === task) {
      testing = undefined
      if (!disposed) {
        running.value = false
        clip.value = undefined
        permission.value = false
        void reloadMetrics()
      }
    }
  }
}

function cancel() {
  testing?.abort()
  notice.value = '已停止等待。已经发送的请求可能仍会在服务端处理。'
}

async function copyExample() {
  try {
    await navigator.clipboard.writeText(identifyCurlExample)
    notice.value = '已复制不含实际密钥、用户名或文件名的示例。'
  } catch { notice.value = '无法自动复制，请手动选中示例。' }
}

onMounted(reloadMetrics)
onBeforeUnmount(() => {
  disposed = true
  testing?.abort()
  readingStats?.abort()
  secret.value = ''
  clip.value = undefined
  result.value = undefined
})
</script>

<template>
  <p>以第三方身份调用当前 Studio 的真实声纹识别接口。只测试填写的业务用户名，不使用控制台登录权限兜底，也不会往第三方系统发送请求。</p>
  <p>请输入要测试的 API Key。密钥和音频只临时保留在本页，离开后清空。不使用浏览器存储，不在示例或日志输出密钥。</p>
  <p v-if="!secure" role="alert">当前连接不安全。请通过 HTTPS 或在 Studio 主机上用 localhost 测试。</p>
  <form @submit.prevent="run">
    <label>API Key
      <input v-model="secret" type="password" autocomplete="off" spellcheck="false" autocapitalize="off"
        maxlength="256" required :disabled="running || !secure" placeholder="只输入密钥，不含 Bearer">
    </label>
    <button type="button" :disabled="running || !secret" @click="secret = ''">清除密钥</button>
    <label>业务用户名
      <input v-model="username" autocomplete="off" required maxlength="80" :disabled="running || !secure"
        placeholder="与声纹档案中的用户名一致">
    </label>
    <label><input v-model="permission" type="checkbox" :disabled="running || !secure">
      我确认已获得说话人同意，可以用这段录音做接入测试。
    </label>
    <label>测试录音
      <input type="file" accept="audio/*,.m4a,.flac,.webm" :disabled="running || !secure || !permission" @change="selectFile">
    </label>
    <small>每段最多 20 秒、4 MiB。{{ clip ? '已选择音频' : '' }}</small>
    <p><button :disabled="!canRun">测试声纹识别</button>
      <button v-if="running" type="button" @click="cancel">停止等待</button></p>
  </form>
  <p v-if="error" class="error" role="alert">{{ error }}</p>
  <p v-if="notice" role="status">{{ notice }}</p>
  <section v-if="result" aria-label="测试结果">
    <h2>{{ result.title }}</h2>
    <p>HTTP {{ result.http }}。{{ result.detail }}</p>
    <pre aria-label="返回结果">{{ JSON.stringify(result.response, null, 2) }}</pre>
  </section>
  <section aria-label="请求示例">
    <h2>请求示例</h2>
    <p>替换地址、业务用户名和样本文件。应用服务端从环境读取密钥。不要把密钥写入浏览器源码或 URL，也不要开启命令回显或 HTTP 调试。</p>
    <pre>{{ identifyCurlExample }}</pre>
    <button type="button" @click="copyExample">复制 cURL 示例</button>
  </section>
  <section aria-label="第三方调用统计">
    <h2>第三方调用统计</h2>
    <p>只统计 Bearer 调用此识别接口的次数和 HTTP 状态，不包含控制台直接比对或其它接口。不记录密钥、档案标识、用户名、请求体或原始录音。</p>
    <button type="button" :disabled="loadingStats" @click="reloadMetrics">刷新调用统计</button>
    <p v-if="statsError" class="error" role="alert">{{ statsError }}</p>
    <template v-if="stats">
      <p>近 {{ stats.window_seconds / 60 }} 分钟，按分钟在当前进程内聚合，重启清零。</p>
      <dl>
        <dt>调用次数</dt><dd>{{ stats.requests }}</dd>
        <dt>HTTP 失败</dt><dd>{{ stats.http_failures }} 次 · {{ stats.failure_rate === null ? '暂无数据' : (stats.failure_rate * 100).toFixed(1) + '%' }}</dd>
        <dt>权限与认证</dt><dd>401：{{ stats.by_status.unauthorized }}，403：{{ stats.by_status.forbidden }}，404：{{ stats.by_status.not_found }}</dd>
        <dt>限流或队列忙</dt><dd>{{ stats.by_status.throttled }} 次</dd>
        <dt>服务端失败</dt><dd>{{ stats.by_status.server_error }} 次</dd>
      </dl>
      <p>HTTP 失败率不把「不匹配」「人声不足」等已正常返回的比对结果算作接口故障。</p>
      <p>实际限流：普通密钥在滚动 {{ stats.rate_limit.window_seconds }} 秒内最多 {{ stats.rate_limit.requests }} 次已认证请求{{ stats.rate_limit.shared_with_key ? '，同密钥其它接口共享额度' : '' }}。第三方应用使用自己的额度，新旧密钥共享，见「第三方应用」。推理队列忙也可能收到 429。</p>
    </template>
  </section>
</template>

<style scoped>
section { margin: 1rem 0; padding: .8rem; }
section h2 { margin: 0 0 .5rem; font-size: 1.12rem; }
pre { max-width: 100%; overflow: auto; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .35rem 1rem; }
dd { margin: 0; }
@media (max-width: 480px) { dl { grid-template-columns: 1fr; } dd { margin-left: .5rem; } }
</style>
