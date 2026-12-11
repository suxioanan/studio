<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { AUDIO_TYPES, useLocalVoiceCapture } from './localVoiceCapture'
import {
  createSpeakerProfile, describeSpeakerSampleIssue, identifySpeaker, listSpeakerProfiles, listStudioKeys, removeSpeakerProfile, replaceSpeakerProfile,
  setSpeakerProfileGrants, speakerAccessName, SpeakerRequestError,
  type SpeakerIdentification, type SpeakerProfile, type SpeakerReplacementReport, type SpeakerSampleIssue, type StudioKey,
} from './speakerApi'

defineEmits<{ 'configure-keys': [] }>()
type ClipTarget = 'enroll' | 'identify' | 'probe'
const REQUIRED = 3
const MAX_BYTES = 4 * 1024 * 1024
const MAX_USERNAME = 80
const MAX_GRANTS = 32
const loading = ref(false)
const available = ref<boolean>()
const error = ref('')
const notice = ref('')
const profiles = ref<SpeakerProfile[]>([])
const samples = shallowRef<File[]>([])
const candidate = shallowRef<File>()
const username = ref('')
const personConsent = ref(false)
const enrollForm = ref<HTMLFormElement>()
const replacement = shallowRef<SpeakerProfile>()
const probe = shallowRef<File>()
const replacementSharing = ref(false)
const qualityIssues = ref<SpeakerSampleIssue[]>([])
const replacementReport = ref<SpeakerReplacementReport>()
const recordingSlot = ref<number>()
const identifyConsent = ref(false)
const verificationTarget = ref('')
const verdict = ref<SpeakerIdentification>()
const deleteTarget = ref('')
const editing = ref('')
const grantKeys = ref<StudioKey[]>([])
const keysLoaded = ref(false)
const selectedKeys = ref<string[]>([])
const previouslyShared = ref<string[]>([])
const sharingConsent = ref(false)
let currentRequest: AbortController | undefined
let disposed = false

function fail(message: string) { error.value = message }
function profileDate(profile: SpeakerProfile) {
  if (typeof profile.created_at !== 'number') return ''
  const date = new Date(profile.created_at * 1000)
  return Number.isNaN(date.valueOf()) ? '' : date.toLocaleString()
}
async function copyId(profile: SpeakerProfile) {
  if (!navigator.clipboard) throw new Error('当前地址不支持自动复制，可手动选中档案 ID。')
  await navigator.clipboard.writeText(profile.id)
  notice.value = '档案 ID 已复制。'
}
function clearSampleIssue(index: number) {
  qualityIssues.value = qualityIssues.value.filter(issue => issue.sampleIndex !== index + 1)
  replacementReport.value = undefined
}
function removeSample(index: number) {
  clearSampleIssue(index)
  samples.value = samples.value.filter((_, position) => index !== position)
  qualityIssues.value = qualityIssues.value.map(issue => issue.sampleIndex > index + 1 && issue.sampleIndex <= REQUIRED
    ? { ...issue, sampleIndex: issue.sampleIndex - 1 } : issue)
}
function accept(target: ClipTarget, file: File, index?: number) {
  error.value = notice.value = ''
  if (!file.size) { fail('没有录到音频，请重试。'); return }
  if (file.size > MAX_BYTES) { fail('单段音频不能超过 4 MiB。'); return }
  if (target === 'enroll' && personConsent.value) {
    if (index !== undefined && index < samples.value.length) {
      samples.value = samples.value.map((sample, position) => index === position ? file : sample)
      clearSampleIssue(index)
    } else if (samples.value.length < REQUIRED) {
      clearSampleIssue(samples.value.length)
      samples.value = [...samples.value, file]
    }
  } else if (target === 'probe' && personConsent.value && replacement.value) {
    clearSampleIssue(REQUIRED)
    probe.value = file
  } else if (target === 'identify' && identifyConsent.value) {
    verdict.value = undefined
    candidate.value = file
  }
}
const { recording, microphone, capture, discard } = useLocalVoiceCapture<ClipTarget>(
  (target, file) => accept(target, file, target === 'enroll' ? recordingSlot.value : undefined), fail,
)
const busy = computed(() => loading.value || Boolean(recording.value))
const expandedAccess = computed(() => selectedKeys.value.some(key => !previouslyShared.value.includes(key)))
const grantsChanged = computed(() => selectedKeys.value.length !== previouslyShared.value.length || expandedAccess.value)
const editingProfile = computed(() => profiles.value.find(profile => profile.id === editing.value))
const readyToEnroll = computed(() => available.value && personConsent.value
  && samples.value.length === REQUIRED && !qualityIssues.value.length && (replacement.value
    ? Boolean(probe.value) && (!replacement.value.key_ids?.length || replacementSharing.value)
    : username.value.trim().length > 0))
