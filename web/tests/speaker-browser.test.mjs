// Run: STUDIO_PLAYWRIGHT_MODULE=/path/to/@playwright/test/index.mjs node --test tests/speaker-browser.test.mjs
// Install the Chromium binary with Playwright first. No live Studio deployment or personal audio is used.
import assert from 'node:assert/strict'
import { readFile, mkdtemp, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { before, after, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const { chromium, expect } = await import(process.env.STUDIO_PLAYWRIGHT_MODULE || '@playwright/test')
let server, browser, base

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)),
    server: { host: '127.0.0.1', port: 0, strictPort: true },
  })
  await server.listen()
  base = 'http://127.0.0.1:' + server.httpServer.address().port
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
  await server?.close()
})

async function fixture(page, state = { available: true, enrolled: false }) {
  const calls = []
  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    const request = route.request()
    if (!path.startsWith('/api/') && !path.startsWith('/v1/')) return route.continue()
    const payload = (body, status = 200) => route.fulfill({ json: body, status })
    if (path === '/api/auth/status') return payload({ initialized: true })
    if (path === '/api/system/status') return payload({ ready: true })
    if (path === '/api/metrics' || path === '/api/settings') return payload({})
    if (path === '/api/realtime/status') return payload({ enabled: true, model: 'test' })
    if (path === '/v1/voices') return payload({ voices: [] })
    calls.push({ path, method: request.method(), body: request.postData() || '' })
    if (path === '/v1/audio/voiceprint/enroll') {
      if (state.rejectEnrollment) return payload({ error: { message: 'too_long', sample_index: 2 } }, 400)
      state.enrolled = true
      return payload(state)
    }
    if (path === '/v1/audio/voiceprint/verify') {
      if (state.verifyBusy) return payload({}, 429)
      return payload({ status: state.result || 'match' })
    }
    if (path === '/v1/audio/voiceprint') {
      if (request.method() === 'DELETE') state.enrolled = false
      return payload(state)
    }
    if (path === '/v1/audio/diarizations') return payload({
      segments: [
        { speaker: 'speaker_1', start: 0, end: 1.1, text: '第一句' },
        { speaker: 'speaker_2', start: 1.2, end: 3.4, text: '另一句' },
      ],
    })
    if (path === '/v1/audio/transcriptions') return payload({ text: '普通转录' })
    return payload({ error: { message: 'unknown fixture endpoint' } }, 404)
  })
  return calls
}

// A short synthetic PCM WAV fixture, only for browser file selection and Web Audio decode.
function wav(name = 'fixture.wav') {
  const buffer = Buffer.alloc(44 + 3200)
  buffer.write('RIFF', 0); buffer.writeUInt32LE(buffer.length - 8, 4); buffer.write('WAVEfmt ', 8)
  buffer.writeUInt32LE(16, 16); buffer.writeUInt16LE(1, 20); buffer.writeUInt16LE(1, 22)
  buffer.writeUInt32LE(16000, 24); buffer.writeUInt32LE(32000, 28)
  buffer.writeUInt16LE(2, 32); buffer.writeUInt16LE(16, 34)
  buffer.write('data', 36); buffer.writeUInt32LE(buffer.length - 44, 40)
  return { name, mimeType: 'audio/wav', buffer }
}
const open = async (page, name) => {
  await page.goto(base)
  await page.getByRole('button', { name, exact: true }).click()
}

test('声纹需本人同意，支持麦克风和三段上传、验证，模型离线仍可删除', async () => {
  const page = await browser.newPage()
  try {
    const state = { available: true, enrolled: false, result: 'match' }
    const calls = await fixture(page, state)
    await page.addInitScript(() => {
      window.micStops = 0
      Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {
        value: async () => ({ getTracks: () => [{ stop: () => { window.micStops++ } }] }),
      })
      window.MediaRecorder = class {
        state = 'inactive'; mimeType = 'audio/webm';
        start() { this.state = 'recording' }
        stop() {
          this.state = 'inactive'
          this.ondataavailable?.({ data: new Blob(['mock audio'], { type: this.mimeType }) })
          this.onstop?.()
        }
      }
    })
    await open(page, '声纹管理')
    const consent = page.getByRole('checkbox', { name: /我同意 Studio/ })
    await expect(consent).toBeEnabled()
    await expect(page.getByRole('button', { name: '登记声纹', exact: true })).toHaveCount(0)
    await consent.check()
    await page.getByRole('button', { name: '录制登记样本' }).click()
    await page.getByRole('button', { name: '结束本段录音' }).click()
    await expect(page.getByText('voice-1.webm')).toBeVisible()
    assert.equal(await page.evaluate(() => window.micStops), 1)
    await page.getByLabel(/添加登记样本/).setInputFiles(wav('sample-2.wav'))
    await expect(page.getByRole('button', { name: '登记声纹', exact: true })).toBeDisabled()
    await page.getByLabel(/添加登记样本/).setInputFiles(wav('sample-3.wav'))
    await page.getByRole('button', { name: '登记声纹', exact: true }).click()
    await expect(page.getByText('声纹已登记。')).toBeVisible()
    const enrollment = calls.find(call => call.path.endsWith('/enroll'))
    assert.equal(enrollment.body.match(/name="samples"/g).length, 3)
    assert.match(enrollment.body, /name="consent"[\s\S]*true/)
    await expect(page.getByText('voice-1.webm')).toHaveCount(0)

    await page.getByLabel('选择验证音频').setInputFiles(wav('another.wav'))
    await page.getByRole('button', { name: '验证声纹', exact: true }).click()
    await expect(page.getByText('与已登记声纹匹配。')).toBeVisible()
    await expect(page.getByText(/待验证/)).toHaveCount(0)
    state.result = 'too_short'
    await page.getByLabel('选择验证音频').setInputFiles(wav('short.wav'))
    await page.getByRole('button', { name: '验证声纹', exact: true }).click()
    await expect(page.getByText(/有效说话时间太短/)).toBeVisible()
    state.verifyBusy = true
    await page.getByLabel('选择验证音频').setInputFiles(wav('busy.wav'))
    await page.getByRole('button', { name: '验证声纹', exact: true }).click()
    await expect(page.getByRole('alert')).toHaveText('推理忙，请稍后重试。')

    state.available = false
    await page.getByRole('button', { name: '刷新声纹状态' }).click()
    await expect(page.getByText(/已登记声纹.*未就绪/)).toBeVisible()
    await expect(page.getByRole('button', { name: '验证声纹', exact: true })).toBeDisabled()
    await page.getByRole('button', { name: '删除声纹' }).click()
    await expect(page.getByText('已删除已登记声纹。')).toBeVisible()
    assert.ok(calls.some(call => call.method === 'DELETE'))
  } finally { await page.close() }
})

