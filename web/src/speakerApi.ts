export interface VoiceprintState {
  available: boolean
  enrolled: boolean
}

export type VoiceprintResult = 'match' | 'no_match' | 'too_short'

export interface SpeakerSegment {
  speaker: string
  start: number
  end: number
  text: string
}

const messages: Record<string, string> = {
  consent_required: '请先明确同意声纹录入。',
  sample_count: '请提交三段录音。',
  duplicate_samples: '三段录音必须分别录制，不能重复使用同一段。',
  inconsistent_samples: '三段录音不像同一位说话人，请本人重新录制。',
  too_short: '有效说话时间太短，请录一段更长、更清晰的样本。',
  invalid_audio: '无法读取这段音频，请重新录制，或换成 WAV、M4A 或 WebM 音频。',
  too_long: '上传音频超过 20 秒，请截短文件，或重新录制 3–8 秒。',
  unsupported_language: '不支持此转录语言。',
  not_enrolled: '没有找到已登记声纹，请刷新状态后重试。',
  unavailable: '所需模型或声纹服务未就绪。',
  changed: '声纹状态已更改，请刷新后重试。',
  busy: '推理忙，请稍后重试。',
  duplicate_probe: '必须使用单独新录的音频，不能复用前 3 段。',
  replacement_probe_no_match: '独立验证未通过，原声纹和授权未改动。可重新录第 4 段，或更换前面的建模样本。',
  invalid_speaker_username: '请填写有效的用户名，去掉控制字符。',
  speaker_username_conflict: '该可见声纹库中已有同名档案，请核对用户名或授权范围。',
  ambiguous_speaker_username: '旧档案中有多个同名记录，无法按用户名验证。',
  conflicting_speaker_target: '请只指定一种比对对象。',
  conflicting_speaker_username: '录入时请只提交用户名。',
  speaker_scope_required: '当前账号或 API 密钥没有所需的声纹权限。',
  speaker_not_found: '没有找到此声纹档案，或当前无权访问。',
  invalid_grants: '请选择有声纹权限的 API 密钥（最多 32 个）。',
  sample_too_large: '单段音频不能超过 4 MiB。',
  speaker_reenroll_required: '声纹模型已变更，需要重新录入档案。',
  profile_limit: '声纹库已达到档案上限，请清理后再试。',
  sharing_consent_required: '请确认说话人本人同意这些新增第三方授权。',
}

export interface SpeakerSampleIssue {
  sampleIndex: number
  reason: string
  voicedSeconds?: number
  minimumSeconds?: number
}

export interface SpeakerReplacementReport {
  outcome: 'candidate_rejected' | 'old_incomparable' | 'kept_old' | 'improved'
  old_score: number | null
  candidate_score: number
  threshold: number
}

function comparisonReport(value: unknown): SpeakerReplacementReport | undefined {
  if (!value || typeof value !== 'object') return undefined
  const report = value as SpeakerReplacementReport
  const score = (number: unknown): number is number => typeof number === 'number' && Number.isFinite(number) && number >= -1 && number <= 1
  if (!['candidate_rejected', 'old_incomparable', 'kept_old', 'improved'].includes(report.outcome)
    || !score(report.candidate_score) || !score(report.threshold)
    || (report.old_score !== null && !score(report.old_score))) return undefined
  return report
}

function sampleIssueList(raw: unknown, limit: number): SpeakerSampleIssue[] {
  if (!Array.isArray(raw)) return []
  return raw.filter(issue => issue && Number.isInteger(issue.sample_index) && issue.sample_index >= 1
      && issue.sample_index <= limit && typeof issue.reason === 'string')
    .slice(0, limit).map(issue => ({
      sampleIndex: issue.sample_index,
      reason: issue.reason,
      voicedSeconds: typeof issue.voiced_seconds === 'number' && Number.isFinite(issue.voiced_seconds) ? issue.voiced_seconds : undefined,
      minimumSeconds: typeof issue.minimum_seconds === 'number' && Number.isFinite(issue.minimum_seconds) ? issue.minimum_seconds : undefined,
    }))
}

export function describeSpeakerSampleIssue(issue: SpeakerSampleIssue): string {
  if (issue.reason === 'too_short' && issue.voicedSeconds !== undefined && issue.minimumSeconds !== undefined) {
    return `检测到约 ${issue.voicedSeconds.toFixed(2)} 秒有效人声，至少需要 ${issue.minimumSeconds} 秒。请贴近麦克风连续说一段话。`
  }
  if (issue.reason === 'inconsistent_samples') return '这段和另外两段不一致，请让同一位说话人单独重录这一段。'
  return messages[issue.reason] || '请重录这一段。'
}