const readyToIdentify = computed(() => available.value && profiles.value.length
  && identifyConsent.value && Boolean(candidate.value))

function selectClip(target: ClipTarget, event: Event, index?: number) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) accept(target, file, index)
}
function record(target: ClipTarget, index?: number) {
  const consent = target === 'identify' ? identifyConsent.value : personConsent.value
  if (!available.value || loading.value || !consent) return
  error.value = notice.value = ''
  if (!recording.value && target === 'enroll') recordingSlot.value = index
  if (target === 'identify') verdict.value = undefined
  void capture(target)
}
function clearGrantEditor() {
  editing.value = ''
  keysLoaded.value = false
  grantKeys.value = []
  previouslyShared.value = selectedKeys.value = []
  sharingConsent.value = false
}

async function task(operation: (signal: AbortSignal) => Promise<void>) {
  if (busy.value || disposed) return
  error.value = notice.value = ''
  loading.value = true
  const request = new AbortController()
  currentRequest = request
  try { await operation(request.signal) }
  catch (failure) { if (!request.signal.aborted) fail((failure as Error).message) }
  finally {
    if (currentRequest === request) {
      currentRequest = undefined
      if (!disposed) loading.value = false
    }
  }
}

async function refresh(signal: AbortSignal) {
  const state = await listSpeakerProfiles(signal)
  available.value = state.available
  profiles.value = state.profiles
  if (!state.profiles.some(profile => profile.id === verificationTarget.value)) verificationTarget.value = ''
  clearGrantEditor()
  if (replacement.value) resetReplacement()
}

function resetReplacement() {
  replacement.value = undefined
  personConsent.value = replacementSharing.value = false
  samples.value = []
  probe.value = undefined
  username.value = ''
  qualityIssues.value = []
  replacementReport.value = undefined
}

async function beginReplacement(profile: SpeakerProfile) {
  if (busy.value || !available.value || !profile.manageable || profile.key_ids === undefined) return
  error.value = notice.value = ''
  resetReplacement()
  replacement.value = profile
  await nextTick()
  enrollForm.value?.scrollIntoView({ block: 'start' })
}

async function enroll(signal: AbortSignal) {
  if (!readyToEnroll.value) return
  try {
    if (replacement.value) {
      const current = replacement.value
      if (!probe.value) return
      const report = await replaceSpeakerProfile(current, samples.value, probe.value, replacementSharing.value, signal)
      resetReplacement()
      replacementReport.value = report
      verificationTarget.value = current.id
      verdict.value = undefined
      notice.value = report?.outcome === 'kept_old'
        ? '本次没有明显改善，已保留原声纹和授权。'
        : '独立录音验证通过，声纹已替换。用户名和已有授权未变更。'
      return
    }
    const profile = await createSpeakerProfile(username.value.trim(), samples.value, signal)
    profiles.value = [profile, ...profiles.value.filter(row => row.id !== profile.id)]
    samples.value = []
    qualityIssues.value = []
    username.value = ''
    personConsent.value = false
    notice.value = '已录入声纹档案，尚未授权给第三方。'
  } catch (failure) {
    if (failure instanceof SpeakerRequestError) {
      if (failure.replacement) replacementReport.value = failure.replacement
      if (failure.sampleIssues.length) {
        qualityIssues.value = failure.sampleIssues
      } else if (failure.sampleIndex) {
        // Backward compatibility with older servers that report only a sample number.
        const index = failure.sampleIndex - 1
        if (index === REQUIRED) probe.value = undefined
        else removeSample(index)
      }
    }
    throw failure
  }
}

async function identify(signal: AbortSignal) {
  const clip = candidate.value
  if (!readyToIdentify.value || !clip) return
  verdict.value = undefined
  try {
    const selected = profiles.value.find(profile => profile.id === verificationTarget.value)
    if (verificationTarget.value && !selected) throw new Error('所选用户名已不存在，请刷新声纹库。')
    verdict.value = await identifySpeaker(clip, selected?.username, signal)
  } finally {
    candidate.value = undefined
    identifyConsent.value = false
  }
}

async function remove(profile: SpeakerProfile, signal: AbortSignal) {
  if (!profile.manageable || deleteTarget.value !== profile.id) return
  await removeSpeakerProfile(profile.id, signal)
  profiles.value = profiles.value.filter(item => item.id !== profile.id)
  deleteTarget.value = ''
  if (editing.value === profile.id) clearGrantEditor()
  if (replacement.value?.id === profile.id) resetReplacement()
  if (verificationTarget.value === profile.id) verificationTarget.value = ''
  if (verdict.value?.speaker_id === profile.id) verdict.value = undefined
  notice.value = '档案及第三方授权已删除。'
}