test('文件转录默认不区分角色，开启后展示匿名标签、时段并提交人数与语言', async () => {
  const page = await browser.newPage()
  try {
    const calls = await fixture(page)
    await open(page, '语音识别')
    await page.getByLabel('音频文件').setInputFiles(wav())
    await page.getByRole('button', { name: '识别', exact: true }).click()
    await expect(page.getByText('普通转录')).toBeVisible()
    await page.getByRole('checkbox', { name: /区分不同说话人/ }).check()
    await expect(page.getByText('普通转录')).toHaveCount(0)
    await page.getByLabel('语言').selectOption('ja')
    const count = page.getByLabel('最多说话人数（可选）')
    await expect(count.locator('option')).toHaveCount(7)
    await count.selectOption('2')
    await page.getByRole('button', { name: '分角色转录' }).click()
    const output = page.getByRole('list', { name: '分角色转录结果' })
    await expect(output).toContainText('说话人 1')
    await expect(output).toContainText('说话人 2')
    await expect(output).toContainText('0:01.2–0:03.4')
    await expect(output).toContainText('另一句')
    const diarize = calls.find(call => call.path.endsWith('/diarizations'))
    assert.match(diarize.body, /name="speaker_count"\r\n\r\n2/)
    assert.match(diarize.body, /name="language"\r\n\r\nja/)
  } finally { await page.close() }
})

test('实时对话默认无参数，显式开启才启用过滤，拒绝事件不清空上一轮', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page, { available: true, enrolled: true })
    const connections = []
    await page.routeWebSocket('**/v1/realtime*', socket => {
      connections.push(socket)
      const gated = new URL(socket.url()).searchParams.get('speaker_filter') === '1'
      socket.send(JSON.stringify({
        type: 'ready', llm: true, playback_guard: true, button_interrupt: true,
        ...(gated ? { speaker_filter: true } : {}),
      }))
    })
    await open(page, '实时对话')
    const toggle = page.getByRole('checkbox', { name: '只响应已登记的声音' })
    await expect(toggle).toBeEnabled()
    await expect(toggle).not.toBeChecked()
    const file = page.getByLabel('使用音频文件调试')
    await file.setInputFiles(wav())
    const disconnect = page.getByRole('button', { name: '断开', exact: true })
    await expect(disconnect).toBeEnabled()
    assert.equal(new URL(connections[0].url()).search, '')
    await disconnect.click()
    await toggle.check()
    await file.setInputFiles(wav())
    await expect(disconnect).toBeEnabled()
    assert.equal(new URL(connections[1].url()).search, '?speaker_filter=1')
    connections[1].send(JSON.stringify({ type: 'speech.start', turn: 1 }))
    connections[1].send(JSON.stringify({ type: 'transcript.final', turn: 1, text: '已接收已登记说话人的提问' }))
    connections[1].send(JSON.stringify({ type: 'reply.delta', turn: 1, text: '这一轮已开始回复' }))
    connections[1].send(Buffer.alloc(24000))
    await expect(page.getByText('这一轮已开始回复')).toBeVisible()
    connections[1].send(JSON.stringify({ type: 'speaker.rejected', reason: 'no_match' }))
    await expect(page.getByText('这段声音与登记声纹不匹配，未交给助手。')).toBeVisible()
    await expect(page.getByText('已接收已登记说话人的提问')).toBeVisible()
    await expect(page.getByText('这一轮已开始回复')).toBeVisible()
    await expect(page.getByRole('button', { name: '打断回复' })).toBeEnabled()
  } finally { await page.close() }
})

test('服务器没确认声纹过滤时，客户端停止而不是回落到普通会话', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page, { available: true, enrolled: true })
    const received = []
    await page.routeWebSocket('**/v1/realtime*', socket => {
      socket.onMessage(message => received.push(message))
      socket.send(JSON.stringify({ type: 'ready', llm: true }))
    })
    await open(page, '实时对话')
    const toggle = page.getByRole('checkbox', { name: '只响应已登记的声音' })
    await toggle.check()
    await page.getByLabel('使用音频文件调试').setInputFiles(wav())
    await expect(page.getByRole('alert')).toHaveText('服务端未确认声纹过滤，已停止连接。')
    assert.deepEqual(received, [])
  } finally { await page.close() }
})

test('录音 8 秒自动停止，服务拒绝单段时保留另外两段', async () => {
  const page = await browser.newPage()
  try {
    const state = { available: true, enrolled: false, rejectEnrollment: true }
    await fixture(page, state)
    await page.clock.install()
    await page.addInitScript(() => {
      Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {
        value: async () => ({ getTracks: () => [{ stop() {} }] }),
      })
      window.MediaRecorder = class {
        state = 'inactive'; mimeType = 'audio/webm';
        start() { this.state = 'recording' }
        stop() {
          this.state = 'inactive'
          this.ondataavailable?.({ data: new Blob(['mock audio'], { type: 'audio/webm' }) })
          this.onstop?.()
        }
      }
    })
    await open(page, '声纹管理')
    await page.getByRole('checkbox', { name: /我同意 Studio/ }).check()
    await page.getByRole('button', { name: '录制登记样本' }).click()
    await expect(page.getByRole('button', { name: '结束本段录音' })).toBeVisible()
    await page.clock.runFor(8100)
    await expect(page.getByText('voice-1.webm')).toBeVisible()
    const picker = page.getByLabel(/添加登记样本/)
    await picker.setInputFiles(wav('too-long.wav'))
    await picker.setInputFiles(wav('third.wav'))
    await page.getByRole('button', { name: '登记声纹', exact: true }).click()
    await expect(page.getByRole('alert')).toHaveText(/第 2 段：上传音频超过 20 秒/)
    await expect(page.getByText('too-long.wav')).toHaveCount(0)
    await expect(page.getByText('voice-1.webm')).toBeVisible()
    await expect(page.getByText('third.wav')).toBeVisible()
    await expect(page.getByLabel(/添加登记样本/)).toBeEnabled()
    state.rejectEnrollment = false
    await picker.setInputFiles(wav('replacement.wav'))
    await page.getByRole('button', { name: '登记声纹', exact: true }).click()
    await expect(page.getByText('声纹已登记。')).toBeVisible()
  } finally { await page.close() }
})