export class SpeakerRequestError extends Error {
  constructor(message: string, readonly sampleIndex?: number, readonly sampleIssues: SpeakerSampleIssue[] = [],
    readonly replacement?: SpeakerReplacementReport) { super(message) }
}

async function api<T>(url: string, method = 'GET', body?: FormData | Record<string, unknown>,
  signal?: AbortSignal, allowArray = false): Promise<T> {
  const json = body !== undefined && !(body instanceof FormData)
  const response = await fetch(url, {
    method,
    body: json ? JSON.stringify(body) : body as FormData | undefined,
    headers: json ? { 'Content-Type': 'application/json' } : undefined,
    signal, cache: 'no-store',
  })
  if (response.status === 204) return undefined as T
  const data = await response.json().catch(() => null)
  if (!response.ok) {
    const fallback = response.status === 429 ? '推理忙，请稍后重试。' : '请求失败（HTTP ' + response.status + '）'
    const reason = data?.error?.message
    const sampleIndex = data?.error?.sample_index
    const message = typeof reason === 'string' && reason ? (messages[reason] || reason) : fallback
    const replacementRoute = url.startsWith('/api/speaker-profiles/') && url.endsWith('/template')
    const limit = replacementRoute ? 4 : 3
    const index = Number.isInteger(sampleIndex) && sampleIndex >= 1 && sampleIndex <= limit ? sampleIndex : undefined
    const issues = sampleIssueList(data?.error?.sample_issues, limit)
    const report = replacementRoute ? comparisonReport(data?.error?.replacement) : undefined
    if (report?.outcome === 'candidate_rejected' && index === 4 && !issues.length) {
      issues.push({ sampleIndex: 4, reason: 'replacement_probe_no_match' })
    }
    throw new SpeakerRequestError(index ? `第 ${index} 段：${message}` : message, index, issues, report)
  }
  if (!data || typeof data !== 'object' || (Array.isArray(data) && !allowArray)) throw new Error('服务返回了无效的结果。')
  return data as T
}

function validState(result: VoiceprintState) {
  if (typeof result.available !== 'boolean' || typeof result.enrolled !== 'boolean') {
    throw new Error('服务未返回有效的声纹状态。')
  }
  return result
}

export async function getVoiceprintState(signal?: AbortSignal) {
  return validState(await api<VoiceprintState>('/v1/audio/voiceprint', 'GET', undefined, signal))
}

export async function enrollVoiceprint(samples: File[], signal?: AbortSignal) {
  const form = new FormData()
  for (const sample of samples) form.append('samples', sample)
  form.append('consent', 'true')
  const state = validState(await api<VoiceprintState>('/v1/audio/voiceprint/enroll', 'POST', form, signal))
  if (!state.enrolled) throw new Error('服务未确认声纹登记。')
  return state
}

export function verifyVoiceprint(sample: File, signal?: AbortSignal) {
  const form = new FormData()
  form.append('file', sample)
  return api<{ status: VoiceprintResult }>('/v1/audio/voiceprint/verify', 'POST', form, signal)
}

export async function deleteVoiceprint(signal?: AbortSignal) {
  const state = validState(await api<VoiceprintState>('/v1/audio/voiceprint', 'DELETE', undefined, signal))
  if (state.enrolled) throw new Error('服务未确认声纹删除。')
  return state
}

export async function diarizeFile(sample: File, language: string, speakerCount?: number, signal?: AbortSignal) {
  const form = new FormData()
  form.append('file', sample)
  form.append('language', language)
  if (speakerCount !== undefined) form.append('speaker_count', String(speakerCount))
  const result = await api<{ segments: SpeakerSegment[] }>('/v1/audio/diarizations', 'POST', form, signal)
  if (!Array.isArray(result.segments) || result.segments.some(segment => !segment
    || typeof segment.text !== 'string' || typeof segment.speaker !== 'string'
    || !Number.isFinite(segment.start) || !Number.isFinite(segment.end) || segment.start < 0 || segment.end < segment.start)) {
    throw new Error('服务未返回有效的转录分段。')
  }
  return result
}


export type SpeakerAccess = 'none' | 'identify' | 'manage' | 'all'
export interface StudioKey {
  id: string
  name: string
  speaker_access?: SpeakerAccess
  target_type?: 'application'
}