async function openGrants(profile: SpeakerProfile, signal: AbortSignal) {
  if (!profile.manageable || profile.key_ids === undefined) return
  editing.value = profile.id
  sharingConsent.value = false
  keysLoaded.value = false
  previouslyShared.value = [...profile.key_ids]
  selectedKeys.value = [...profile.key_ids]
  // Include the current choices while re-fetching. Only explicitly scoped keys may be added.
  const keys = await listStudioKeys(signal)
  grantKeys.value = keys.filter(key => key.speaker_access === 'identify' || key.speaker_access === 'manage' || key.speaker_access === 'all')
  const scoped = new Set(grantKeys.value.map(key => key.id))
  previouslyShared.value = previouslyShared.value.filter(id => scoped.has(id))
  selectedKeys.value = [...previouslyShared.value]
  keysLoaded.value = true
}

async function saveGrants(signal: AbortSignal) {
  const profile = editingProfile.value
  if (!profile?.manageable || !keysLoaded.value || !grantsChanged.value
      || (expandedAccess.value && !sharingConsent.value)) return
  const keyIds = await setSpeakerProfileGrants(profile.id, selectedKeys.value, expandedAccess.value, signal)
  profiles.value = profiles.value.map(row => row.id === profile.id ? { ...row, key_ids: keyIds } : row)
  previouslyShared.value = [...keyIds]
  selectedKeys.value = [...keyIds]
  sharingConsent.value = false
  notice.value = '第三方授权已更新。'
}

watch(personConsent, allowed => {
  if (!allowed) {
    if (recording.value === 'enroll' || recording.value === 'probe') discard()
    samples.value = []
    probe.value = undefined
    qualityIssues.value = []
    replacementSharing.value = false
  }
})
watch(identifyConsent, allowed => {
  if (!allowed) {
    if (recording.value === 'identify') discard()
    candidate.value = undefined
  }
})
watch(verificationTarget, () => { verdict.value = undefined })
watch(selectedKeys, () => { sharingConsent.value = false })
onMounted(() => task(refresh))
onBeforeUnmount(() => {
  disposed = true
  currentRequest?.abort()
  samples.value = []
  candidate.value = undefined
  probe.value = undefined
})
</script>