async function galleryFixture(page, state) {
  await fixture(page)
  const calls = []
  const requestLog = route => {
    const req = route.request()
    const call = { method: req.method(), path: new URL(req.url()).pathname, body: req.postData() || '' }
    calls.push(call)
    return call
  }
  const keys = [
    { id: 'k-normal', name: '旧普通密钥', speaker_access: 'none' },
    { id: 'k-reader', name: '客服识别密钥', speaker_access: 'identify' },
    { id: 'k-manager', name: '录音工作台密钥', speaker_access: 'manage' },
  ]
  await page.route('**/api/speaker-grant-targets', route => route.fulfill({ json: keys }))
  await page.route('**/api/keys', route => {
    const call = requestLog(route)
    if (call.method === 'GET') return route.fulfill({ json: keys })
    const body = JSON.parse(call.body)
    keys.push({ id: 'created-' + keys.length, name: body.name, speaker_access: body.speaker_access || 'none' })
    return route.fulfill({ json: { key: 'test-secret-once-' + keys.length, speaker_access: body.speaker_access || 'none' } })
  })
  await page.route('**/api/speaker-profiles/*/grants', route => {
    const call = requestLog(route)
    const profile = state.rows.find(row => call.path.includes('/' + row.id + '/'))
    const body = JSON.parse(call.body)
    const increases = body.key_ids.some(key => !profile.key_ids.includes(key))
    if (increases && body.consent !== true) return route.fulfill({ status: 400,
      json: { error: { message: 'sharing_consent_required' } } })
    profile.key_ids = body.key_ids
    return route.fulfill({ json: { key_ids: profile.key_ids } })
  })
  await page.route('**/v1/audio/speaker-profiles*', route => {
    const call = requestLog(route)
    if (call.method === 'GET') return route.fulfill({ json: { available: state.available, profiles: state.rows } })
    if (state.rejectClip) {
      return route.fulfill({ status: 400, json: { error: { message: 'too_long', sample_index: 2 } } })
    }
    const username = /name="username"\r\n\r\n([^\r\n]+)/.exec(call.body)[1]
    const profile = { id: 'profile-studio-test', username, key_ids: [], manageable: true, created_at: 1711220000 }
    state.rows.push(profile)
    return route.fulfill({ status: 201, json: profile })
  })
  await page.route('**/v1/audio/speaker-profiles/**', route => {
    const call = requestLog(route)
    if (call.path.endsWith('/identify')) return route.fulfill({ json: state.verdict || { status: 'uncertain' } })
    const id = call.path.split('/').pop()
    state.rows = state.rows.filter(row => row.id !== id)
    return route.fulfill({ status: 204 })
  })
  return calls
}

test('多人声纹独立告知和录入、8 秒自动停止、只移除服务端指出的超时样本', async () => {
  const page = await browser.newPage()
  try {
    const state = { available: true, rows: [], rejectClip: true }
    const calls = await galleryFixture(page, state)
    await page.clock.install()
    await page.addInitScript(() => {
      window.galleryMicStops = 0
      Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {
        value: async () => ({ getTracks: () => [{ stop() { window.galleryMicStops++ } }] }),
      })
      window.MediaRecorder = class {
        state = 'inactive'; mimeType = 'audio/webm';
        start() { this.state = 'recording' }
        stop() {
          this.state = 'inactive'
          this.ondataavailable?.({ data: new Blob(['mock audio'], { type: 'audio/webm' }) })
          this.onstop?.()
        }
      }
    })
    await open(page, '多人声纹库')
    await expect(page.getByRole('button', { name: '录入声纹档案' })).toHaveCount(0)
    await page.getByLabel('用户名').fill('会议访客 A')
    await page.getByRole('checkbox', { name: /本人录音，并明确同意/ }).check()
    await page.getByRole('button', { name: '录制一段样本' }).click()
    await expect(page.getByRole('button', { name: '结束样本录音' })).toBeVisible()
    await page.clock.runFor(8100)
    await expect(page.getByText('voice-1.webm')).toBeVisible()
    assert.equal(await page.evaluate(() => window.galleryMicStops), 1)
    const input = page.getByLabel(/添加声纹样本/)
    await input.setInputFiles(wav('long-second.wav'))
    await input.setInputFiles(wav('other-third.wav'))
    await page.getByRole('button', { name: '录入声纹档案' }).click()
    await expect(page.getByRole('alert')).toHaveText(/第 2 段：上传音频超过 20 秒/)
    await expect(page.getByText('long-second.wav')).toHaveCount(0)
    await expect(page.getByRole('list', { name: '录入样本' }).getByRole('listitem')).toHaveCount(2)
    state.rejectClip = false
    await input.setInputFiles(wav('replacement.wav'))
    await page.getByRole('button', { name: '录入声纹档案' }).click()
    await expect(page.getByRole('article', { name: '声纹档案：会议访客 A' })).toContainText('未授权第三方')
    const upload = calls.filter(call => call.method === 'POST').at(-1)
    assert.equal(upload.body.match(/name="samples"/g).length, 3)
    assert.match(upload.body, /name="consent"[\s\S]*true/)
    assert.doesNotMatch(upload.body, /replacement\.wav|other-third\.wav|voice-1\.webm/)
  } finally { await page.close() }
})

test('多人档案的新增密钥授权单独记录同意，离线也能撤销和删除', async () => {
  const page = await browser.newPage()
  try {
    const state = { available: false, rows: [{ id: 'speaker-safe-1', username: '已同意的用户名',
      created_at: 1711220000, manageable: true, key_ids: [] }] }
    const calls = await galleryFixture(page, state)
    await open(page, '多人声纹库')
    await expect(page.getByText('声纹模型未就绪，仍可管理或删除已有档案。')).toBeVisible()
    await page.getByRole('button', { name: '管理第三方授权' }).click()
    const key = page.getByRole('checkbox', { name: /客服识别密钥/ })
    await expect(page.getByText('旧普通密钥')).toHaveCount(0)
    await key.check()
    const save = page.getByRole('button', { name: '保存第三方授权' })
    await expect(save).toBeDisabled()
    await page.getByRole('checkbox', { name: /本人同意将其档案用于这些新增/ }).check()
    await save.click()
    await expect(page.getByText('第三方授权已更新。')).toBeVisible()
    await key.uncheck()
    await expect(save).toBeEnabled()
    await save.click()
    await expect(page.getByRole('article', { name: '声纹档案：已同意的用户名' })).toContainText('未授权第三方')
    assert.deepEqual(calls.filter(call => call.method === 'PUT').map(call => JSON.parse(call.body)),
      [{ key_ids: ['k-reader'], consent: true }, { key_ids: [] }])
    await page.getByRole('button', { name: '删除档案', exact: true }).click()
    await page.getByRole('button', { name: '确认删除档案' }).click()
    await expect(page.getByText('档案及第三方授权已删除。')).toBeVisible()
    await expect(page.getByRole('article', { name: '声纹档案：已同意的用户名' })).toHaveCount(0)
  } finally { await page.close() }
})

