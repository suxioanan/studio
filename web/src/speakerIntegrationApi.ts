const IDENTIFY_PATH = '/v1/audio/speaker-profiles/identify'
const METRICS_PATH = '/api/speaker-identify/metrics'

export interface IdentifyMetrics {
  window_seconds: number
  requests: number
  http_failures: number
  failure_rate: number | null
  by_status: Record<string, number>
  rate_limit: { requests: number, window_seconds: number, shared_with_key: boolean }
}

interface IdentifyResult {
  http: number
  title: string
  detail: string
  response: Record<string, string | number>
}

type Message = [title: string, detail: string]
const verdicts: Record<string, Message> = {
  match: ['声纹匹配', '该密钥可以验证这个用户名；测试录音通过了声纹比对。'],
  no_match: ['声纹不匹配', '已读取授权档案，但此次录音未通过比对。'],
  too_short: ['有效人声不足', '请换一段更长、更清晰的单人录音。'],
  uncertain: ['结果不确定', '多条候选声纹接近，不能可靠确认身份。这不等同于检测到多人同时说话。'],
  mixed: ['检测到多人声音', '请更换只含一位说话人的录音。'],
  mixed_speakers: ['检测到多人声音', '请更换只含一位说话人的录音。'],
}

const errors: Record<number, Message> = {
  400: ['测试请求不合规', '检查业务用户名和音频格式。'],
  401: ['API Key 无效', '请确认填入完整密钥，且密钥尚未撤销。'],
  403: ['API Key 权限不足', '请选择具备声纹识别权限的密钥。'],
  404: ['未找到可访问的声纹档案', '检查业务用户名和密钥的逐人授权。接口不会区分档案不存在和无权查看。'],
  409: ['档案或授权发生冲突', '请重新确认用户名和授权范围，再单独测试。'],
  411: ['缺少请求体长度', '请通过支持 Content-Length 的网络入口发送文件。'],
  413: ['录音文件过大', '请选择不超过 4 MiB 的文件。'],
  422: ['请求字段不合规', '请检查用户名和上传文件。'],
  429: ['请求受限或服务忙', '可能达到密钥速率上限，也可能是推理队列忙。请稍后再试。'],
  503: ['声纹服务未就绪', '请检查本机模型和存储配置。'],
}
const specific: Record<string, Message> = {
  invalid_audio: ['无法读取音频', '换成清晰的 WAV、M4A、WebM 或其它受支持格式后重试。'],
  too_long: ['录音超过 20 秒', '请剪短文件后再测试。'],
  too_short: verdicts.too_short,
  mixed_speakers: verdicts.mixed_speakers,
  mixed: verdicts.mixed,
  ambiguous_speaker_username: ['用户名对应多个档案', '请让管理员整理旧档案的重名，系统不会猜测。'],
  changed: ['档案或授权刚发生变化', '请刷新授权后再发起一笔测试。'],
  speaker_reenroll_required: ['声纹需要重新录入', '模板与当前模型不兼容，请让管理员更新档案。'],
}
const missing = ['服务返回格式异常', '未返回可识别的声纹结果。请检查是否连到正确的 Studio 服务。'] as const
const statusGroups = ['accepted', 'unauthorized', 'forbidden', 'not_found', 'throttled', 'server_error', 'other_error']
const count = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0

export async function getIdentifyMetrics(signal: AbortSignal): Promise<IdentifyMetrics> {
  const res = await fetch(METRICS_PATH, { signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error' })
  if (!res.ok) throw new Error('无法读取调用统计（HTTP ' + res.status + '）。')
  const raw = await res.json()
  if (!raw || !count(raw.requests) || !count(raw.http_failures) || raw.http_failures > raw.requests
      || !count(raw.window_seconds) || raw.window_seconds === 0
      || (raw.failure_rate !== null && !(typeof raw.failure_rate === 'number' && raw.failure_rate >= 0 && raw.failure_rate <= 1))
      || !raw.by_status || !statusGroups.every(group => count(raw.by_status[group]))
      || !count(raw.rate_limit?.requests) || !count(raw.rate_limit?.window_seconds)
      || typeof raw.rate_limit.shared_with_key !== 'boolean') throw new Error('服务未返回有效的调用统计。')
  return raw as IdentifyMetrics
}

/** Only the deployed same-origin identify route. No console cookie, redirect, or debug header. */
export async function runIdentifyTest(secret: string, username: string, file: File, signal: AbortSignal): Promise<IdentifyResult> {
  const form = new FormData()
  form.append('username', username)
  form.append('file', file, 'identify-test')
  const res = await fetch(IDENTIFY_PATH, {
    method: 'POST', body: form, headers: { Authorization: 'Bearer ' + secret }, signal,
    credentials: 'omit', redirect: 'error', referrerPolicy: 'no-referrer', cache: 'no-store',
  })
  const payload = await res.json().catch(() => null)
  if (res.ok) {
    const status = typeof payload?.status === 'string' ? payload.status : ''
    if (!Object.hasOwn(verdicts, status)
        || (status === 'match' && (typeof payload.username !== 'string' || typeof payload.speaker_id !== 'string'))) {
      return { http: res.status, title: missing[0], detail: missing[1], response: { http_status: res.status } }
    }
    const [title, detail] = verdicts[status]
    return { http: res.status, title, detail, response: status === 'match'
      ? { status, username: payload.username, speaker_id: payload.speaker_id }
      : { status } }
  }
  const code = typeof payload?.error?.message === 'string' ? payload.error.message : ''
  // Don't render arbitrary response messages or diagnostics: proxies can echo request details.
  const known = Object.hasOwn(specific, code)
  const [title, detail] = known ? specific[code] : errors[res.status] || ['调用失败', '没有取得可用的声纹结果。']
  return { http: res.status, title, detail, response: known ? { http_status: res.status, error: code } : { http_status: res.status } }
}

export const identifyCurlExample = [
  "BASE_URL='https://studio.example.invalid'",
  "printf 'Authorization: Bearer %s\\n' \"$STUDIO_API_KEY\" |",
  "  curl --fail-with-body -sS -H @- \\",
  "    --form 'file=@candidate.wav' \\",
  "    --form-string 'username=demo.user' \\",
  '    "$BASE_URL/v1/audio/speaker-profiles/identify"',
].join('\n')