<template>
  <p>这里为已同意的其他说话人建立独立档案。请填写与第三方系统一致的用户名（区分大小写）。系统加密保存声纹模板，不保留原始录音；浏览器只在当前页面保留待提交样本。</p>
  <p>多人声纹库不会改变实时通话过滤，也不会为匿名分角色转录添加真实身份。声纹不作为登录或敏感操作的唯一凭据。</p>
  <p v-if="available === false" role="status">声纹模型未就绪，仍可管理或删除已有档案。</p>
  <p v-else-if="available === undefined && loading" role="status">正在读取声纹库…</p>
  <p v-if="notice" role="status">{{ notice }}</p>
  <p v-if="error" class="error" role="alert">{{ error }}</p>
  <section v-if="replacementReport" aria-label="新旧声纹对比" aria-live="polite">
    <h3>同一段独立录音的新旧声纹对比</h3>
    <p>旧声纹：{{ replacementReport.old_score === null ? '无法比较' : replacementReport.old_score.toFixed(4) }}；
      新声纹：{{ replacementReport.candidate_score.toFixed(4) }}；
      通过门槛：{{ replacementReport.threshold }}。</p>
    <p v-if="replacementReport.outcome === 'improved'">本次独立录音显示新声纹有改善；建议再用不同录音验证。</p>
    <p v-else-if="replacementReport.outcome === 'kept_old'">新声纹和旧声纹接近，或分数更低，已保留原声纹。需要重录时，换一段没有背景说话的清晰录音。</p>
    <p v-else-if="replacementReport.outcome === 'candidate_rejected'">新声纹未通过，保留原声纹和授权。可换第 4 段清晰录音，或重录不一致的建模样本。</p>
    <p v-else>旧声纹无法用当前模型比较；新声纹达到原验证门槛，已替换。</p>
    <small>以上是这一段录音的相似度，不是准确率，也不是整体效果保证；0.02 只用于提示这次是否值得替换，不改变验证门槛。</small>
  </section>
  <button type="button" :disabled="busy" @click="task(refresh)">刷新声纹库</button>

  <form ref="enrollForm" @submit.prevent="task(enroll)">
    <h2>{{ replacement ? '重新录入：' + replacement.username : '录入已同意的说话人' }}</h2>
    <p v-if="replacement">前三段建立新声纹，同一段第 4 段录音分别验证旧声纹和新声纹。新声纹未通过或没有明显改善时保留旧声纹和授权。</p>
    <button v-if="replacement" type="button" :disabled="busy" @click="resetReplacement">取消重新录入</button>
    <p>请录三段同一个人的单人语音，每段建议 3–8 秒。麦克风到 8 秒自动停止；每段上传最多 20 秒、4 MiB。</p>
    <label v-if="!replacement">用户名<input v-model.trim="username" :disabled="busy || !available" required :maxlength="MAX_USERNAME" autocomplete="off"></label>
    <label><input v-model="personConsent" type="checkbox" :disabled="loading || !available">
      我确认是同一个人本人录音，并明确同意处理录音和加密保存声纹模板。
      <span v-if="!replacement">录入不会自动共享给第三方。</span>
    </label>
    <template v-if="personConsent">
      <label>添加声纹样本（{{ samples.length }}/{{ REQUIRED }}）
        <input type="file" :accept="AUDIO_TYPES" :disabled="busy || samples.length >= REQUIRED"
          @change="selectClip('enroll', $event)">
      </label>
      <button v-if="microphone" type="button" :disabled="loading || (recording && (recording !== 'enroll' || recordingSlot !== undefined)) || samples.length >= REQUIRED"
        @click="record('enroll')">{{ recording === 'enroll' ? '结束样本录音' : '录制一段样本' }}</button>
      <ol v-if="samples.length" aria-label="录入样本">
        <li v-for="(sample, index) in samples" :key="index">
          {{ sample.name }}
          <p v-for="issue in qualityIssues.filter(row => row.sampleIndex === index + 1)" :key="issue.reason" class="error">
            第 {{ issue.sampleIndex }} 段：{{ describeSpeakerSampleIssue(issue) }}
          </p>
          <label>替换第 {{ index + 1 }} 段样本<input type="file" :accept="AUDIO_TYPES" :disabled="busy"
            @change="selectClip('enroll', $event, index)"></label>
          <button v-if="microphone" type="button"
            :disabled="loading || Boolean(recording && (recording !== 'enroll' || recordingSlot !== index))"
            @click="record('enroll', index)">{{ recording === 'enroll' && recordingSlot === index ? '结束重录' : '重录第 ' + (index + 1) + ' 段' }}</button>
          <button type="button" :disabled="busy" :aria-label="'移除第 ' + (index + 1) + ' 段样本'"
            @click="removeSample(index)">移除</button>
        </li>
      </ol>
      <template v-if="replacement">
        <label>添加第 4 段独立验证录音
          <input type="file" :accept="AUDIO_TYPES" :disabled="busy" @change="selectClip('probe', $event)">
        </label>
        <button v-if="microphone" type="button" :disabled="loading || Boolean(recording && recording !== 'probe')"
          @click="record('probe')">{{ recording === 'probe' ? '结束独立验证录音' : '录制第 4 段独立验证录音' }}</button>
        <small v-if="probe">验证样本：{{ probe.name }}</small>
        <p v-for="issue in qualityIssues.filter(row => row.sampleIndex === REQUIRED + 1)" :key="issue.reason" class="error">
          第 4 段：{{ describeSpeakerSampleIssue(issue) }}
        </p>
        <label v-if="replacement.key_ids?.length">
          <input v-model="replacementSharing" type="checkbox" :disabled="busy">
          本人同意已授权的 {{ replacement.key_ids.length }} 个第三方密钥继续使用替换后的声纹。
        </label>
      </template>
      <button :disabled="busy || !readyToEnroll">{{ replacement ? '验证并替换声纹' : '录入声纹档案' }}</button>
    </template>
  </form>

  <form @submit.prevent="task(identify)">
    <h2>测试已登记说话人</h2>
    <p>只对已登记档案进行匹配；遇到不明确的结果不会猜测身份。</p>
    <label>识别范围
      <select v-model="verificationTarget" :disabled="busy || !available || !profiles.length">
        <option value="">从声纹库查找</option>
        <option v-for="profile in profiles" :key="profile.id" :value="profile.id">只验证：{{ profile.username }}</option>
      </select>
    </label>
    <label><input v-model="identifyConsent" type="checkbox" :disabled="loading || !available || !profiles.length">
      我确认录音中的说话人同意本次声纹比对。
    </label>
    <template v-if="identifyConsent">
      <label>选择测试音频<input type="file" :accept="AUDIO_TYPES" :disabled="busy" @change="selectClip('identify', $event)"></label>
      <button v-if="microphone" type="button" :disabled="loading || Boolean(recording && recording !== 'identify')"
        @click="record('identify')">{{ recording === 'identify' ? '结束测试录音' : '录制测试音频' }}</button>
      <small v-if="candidate">待比对：{{ candidate.name }}</small>
      <button :disabled="busy || !readyToIdentify">识别说话人</button>
    </template>
    <p v-if="verdict" role="status" aria-label="声纹识别结果">
      <span v-if="verdict.status === 'match'">匹配：{{ verdict.username }}</span>
      <span v-else-if="verdict.status === 'uncertain'">可能匹配多个档案，无法可靠判断。请重新录制或指定一个档案验证。</span>
      <span v-else-if="verdict.status === 'too_short'">有效说话时间太短，请录一段更长、更清晰的单人语音。</span>
      <span v-else>这段声音未匹配到指定范围内的档案。</span>
      <small v-if="typeof verdict.score === 'number' && typeof verdict.threshold === 'number'">
        比对分数 {{ verdict.score.toFixed(4) }}，通过门槛 {{ verdict.threshold }}（不是准确率）。
      </small>
    </p>
  </form>
  <small v-if="!microphone">浏览器麦克风不可用，可在本机或 HTTPS 地址访问，也可选择已获同意的音频文件。</small>

  <h2>已登记档案</h2>
  <p v-if="available !== undefined && !profiles.length">暂无档案。</p>
  <article v-for="profile in profiles" :key="profile.id" :aria-label="'声纹档案：' + profile.username">
    <b>{{ profile.username }}</b>
    <small v-if="profileDate(profile)"> · {{ profileDate(profile) }}</small>
    <small v-if="profile.key_ids !== undefined"> · {{ profile.key_ids.length ? profile.key_ids.length + ' 个专用密钥有权使用' : '未授权第三方' }}</small>
    <details>
      <summary>档案 ID</summary>
      <code>{{ profile.id }}</code>
      <button type="button" :disabled="busy" @click="task(() => copyId(profile))">复制档案 ID</button>
    </details>
    <div v-if="profile.manageable">
      <button v-if="profile.key_ids !== undefined" type="button" :disabled="busy || !available"
        @click="beginReplacement(profile)">重新录入声纹</button>
      <button v-if="profile.key_ids !== undefined" type="button" :disabled="busy"
        @click="task(signal => openGrants(profile, signal))">管理第三方授权</button>
      <button v-if="deleteTarget !== profile.id" type="button" :disabled="busy" @click="deleteTarget = profile.id">删除档案</button>
      <div v-else>
        <p>确认删除「{{ profile.username }}」的加密模板并撤销全部授权？</p>
        <button type="button" :disabled="busy" @click="task(signal => remove(profile, signal))">确认删除档案</button>
        <button type="button" :disabled="busy" @click="deleteTarget = ''">取消删除</button>
      </div>
    </div>
    <form v-if="editing === profile.id" @submit.prevent="task(saveGrants)">
      <h3>第三方授权：{{ profile.username }}</h3>
      <p>每个专用密钥只能识别明确授予的档案。取消勾选并保存即可撤销。</p>
      <p v-if="keysLoaded && !grantKeys.length">没有专用声纹密钥。普通密钥不能共享声纹。</p>
      <label v-for="key in grantKeys" :key="key.id">
        <input v-model="selectedKeys" type="checkbox" :value="key.id"
          :disabled="busy || (selectedKeys.length >= MAX_GRANTS && !selectedKeys.includes(key.id))">
        {{ key.target_type === 'application' ? '应用：' : '' }}{{ key.name }}（{{ speakerAccessName[key.speaker_access ?? 'none'] }}）
      </label>
      <label v-if="expandedAccess"><input v-model="sharingConsent" type="checkbox" :disabled="busy">
        我确认说话人本人同意将其档案用于这些新增第三方密钥对应的应用。
      </label>
      <button :disabled="busy || !keysLoaded || !grantsChanged || (expandedAccess && !sharingConsent)">保存第三方授权</button>
      <button type="button" :disabled="busy" @click="$emit('configure-keys')">管理 API 密钥</button>
      <button type="button" :disabled="busy" @click="clearGrantEditor">关闭授权设置</button>
    </form>
  </article>
</template>

<style scoped>
form { margin: 1.2rem 0; padding: .9rem; border: 1px solid #36494c; border-radius: .45rem; }
h2, h3 { margin-top: 0; font-size: 1.1rem; }
article { padding-top: .9rem; }
</style>