test('指定声纹档案或全库识别，无法可靠判断时不冒用姓名', async () => {
  const page = await browser.newPage()
  try {
    const profile = { id: 'speaker-safe-2', username: '账号 B', created_at: 1711220000, manageable: true, key_ids: [] }
    const state = { available: true, rows: [profile], verdict: { status: 'uncertain' } }
    const calls = await galleryFixture(page, state)
    await open(page, '多人声纹库')
    await page.getByLabel('识别范围').selectOption(profile.id)
    const consent = page.getByRole('checkbox', { name: /同意本次声纹比对/ })
    const candidate = page.getByLabel('选择测试音频')
    const match = page.getByRole('button', { name: '识别说话人' })
    await consent.check()
    await candidate.setInputFiles(wav())
    await match.click()
    const verdict = page.getByRole('status', { name: '声纹识别结果' })
    await expect(verdict).toHaveText(/无法可靠判断/)
    assert.match(calls.find(call => call.path.endsWith('/identify')).body, /name="username"\r\n\r\n账号 B/)
    await page.getByLabel('识别范围').selectOption('')
    await expect(verdict).toHaveCount(0)
    state.verdict = { status: 'match', speaker_id: profile.id, username: profile.username }
    await consent.check()
    await candidate.setInputFiles(wav())
    await match.click()
    await expect(verdict).toHaveText('匹配：账号 B')
    assert.doesNotMatch(calls.filter(call => call.path.endsWith('/identify')).at(-1).body, /name="(?:speaker_id|username)"/)
  } finally { await page.close() }
})

test('重新录入需要独立第四段和共享同意，失败保留三段，成功保留原档案', async () => {
  const page = await browser.newPage()
  try {
    const profile = { id: 'replace-fixture', username: '测试替换', created_at: 1711220000,
      manageable: true, key_ids: ['k-reader'] }
    await galleryFixture(page, { available: true, rows: [profile] })
    let writes = 0
    await page.route('**/api/speaker-profiles/replace-fixture/template', route => {
      writes++
      const body = route.request().postData()
      assert.equal(route.request().method(), 'PUT')
      assert.equal(body.match(/name="samples"/g).length, 3)
      assert.match(body, /name="probe"/)
      assert.match(body, /name="sharing_consent"[\s\S]*true/)
      return writes === 1
        ? route.fulfill({ status: 422, json: { error: { message: 'replacement_probe_no_match', sample_index: 4 } } })
        : route.fulfill({ status: 204 })
    })
    await open(page, '多人声纹库')
    await page.getByRole('button', { name: '重新录入声纹' }).click()
    await page.getByRole('checkbox', { name: /本人录音，并明确同意/ }).check()
    const samples = page.getByLabel(/添加声纹样本/)
    for (const name of ['one.wav', 'two.wav', 'three.wav']) await samples.setInputFiles(wav(name))
    const submit = page.getByRole('button', { name: '验证并替换声纹' })
    const probe = page.getByLabel('添加第 4 段独立验证录音')
    await expect(submit).toBeDisabled()
    await probe.setInputFiles(wav('first-probe.wav'))
    await expect(submit).toBeDisabled()
    await page.getByRole('checkbox', { name: /继续使用替换后的声纹/ }).check()
    await submit.click()
    await expect(page.getByRole('alert')).toContainText('原声纹和授权未改动')
    await expect(page.getByRole('list', { name: '录入样本' }).getByRole('listitem')).toHaveCount(3)
    await expect(submit).toBeDisabled()
    await probe.setInputFiles(wav('second-probe.wav'))
    await submit.click()
    await expect(page.getByText(/独立录音验证通过/)).toBeVisible()
    await expect(page.getByLabel('识别范围')).toHaveValue(profile.id)
    await expect(page.getByRole('article', { name: '声纹档案：测试替换' })).toContainText('1 个专用密钥有权使用')
  } finally { await page.close() }
})

test('普通密钥不提升权限，能主动创建专用密钥且默认遮蔽一次性值', async () => {
  const page = await browser.newPage()
  try {
    const calls = await galleryFixture(page, { available: true, rows: [] })
    await open(page, 'API 密钥')
    await expect(page.getByText(/旧普通密钥.*无声纹库权限/)).toBeVisible()
    const scope = page.getByLabel('密钥用途')
    const name = page.getByLabel('密钥名称')
    const create = page.getByRole('button', { name: '创建', exact: true })
    await expect(scope).toHaveValue('none')
    await name.fill('普通工作流')
    await create.click()
    await expect(page.getByText(/普通工作流.*无声纹库权限/)).toBeVisible()
    await name.fill('专门验声')
    await scope.selectOption('identify')
    await create.click()
    await expect(page.getByText(/专门验声.*声纹识别/)).toBeVisible()
    await expect(page.getByText('test-secret-once-5')).toHaveCount(0)
    await expect(page.getByRole('button', { name: '复制密钥' })).toBeEnabled()
    await page.getByRole('button', { name: '查看密钥' }).click()
    await expect(page.getByText('test-secret-once-5')).toBeVisible()
    await page.getByRole('button', { name: '多人声纹库', exact: true }).click()
    await page.getByRole('button', { name: 'API 密钥', exact: true }).click()
    await expect(page.getByText('test-secret-once-5')).toHaveCount(0)
    assert.deepEqual(calls.filter(call => call.method === 'POST').map(call => JSON.parse(call.body)),
      [{ name: '普通工作流' }, { name: '专门验声', speaker_access: 'identify' }])
  } finally { await page.close() }
})

test('所有权限需明确确认，创建后可在声纹库单独授权', async () => {
  const page = await browser.newPage()
  try {
    const profile = { id: 'scope-all-fixture', username: '已同意的用户', created_at: 1711220000,
      manageable: true, key_ids: [] }
    const calls = await galleryFixture(page, { available: true, rows: [profile] })
    await open(page, 'API 密钥')
    await page.getByLabel('密钥名称').fill('业务集成')
    const scope = page.getByLabel('密钥用途')
    const create = page.getByRole('button', { name: '创建', exact: true })
    const consent = page.getByRole('checkbox', { name: /确认创建可调用全部业务 API/ })
    await scope.selectOption('all')
    await expect(create).toBeDisabled()
    await consent.check()
    await scope.selectOption('manage')
    await scope.selectOption('all')
    await expect(create).toBeDisabled()
    await consent.check()
    await create.click()
    await expect(page.getByText(/业务集成.*所有权限/)).toBeVisible()
    await expect(scope).toHaveValue('none')
    await page.getByRole('button', { name: '多人声纹库', exact: true }).click()
    await page.getByRole('button', { name: '管理第三方授权' }).click()
    const key = page.getByRole('checkbox', { name: /业务集成.*所有权限/ })
    await expect(key).not.toBeChecked()
    await key.check()
    await expect(page.getByRole('button', { name: '保存第三方授权' })).toBeDisabled()
    await page.getByRole('checkbox', { name: /本人同意将其档案用于这些新增/ }).check()
    await page.getByRole('button', { name: '保存第三方授权' }).click()
    await expect(page.getByText('第三方授权已更新。')).toBeVisible()
    assert.deepEqual(calls.filter(call => call.method === 'POST').map(call => JSON.parse(call.body)),
      [{ name: '业务集成', speaker_access: 'all' }])
  } finally { await page.close() }
})