export const speakerAccessName: Record<SpeakerAccess, string> = {
  none: '普通调用（无声纹库权限）',
  identify: '声纹识别（只读）',
  manage: '声纹录入与识别',
  all: '所有权限',
}

export interface SpeakerProfile {
  id: string
  username: string
  created_at: string | number
  manageable: boolean
  key_ids?: string[]
}

export interface SpeakerIdentification {
  status: VoiceprintResult | 'uncertain'
  speaker_id?: string
  username?: string
  score?: number
  threshold?: number
}

function validProfile(profile: SpeakerProfile) {
  return profile && typeof profile.id === 'string' && typeof profile.username === 'string'
    && typeof profile.manageable === 'boolean'
    && (profile.key_ids === undefined || (Array.isArray(profile.key_ids)
      && profile.key_ids.every(id => typeof id === 'string')))
}

export async function listSpeakerProfiles(signal?: AbortSignal) {
  const data = await api<{ available: boolean, profiles: SpeakerProfile[] }>(
    '/v1/audio/speaker-profiles', 'GET', undefined, signal,
  )
  if (typeof data.available !== 'boolean' || !Array.isArray(data.profiles) || !data.profiles.every(validProfile)) {
    throw new Error('服务未返回有效的声纹档案。')
  }
  return data
}

export async function createSpeakerProfile(username: string, samples: File[], signal?: AbortSignal) {
  const form = new FormData()
  form.append('username', username)
  form.append('consent', 'true')
  for (const [index, sample] of samples.entries()) form.append('samples', sample, 'sample-' + (index + 1))
  const profile = await api<SpeakerProfile>('/v1/audio/speaker-profiles', 'POST', form, signal)
  if (!validProfile(profile)) throw new Error('服务未确认声纹档案录入。')
  return profile
}

export async function replaceSpeakerProfile(profile: SpeakerProfile, samples: File[], probe: File,
  sharingConsent: boolean, signal?: AbortSignal): Promise<SpeakerReplacementReport | undefined> {
  const form = new FormData()
  form.append('consent', 'true')
  form.append('sharing_consent', String(sharingConsent))
  for (const key of profile.key_ids ?? []) form.append('key_ids', key)
  for (const [index, sample] of samples.entries()) form.append('samples', sample, 'sample-' + (index + 1))
  form.append('probe', probe, 'validation-sample')
  form.append('diagnostics', 'true')
  const result = await api<{ replacement: SpeakerReplacementReport } | undefined>(
    '/api/speaker-profiles/' + encodeURIComponent(profile.id) + '/template', 'PUT', form, signal,
  )
  if (result === undefined) return undefined
  const report = comparisonReport(result.replacement)
  if (!report || report.outcome === 'candidate_rejected') throw new Error('服务未返回有效的重新录入对比。')
  return report
}

export function removeSpeakerProfile(id: string, signal?: AbortSignal) {
  return api<void>('/v1/audio/speaker-profiles/' + encodeURIComponent(id), 'DELETE', undefined, signal)
}

export async function identifySpeaker(sample: File, username?: string, signal?: AbortSignal) {
  const form = new FormData()
  form.append('file', sample, 'identify')
  if (username !== undefined) {
    form.append('username', username)
    form.append('diagnostics', 'true')
  }
  const data = await api<SpeakerIdentification>('/v1/audio/speaker-profiles/identify', 'POST', form, signal)
  if (!['match', 'no_match', 'too_short', 'uncertain'].includes(data.status)
    || (data.status === 'match' && (typeof data.username !== 'string' || typeof data.speaker_id !== 'string'))) {
    throw new Error('服务未返回有效的声纹识别结果。')
  }
  return data
}

export async function listStudioKeys(signal?: AbortSignal) {
  const keys = await api<StudioKey[]>('/api/speaker-grant-targets', 'GET', undefined, signal, true)
  if (!Array.isArray(keys)) throw new Error('服务未返回有效的密钥列表。')
  return keys
}

export async function setSpeakerProfileGrants(profileId: string, keyIds: string[], consent: boolean,
  signal?: AbortSignal) {
  const data = await api<{ key_ids: string[] }>(
    '/api/speaker-profiles/' + encodeURIComponent(profileId) + '/grants', 'PUT', { key_ids: keyIds, ...(consent ? { consent: true } : {}) }, signal,
  )
  if (!Array.isArray(data.key_ids) || data.key_ids.some(id => typeof id !== 'string')) {
    throw new Error('服务未确认授权更新。')
  }
  return data.key_ids
}