test('转录任务支持批量上传、重新进入查看完成结果、取消和重试', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page)
    const routePath = '/v1/audio/transcription-jobs'
    const jobs = []
    const submitted = new Set()
    await page.route('**/v1/audio/transcription-jobs**', async route => {
      const req = route.request()
      const parts = new URL(req.url()).pathname.slice(routePath.length).split('/').filter(Boolean)
      if (!parts.length && req.method() === 'POST') {
        const key = (await req.allHeaders())['idempotency-key']
        assert.match(key, /^[a-z0-9]{32}$/)
        assert.ok(!submitted.has(key))
        submitted.add(key)
        const nam = ['first.wav', 'second.wav'][jobs.length]
        const job = { id: 'job-' + jobs.length, name: nam, status: 'queued', done: 0, total: 2 }
        jobs.push(job)
        return route.fulfill({ status: 202, json: job })
      }
      if (!parts.length) return route.fulfill({ json: { jobs } })
      const [id, action] = parts
      const job = jobs.find(row => row.id === id)
      if (action === 'cancel') {
        job.status = 'cancelled'
        return route.fulfill({ json: job })
      }
      if (action === 'retry') {
        job.status = 'queued'
        job.retryable = false
        return route.fulfill({ status: 202, json: job })
      }
      if (action === 'result') return route.fulfill({ json: { text: '第三方任务结果', segments: [
        { start: 0, end: 1.2, text: '第三方任务结果' },
      ], subtitle_timing: 'model_segments', cues: [
        { start: .021, end: .065, text: '第三方' },
        { start: .066, end: .094, text: '任务结果' },
      ] } })
      return route.fulfill({ status: 404 })
    })
    await open(page, '转录任务')
    await page.getByLabel('选择录音文件').setInputFiles([wav('first.wav'), wav('second.wav')])
    await page.getByRole('button', { name: '提交转录任务' }).click()
    await expect(page.getByText('已提交 2 个任务', { exact: false })).toBeVisible()
    await expect(page.getByRole('article', { name: '任务：first.wav' })).toBeVisible()
    const tab = page.getByRole('button', { name: '转录任务', exact: true })
    await page.getByRole('button', { name: '概览', exact: true }).click()
    jobs[0].status = 'completed'
    jobs[0].done = 2
    await tab.click()
    const first = page.getByRole('article', { name: '任务：first.wav' })
    const second = page.getByRole('article', { name: '任务：second.wav' })
    await first.getByRole('button', { name: '查看结果' }).click()
    await expect(page.getByRole('region', { name: '转录结果' })).toContainText('第三方任务结果')
    await expect(first.getByText('使用转写模型的分段时间戳。')).toBeVisible()
    await first.getByLabel(/选择原录音/).setInputFiles(wav('first.wav'))
    await expect(first.getByLabel('原录音', { exact: true })).toHaveAttribute('src', /^blob:/)
    await first.getByRole('button', { name: '听第 1 段' }).click()
    await expect.poll(() => first.getByLabel('原录音', { exact: true }).evaluate(audio => audio.currentTime)).toBeGreaterThan(.015)
    await first.getByLabel('第 1 段字幕').fill('校对后 <文本>')
    await first.getByLabel('匿名说话人').nth(0).selectOption('说话人 1')
    await first.getByLabel('匿名说话人').nth(1).selectOption('说话人 2')
    await first.getByLabel('合并匿名标签').selectOption('说话人 2')
    await first.getByLabel('并入标签').selectOption('说话人 1')
    await first.getByRole('button', { name: '合并说话人标签' }).click()
    await expect(first.getByLabel('匿名说话人').nth(1)).toHaveValue('说话人 1')
    for (const kind of ['srt','vtt','json']) {
      const downloaded = page.waitForEvent('download')
      await first.getByRole('button', { name: '导出 ' + kind.toUpperCase() }).click()
      const file = await downloaded
      assert.equal(file.suggestedFilename(), 'studio-transcription.' + kind)
      const content = await readFile(await file.path(), 'utf8')
      if (kind === 'json') assert.equal(JSON.parse(content).cues[0].text, '校对后 <文本>')
      else {
        assert.match(content, /校对后 &lt;文本&gt;/)
        assert.match(content, kind === 'srt' ? /00:00:00,021 --> 00:00:00,065/ : /^WEBVTT[\s\S]*00:00:00\.021 --> 00:00:00\.065/)
      }
    }
    jobs[1].status = 'failed'
    jobs[1].retryable = true
    await page.getByRole('button', { name: '刷新任务' }).click()
    await second.getByRole('button', { name: '重试任务' }).click()
    await expect(second).toContainText('排队中')
    await second.getByRole('button', { name: '取消任务' }).click()
    await expect(second).toContainText('已取消')
  } finally { await page.close() }
})

test('声音复刻要求来源和同意，只下载已标记的合成音频，可撤销音色', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page)
    const voices = []
    let enrolled = 0, synthesized = 0, revoked = 0
    await page.route('**/api/voice-replicas**', async route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      if (request.method() === 'GET') return route.fulfill({ json: { available: true, can_store_reference: true, voices } })
      if (request.method() === 'DELETE') { revoked++; return route.fulfill({ status: 204 }) }
      if (path.endsWith('/speech')) {
        synthesized++
        assert.equal(JSON.parse(request.postData()).language, 'chinese')
        if (synthesized === 1) return route.fulfill({ status: 422, json: { error: { message: 'replica_output_limit' } } })
        return route.fulfill({ status: 200, body: wav().buffer, headers: {
          'Content-Type': 'audio/wav', 'X-Studio-Synthetic': 'voice-replica',
        } })
      }
      enrolled++
      if (request.postDataBuffer()) {
        assert.match(request.postDataBuffer().toString(), /name="consent_kind"[\s\S]*authorized/)
      }
      const voice = { id: 'synthetic-test-voice', name: '测试授权音色', consent_kind: 'authorized', created_at: 1 }
      voices.push(voice)
      return route.fulfill({ status: 201, json: voice })
    })
    await open(page, '声音复刻')
    await page.getByLabel('音色名称').fill('测试授权音色')
    await page.getByLabel('授权来源').selectOption('authorized')
    await expect(page.getByRole('button', { name: '保存授权音色' })).toHaveCount(0)
    await page.getByRole('checkbox', { name: /本人同意用此录音/ }).check()
    await expect(page.getByRole('button', { name: '保存授权音色' })).toBeDisabled()
    await page.getByLabel('参考录音', { exact: true }).setInputFiles(wav('fixture-replica.wav'))
    await page.getByLabel('参考录音逐字原文').fill('这是测试用的参考音频。')
    await page.getByRole('button', { name: '保存授权音色' }).click()
    await expect(page.getByText('音色已保存在本机加密的复刻库。')).toBeVisible()
    await page.getByLabel('待合成文字').fill('这是一段合成试听。')
    await page.getByRole('button', { name: '生成合成语音' }).click()
    await expect(page.getByRole('alert')).toContainText('达到了长度上限')
    await expect(page.getByRole('link', { name: '下载合成 WAV' })).toHaveCount(0)
    await page.getByLabel('待合成文字').fill('缩短后的试听。')
    await page.getByRole('button', { name: '生成合成语音' }).click()
    await expect(page.getByText('AI 合成音频，不是原声录音')).toBeVisible()
    const downloading = page.waitForEvent('download')
    await page.getByRole('link', { name: '下载合成 WAV' }).click()
    assert.equal((await downloading).suggestedFilename(), 'studio-synthetic-voice.wav')
    await page.getByRole('button', { name: '撤销音色', exact: true }).click()
    await page.getByRole('button', { name: '确认撤销音色' }).click()
    await expect(page.getByText('暂无音色。')).toBeVisible()
    await expect(page.getByRole('link', { name: '下载合成 WAV' })).toHaveCount(0)
    assert.deepEqual([enrolled, synthesized, revoked], [1, 2, 1])
  } finally { await page.close() }
})

function narrationWav(level) {
  const part = wav()
  const buffer = Buffer.from(part.buffer)
  buffer.writeUInt32LE(24000, 24)
  buffer.writeUInt32LE(48000, 28)
  for (let i = 44; i < buffer.length; i += 2) buffer.writeInt16LE(level, i)
  return buffer
}

test('长文队列暂停续跑、失败保留已完成段、只改一段并合并带标记的 WAV', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page)
    await voiceMicrophoneFixture(page)
    await page.route('**/api/voice-command/transcribe', route => route.fulfill({json:{
      transcript:'暂停配音。', command:{action:'pause_narration'},
    }}))
    const lines = ['第一段句子。', '第二段句子。', '第三段句子。']
    const calls = []
    let releaseFirst
    let waitFirst = new Promise(resolve => { releaseFirst = resolve })
    await page.route('**/api/voice-replicas**', async route => {
      const request = route.request()
      if (request.method() === 'GET') return route.fulfill({ json: { available: true, can_store_reference: true,
        voices: [{id:'test-voice', name:'本机授权测试音色',consent_kind:'self',created_at:1}] } })
      const value = JSON.parse(request.postData()).text
      calls.push(value)
      if (calls.length === 1) await waitFirst
      if (calls.length === 2) return route.fulfill({ status: 429, json: {error:{message:'replica_busy'}} })
      const level = value === '改过的第二段。' ? 950 : lines.indexOf(value) + 100
      return route.fulfill({ status: 200, body: narrationWav(level), headers: {
        'Content-Type': 'audio/wav', 'X-Studio-Synthetic': 'voice-replica',
      } })
    })

    await open(page, '声音复刻')
    await page.getByText('长文分段配音', { exact:true }).click()
    await page.getByLabel('长文配音稿').fill(lines.join('\n'))
    await page.getByRole('button', { name: '拆分长文' }).click()
    await expect(page.getByText('已生成 0 / 3 段')).toBeVisible()
    const resume = page.getByRole('button', { name: '生成未完成段落' })
    await resume.click()
    await expect(page.getByText('生成中…', { exact:true })).toBeVisible()
    await page.getByText('语音指令', {exact:true}).click()
    await heldVoiceCommand(page)
    await expect(page.getByText('已请求暂停：当前段生成完后不再继续。')).toBeVisible()
    releaseFirst()
    await expect(page.getByText('已生成 1 / 3 段')).toBeVisible()
    await expect(resume).toBeEnabled()
    assert.deepEqual(calls, [lines[0]])

    await resume.click()
    await expect(page.getByRole('alert')).toContainText('正在生成另一段')
    await expect(page.getByText('已生成 1 / 3 段')).toBeVisible()
    await resume.click()
    await expect(page.getByText('已生成 3 / 3 段')).toBeVisible()

    const row = page.getByRole('list', { name: '长文配音分段' }).getByRole('listitem').nth(1)
    await page.getByLabel('第 2 段', { exact: true }).fill('改过的第二段。')
    await expect(page.getByText('已生成 2 / 3 段')).toBeVisible()
    await expect(page.getByRole('button', { name: '合并长文 WAV' })).toBeDisabled()
    await row.getByRole('button', { name: '只生成这一段' }).click()
    await expect(page.getByText('已生成 3 / 3 段')).toBeVisible()
    await page.getByRole('button', { name: '合并长文 WAV' }).click()
    const pending = page.waitForEvent('download')
    await page.getByRole('link', { name: '下载合并 WAV' }).click()
    const file = await pending
    assert.equal(file.suggestedFilename(), 'studio-synthetic-narration.wav')
    const result = await readFile(await file.path())
    assert.match(result.subarray(0, 12).toString(), /^RIFF....WAVE/s)
    const part = wav().buffer.length - 44, pauseBytes = 9600
    assert.equal(result.readUInt32LE(4), result.length - 8)
    assert.equal(result.readUInt32LE(24), 24000)
    assert.equal(result.readUInt32LE(40), part * 3 + pauseBytes * 2)
    assert.equal(result.readInt16LE(44), 100)
    assert.equal(result.readInt16LE(44 + part), 0)
    assert.equal(result.readInt16LE(44 + part + pauseBytes), 950)
    assert.equal(result.readInt16LE(44 + 2 * (part + pauseBytes)), 102)
    assert.ok(result.includes(Buffer.from('synthetic replica narration')))
    assert.deepEqual(calls, [lines[0], lines[1], lines[1], lines[2], '改过的第二段。'])
  } finally { await page.close() }
})

test('长文拆分保留文本、不拆开代理项，并拒绝拼接不匹配的 WAV', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page)
    await open(page, '声音复刻')
    const result = await page.evaluate(async (wavBytes) => {
      const { splitNarration, narrationPCM } = await import('/src/narration.ts')
      const draft = ('中文句子有标点。夹杂 emoji 😺 和英文 text；下一句还会继续。').repeat(6) + '\n最后是独立一段。'
      const segments = splitNarration(draft)
      let rejected = false
      try { narrationPCM(new Uint8Array(wavBytes).buffer) } catch { rejected = true }
      return { segments, draft, rejected }
    }, [...wav().buffer])
    assert.ok(result.segments.every(piece => piece.length <= 64))
    assert.ok(result.segments.every(piece => piece.isWellFormed()))
    assert.equal(result.segments.join('').replace(/\s/g, ''), result.draft.replace(/\s/g, ''))
    assert.equal(result.segments.at(-1), '最后是独立一段。')
    assert.ok(result.rejected)
  } finally { await page.close() }
})

async function voiceMicrophoneFixture(page) {
  await page.addInitScript(() => {
    Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {
      value: async () => ({ getTracks: () => [{ stop() {} }] }),
    })
    window.MediaRecorder = class {
      state = 'inactive'; mimeType = 'audio/webm'
      start() { this.state = 'recording' }
      stop() {
        this.state = 'inactive'
        this.ondataavailable?.({ data: new Blob(['command-fixture'], { type:'audio/webm' }) })
        this.onstop?.()
      }
    }
  })
}

async function heldVoiceCommand(page, duringHold = () => {}) {
  const control = page.getByRole('button', { name:'按住说指令' })
  await control.focus()
  await page.keyboard.down('Space')
  await expect(control).toHaveText('正在听，松开执行')
  duringHold()
  await page.keyboard.up('Space')
}

test('按住说指令只在松开时查询，未识别或取消不执行', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page)
    await voiceMicrophoneFixture(page)
    let audio = 0, reads = 0
    await page.route('**/api/voice-command/transcribe', route => {
      audio++
      assert.equal(route.request().headers()['content-type'], 'application/octet-stream')
      return route.fulfill({ json: audio === 1
        ? { transcript:'查询转录进度。', command:{action:'transcription_progress'} }
        : { transcript:'不要播放第二段。', command:null } })
    })
    await page.route('**/v1/audio/transcription-jobs', route => {
      reads++
      return route.fulfill({json:{jobs:[{name:'fixture.wav',status:'running',done:1,total:2}]}})
    })
    await open(page,'概览')
    await page.getByText('语音指令', {exact:true}).click()
    await heldVoiceCommand(page, () => assert.equal(audio,0))
    await expect(page.getByText('最近任务「fixture.wav」：转录中（1 / 2 段）。')).toBeVisible()
    assert.equal(reads,1)
    await heldVoiceCommand(page)
    await expect(page.getByText('未匹配到支持的指令，没有执行任何操作。')).toBeVisible()
    const control = page.getByRole('button',{name:'按住说指令'})
    await control.focus()
    await page.keyboard.down('Space')
    await expect(control).toHaveText('正在听，松开执行')
    await control.blur()
    await page.keyboard.up('Space')
    assert.equal(audio,2)
    assert.equal(reads,1)
  } finally { await page.close() }
})

test('本机时间查询自动播报，浏览器拦截时保留控件和结果', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page)
    await voiceMicrophoneFixture(page)
    await page.addInitScript(() => {
      window.speechAttempts = 0
      const play = HTMLMediaElement.prototype.play
      window.speechStarts = 0
      HTMLMediaElement.prototype.play = function() {
        window.speechAttempts++
        if (window.speechAttempts > 1) {
          this.addEventListener('playing', () => window.speechStarts++, {once:true})
          return play.call(this)
        }
        return Promise.reject(new DOMException('fixture block', 'NotAllowedError'))
      }
    })
    let requests = 0
    await page.route('**/api/voice-command/transcribe', route => route.fulfill({json: ++requests === 1 ? {
      transcript:'现在几点？', command:{action:'local_time'}, answer:'现在是21点05分。',
      announcement_wav:wav().buffer.toString('base64'),
    } : requests === 2 ? {
      transcript:'今天星期几？', command:{action:'local_weekday'}, answer:'今天是星期六。',
    } : {
      transcript:'今天几号？', command:{action:'local_date'}, answer:'今天是2026年12月13日。',
      announcement_wav:wav().buffer.toString('base64'),
    }}))
    await open(page,'概览')
    await page.getByText('语音指令',{exact:true}).click()
    await heldVoiceCommand(page, () => assert.equal(requests,0))
    await expect(page.getByText('现在是21点05分。',{exact:true})).toBeVisible()
    await expect(page.getByText('浏览器阻止了自动播报，请点下方播放。')).toBeVisible()
    const player = page.getByLabel('查询结果播报')
    await expect(player).toHaveAttribute('src', /^blob:/)
    assert.equal(await player.evaluate(node => node.controls), true)
    assert.equal(await page.evaluate(() => window.speechAttempts), 1)
    await heldVoiceCommand(page)
    await expect(page.getByText('今天是星期六。',{exact:true})).toBeVisible()
    await expect(page.getByText('暂时无法播报，查询结果已显示。')).toBeVisible()
    await expect(player).toHaveCount(0)
    assert.equal(await page.evaluate(() => window.speechAttempts), 1)
    await heldVoiceCommand(page)
    await expect(page.getByText('今天是2026年12月13日。',{exact:true})).toBeVisible()
    await expect.poll(() => page.evaluate(() => window.speechStarts)).toBe(1)
  } finally { await page.close() }
})

test('播放命令只定位当前打开的分角色结果', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page)
    await voiceMicrophoneFixture(page)
    await page.route('**/api/voice-command/transcribe', route => route.fulfill({json:{
      transcript:'播放第二段。', command:{action:'play_segment',index:2},
    }}))
    await open(page,'语音识别')
    const blank = wav('voice-command-wav.wav')
    const clip = Buffer.alloc(44 + 4 * 16000 * 2)
    blank.buffer.copy(clip,0,0,44)
    clip.writeUInt32LE(clip.length - 8,4)
    clip.writeUInt32LE(clip.length - 44,40)
    await page.getByLabel('音频文件').setInputFiles({...blank,buffer:clip})
    await page.getByRole('checkbox',{name:/区分不同说话人/}).check()
    await page.getByRole('button',{name:'分角色转录',exact:true}).click()
    await expect(page.getByText('另一句', {exact:true})).toBeVisible()
    await page.getByText('语音指令', {exact:true}).click()
    await heldVoiceCommand(page)
    if (await page.getByRole('button',{name:'手动播放该段'}).isVisible()) {
      await page.getByRole('button',{name:'手动播放该段'}).click()
    }
    await expect(page.getByText('正在播放第 2 段。')).toBeVisible()
    assert.ok(await page.locator('audio').first().evaluate(element => element.currentTime >= 1.2))
  } finally { await page.close() }
})

test('Chrome 真录音链路：鼠标按住可见音量，松开才提交，点按方式也可用', async () => {
  const folder = await mkdtemp(join(tmpdir(), 'studio-native-mic-'))
  const deviceFixture = join(folder, 'tone.wav')
  const file = Buffer.alloc(44 + 48000 * 2 * 3)
  wav().buffer.copy(file,0,0,44)
  file.writeUInt32LE(file.length - 8,4)
  file.writeUInt32LE(48000,24)
  file.writeUInt32LE(96000,28)
  file.writeUInt32LE(file.length - 44,40)
  for (let i=44; i<file.length; i+=2) file.writeInt16LE(Math.round(2500 * Math.sin((i-44)*Math.PI*220/48000)), i)
  await writeFile(deviceFixture, file)
  const native = await chromium.launch({args:['--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream',
    '--use-file-for-fake-audio-capture=' + deviceFixture]})
  const context = await native.newContext()
  try {
    await context.grantPermissions(['microphone'], {origin:base})
    const page = await context.newPage()
    await fixture(page)
    let calls = 0
    await page.route('**/api/voice-command/transcribe', route => {
      calls++
      assert.equal(route.request().headers()['content-type'], 'application/octet-stream')
      return route.fulfill({json:{transcript:'测试录音',command:null}})
    })
    await open(page,'概览')
    await page.getByText('语音指令',{exact:true}).click()
    const button = page.getByRole('button',{name:'按住说指令'})
    const rect = await button.boundingBox()
    assert.ok(rect)
    await page.mouse.move(rect.x + rect.width / 2, rect.y + rect.height / 2)
    await page.mouse.down()
    await expect(button).toHaveText('正在听，松开执行')
    const meter = page.getByLabel('输入音量')
    await expect(meter).toBeVisible()
    await expect.poll(() => meter.evaluate(el => el.value)).toBeGreaterThan(0)
    assert.equal(calls,0)
    await page.mouse.move(rect.x + rect.width + 30, rect.y + rect.height / 2)
    await page.mouse.up()
    await expect(page.getByText('识别到：测试录音')).toBeVisible()
    assert.equal(calls,1)
    await page.getByRole('button',{name:'点按开始录音'}).click()
    await expect(page.getByRole('button',{name:'结束录音并识别'})).toBeEnabled()
    await expect.poll(() => meter.evaluate(el => el.value)).toBeGreaterThan(0)
    await page.getByRole('button',{name:'结束录音并识别'}).click()
    await expect(page.getByText('识别到：测试录音')).toBeVisible()
    assert.equal(calls,2)
  } finally { await context.close(); await native.close(); await rm(folder,{recursive:true,force:true}) }
})


test('语音天气保留默认城市和试用授权，并只为成功的天气显示数据来源', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page)
    await voiceMicrophoneFixture(page)
    let reads = 0
    await page.route('**/api/voice-command/transcribe', route => {
      reads++
      const headers = route.request().headers()
      assert.equal(decodeURIComponent(headers['x-studio-weather-city']), '广州')
      assert.equal(headers['x-studio-weather-demo'], reads === 1 ? undefined : '1')
      return route.fulfill({json:{
        transcript:'今天天气怎么样？', command:{action:'weather'},
        ...(reads === 1 ? {answer:'天气数据源尚未启用。'} :
          {answer:'广州今天多云。', weather_source:'open_meteo', announcement_wav:wav().buffer.toString('base64')}),
      }})
    })
    await open(page,'概览')
    await page.getByText('语音指令',{exact:true}).click()
    await page.getByText('天气设置',{exact:true}).click()
    await page.getByLabel('默认天气城市').fill('广州')
    await heldVoiceCommand(page, () => assert.equal(reads,0))
    await expect(page.getByText('天气数据源尚未启用。',{exact:true})).toBeVisible()
    await expect(page.getByRole('link',{name:'Open-Meteo',exact:true})).toHaveCount(0)
    await page.getByRole('checkbox',{name:'启用个人非商用天气试用'}).check()
    await heldVoiceCommand(page)
    await expect(page.getByText('广州今天多云。',{exact:true})).toBeVisible()
    await expect(page.getByRole('link',{name:'Open-Meteo',exact:true})).toBeVisible()
    await expect(page.getByLabel('查询结果播报')).toHaveAttribute('src', /^blob:/)
    await page.reload()
    await page.getByText('语音指令',{exact:true}).click()
    await page.getByText('天气设置',{exact:true}).click()
    await expect(page.getByLabel('默认天气城市')).toHaveValue('广州')
    await expect(page.getByRole('checkbox',{name:'启用个人非商用天气试用'})).toBeChecked()
  } finally { await page.close() }
})

test('专注对话保持旧音频直到收到本人停播，显示按次验收数据', async () => {
  const page = await browser.newPage()
  try {
    await fixture(page, { available: true, enrolled: true })
    let wire
    await page.routeWebSocket('**/v1/realtime*', socket => {
      wire = socket
      socket.send(JSON.stringify({type:'ready', speaker_filter:true, speaker_focus:true,
        llm:true, playback_guard:true, button_interrupt:true}))
    })
    await open(page, '实时对话')
    await page.getByRole('checkbox',{name:'只响应已登记的声音'}).check()
    await page.getByRole('checkbox',{name:'专注对话'}).check()
    await page.getByLabel('使用音频文件调试').setInputFiles(wav())
    await expect(page.getByRole('button',{name:'断开',exact:true})).toBeEnabled()
    assert.equal(new URL(wire.url()).searchParams.get('speaker_focus'),'1')
    const send = data => wire.send(JSON.stringify(data))
    send({type:'speech.start',turn:1})
    send({type:'reply.delta',turn:1,text:'旧播报继续播放'})
    wire.send(Buffer.alloc(48000 * 6))
    await expect(page.getByText('旧播报继续播放',{exact:true})).toBeVisible()
    send({type:'focus.outcome',result:'no_match'})
    send({type:'focus.outcome',result:'acknowledgement'})
    await expect(page.getByTestId('focus-rejected')).toHaveText('1')
    await expect(page.getByTestId('focus-ack')).toHaveText('1')
    await expect(page.getByText('旧播报继续播放',{exact:true})).toBeVisible()
    await page.waitForTimeout(120)
    send({type:'speech.start',turn:2})
    send({type:'focus.outcome',result:'interrupted',early:true,decision_ms:1498.2})
    send({type:'focus.outcome',result:'stopped',input_ended:true})
    await expect(page.getByTestId('focus-interrupted')).toHaveText('1（提前 1）')
    await expect(page.getByTestId('focus-decision')).toHaveText('1498.2 ms')
    await expect(page.getByText('已停止播报。',{exact:true})).toBeVisible()
    await expect(page.getByTestId('playback-stop')).toBeVisible()
    await expect(page.getByText('旧播报继续播放',{exact:true})).toHaveCount(0)
  } finally { await page.close() }
})
