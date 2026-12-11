// STUDIO_PLAYWRIGHT_MODULE=/path/to/@playwright/test/index.mjs node --test tests/speaker-integration-browser.test.mjs
// Uses an ephemeral real Studio HTTP server with synthetic speaker embeddings.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer as createHttpServer } from 'node:http'
import { after, before, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const { chromium, expect } = await import(process.env.STUDIO_PLAYWRIGHT_MODULE || '@playwright/test')
const root = fileURLToPath(new URL('../..', import.meta.url))
const web = fileURLToPath(new URL('..', import.meta.url))
const api = '/v1/audio/speaker-profiles/identify'
const caller = 'browser-test-identify-key'
let base, server, listener, browser, fixture

before(async () => {
  listener = createHttpServer((req, res) => server.middlewares(req, res))
  listener.listen(0, '127.0.0.1')
  await once(listener, 'listening')
  base = 'http://127.0.0.1:' + listener.address().port
  fixture = spawn(process.env.STUDIO_TEST_PYTHON || root + '/.venv/bin/python',
    ['-u', root + '/tests/serve_speaker_api_browser_fixture.py'], {
      cwd: root, env: { ...process.env, PYTHONPATH: root + '/src', PYTHONDONTWRITEBYTECODE: '1', STUDIO_ORIGIN: base },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
  const address = await Promise.race([
    once(fixture.stdout, 'data').then(([data]) => {
      assert.match(data.toString(), /^\d+\s*$/)
      return 'http://127.0.0.1:' + data.toString().trim()
    }),
    once(fixture, 'exit').then(() => { throw new Error('Studio HTTP fixture exited during startup.') }),
  ])
  server = await createServer({ root: web, server: { middlewareMode: true, hmr: false,
    proxy: { '/api/': address, '/v1/': address },
  } })
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
  if (listener) await new Promise(resolve => listener.close(resolve))
  await server?.close()
  if (fixture && fixture.exitCode === null && fixture.signalCode === null) {
    const stopped = once(fixture, 'exit')
    fixture.kill()
    await stopped
  }
})

function samples(value, seconds = 2.5) {
  const audio = Buffer.alloc(Math.round(seconds * 16000) * 4)
  for (let i = 0; i < audio.length; i += 4) audio.writeFloatLE(value, i)
  return { name: 'do-not-send-filename.wav', mimeType: 'audio/wav', buffer: audio }
}

async function setup(page) {
  await page.context().addCookies([{ name: 'studio_session', value: 'browser-fixture-admin-session', url: base }])
  await page.goto(base)
  await page.getByRole('button', { name: '第三方接入测试', exact: true }).click()
}

async function trial(page, key, user, audio) {
  await page.getByLabel('API Key', { exact: true }).fill(key)
  await page.getByLabel('业务用户名').fill(user)
  await page.getByRole('checkbox', { name: /已获得说话人同意/ }).check()
  await page.getByLabel('测试录音').setInputFiles(audio)
  await page.getByRole('button', { name: '测试声纹识别' }).click()
}

test('浏览器用真实同源 Bearer 权限和 SQLite 档案，区分状态并聚合失败率', async () => {
  const page = await browser.newPage()
  try {
    const attempts = []
    page.on('request', request => {
      if (request.url() === base + api) attempts.push(request)
    })
    await setup(page)
    const sample = samples(.1)
    const limit = page.getByText(/实际限流/)
    await expect(limit).toContainText('滚动 60 秒内最多 60 次')
    await expect(page.getByLabel('测试录音')).toBeDisabled()
    for (const [key, name, file, heading] of [
      ['wrong-secret-fixture', 'demo.user', sample, 'API Key 无效'],
      ['browser-test-ordinary-key', 'demo.user', sample, 'API Key 权限不足'],
      [caller, 'unknown.profile', sample, '未找到可访问的声纹档案'],
      [caller, 'demo.user', samples(-.1), '声纹不匹配'],
      [caller, 'demo.user', samples(.1, .4), '有效人声不足'],
      [caller, 'demo.user', sample, '声纹匹配'],
    ]) {
      await trial(page, key, name, file)
      await expect(page.getByRole('region', { name: '测试结果' }).getByRole('heading')).toHaveText(heading)
    }
    await expect(page.getByLabel('返回结果')).toContainText('"username": "demo.user"')
    const aggregate = page.getByRole('region', { name: '第三方调用统计' })
    await expect(aggregate).toContainText('3 次 · 50.0%')
    await expect(aggregate).toContainText('401：1，403：1，404：1')
    await expect(aggregate).not.toContainText('demo.user')
    assert.equal(attempts.length, 6)
    for (const attempt of attempts) {
      const headers = await attempt.allHeaders()
      assert.match(headers.authorization, /^Bearer /)
      assert.ok(!headers.cookie)
      assert.ok(!headers.referer)
      assert.match(headers['content-type'], /^multipart\/form-data; boundary=/)
      // Chromium can omit file-backed multipart payloads from DevTools. Real server
      // verdicts above already prove the endpoint received the username and file.
      const availableBody = attempt.postDataBuffer()
      if (availableBody) {
        assert.match(availableBody.toString(), /name="username"/)
        assert.doesNotMatch(availableBody.toString(), /name="diagnostics"|do-not-send-filename/)
      }
    }
    const example = page.getByRole('region', { name: '请求示例' })
    await expect(example).toContainText('$STUDIO_API_KEY')
    await expect(example).not.toContainText(caller)
    await expect(example).not.toContainText('do-not-send-filename')
    const storedSecrets = await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))
    assert.ok(!storedSecrets.includes(caller))
    await page.getByRole('button', { name: '概览', exact: true }).click()
    await page.getByRole('button', { name: '第三方接入测试', exact: true }).click()
    await expect(page.getByLabel('API Key', { exact: true })).toHaveValue('')
  } finally { await page.close() }
})

test('拒绝跟随重定向，明确的多人音频结果不与候选不确定混淆', async () => {
  const page = await browser.newPage()
  try {
    let bounced = 0
    let verdict = 'redirect'
    await page.route(base + '/unexpected-target', route => {
      bounced++
      return route.fulfill({ status: 200, body: 'must not follow' })
    })
    await page.route(base + api, route => verdict === 'redirect'
      ? route.fulfill({ status: 307, headers: { location: base + '/unexpected-target' } })
      : route.fulfill({ json: { status: verdict, echoed_secret: caller } }))
    await setup(page)
    await trial(page, caller, 'demo.user', samples(.1))
    await expect(page.getByRole('alert')).toContainText('测试未取得响应')
    assert.equal(bounced, 0)
    verdict = 'uncertain'
    await trial(page, caller, 'demo.user', samples(.1))
    await expect(page.getByRole('heading', { name: '结果不确定' })).toBeVisible()
    verdict = 'mixed_speakers'
    await trial(page, caller, 'demo.user', samples(.1))
    await expect(page.getByRole('heading', { name: '检测到多人声音' })).toBeVisible()
    await expect(page.getByLabel('返回结果')).not.toContainText(caller)
  } finally { await page.close() }
})

test('第三方应用：真实创建、授权、共享额度配置、并行轮换和定向撤销', async () => {
  const page = await browser.newPage()
  const appName = '浏览器轮换测试应用'
  const fixture = samples(.1)
  try {
    await setup(page)
    await page.getByRole('button', { name: '第三方应用', exact: true }).click()
    await page.getByLabel('应用名称').fill(appName)
    await page.getByLabel('调用额度（次/分钟）').fill('0')
    await expect(page.getByRole('button', { name: '创建应用并签发密钥' })).toBeDisabled()
    await page.getByLabel('调用额度（次/分钟）').fill('-1')
    await page.getByLabel('首把密钥有效期（天）').fill('-1')
    await page.getByRole('button', { name: '创建应用并签发密钥' }).click()
    const issued = page.getByRole('region', { name: '仅显示一次的应用密钥' })
    await expect(issued.locator('code')).toHaveText('••••••••••••••••')
    await issued.getByRole('button', { name: '显示新密钥' }).click()
    const oldKey = (await issued.locator('code').textContent()).trim()

    await page.getByRole('button', { name: '多人声纹库', exact: true }).click()
    await page.getByRole('button', { name: '管理第三方授权' }).click()
    const grant = page.getByRole('checkbox', { name: '应用：' + appName + '（声纹识别（只读））' })
    await grant.check()
    await page.getByRole('checkbox', { name: /本人同意将其档案用于这些新增/ }).check()
    await page.getByRole('button', { name: '保存第三方授权' }).click()
    await expect(page.getByText('第三方授权已更新。')).toBeVisible()

    await page.getByRole('button', { name: '第三方应用', exact: true }).click()
    await expect(issued).toHaveCount(0)
    const app = page.getByRole('article', { name: '应用：' + appName })
    await expect(app).toContainText('不限速')
    await expect(app).toContainText('永久有效')
    await app.getByLabel('应用调用额度').fill('40')
    await app.getByRole('button', { name: '保存额度' }).click()
    await expect(page.getByText('已更新此应用的调用额度。')).toBeVisible()
    await app.getByRole('button', { name: '轮换密钥' }).click()
    await app.getByLabel('新密钥有效期（天）').fill('-1')
    await app.getByLabel('旧密钥并行时间').selectOption('15')
    await app.getByRole('button', { name: '确认轮换' }).click()
    await expect(page.getByText(/新密钥已生效。旧密钥到期时间/)).toBeVisible()
    await issued.getByRole('button', { name: '显示新密钥' }).click()
    const newKey = (await issued.locator('code').textContent()).trim()
    assert.notEqual(newKey, oldKey)
    const identifyWith = async key => {
      const data = new FormData()
      data.append('username', 'demo.user')
      data.append('file', new Blob([fixture.buffer], { type: fixture.mimeType }), 'test.wav')
      return fetch(base + api, { method: 'POST', body: data, headers: { Authorization: 'Bearer ' + key } })
    }
    assert.equal((await (await identifyWith(oldKey)).json()).status, 'match')
    assert.equal((await (await identifyWith(newKey)).json()).status, 'match')
    page.once('dialog', dialog => dialog.accept())
    await app.getByRole('button', { name: '撤销此密钥' }).last().click()
    await expect(page.getByText(/已撤销该密钥/)).toBeVisible()
    assert.equal((await identifyWith(oldKey)).status, 401)
    assert.equal((await (await identifyWith(newKey)).json()).status, 'match')
  } finally { await page.close() }
})

test('字幕保存后跨页面恢复，旧版可恢复，第三方只读取显式发布版', async () => {
  const page = await browser.newPage()
  try {
    await setup(page)
    const applicationResponse = await page.request.post(base + '/api/integrations', {
      headers: {Origin: base}, data: {name:'字幕验收应用', speaker_access:'none', requests_per_minute:60, expires_in_days:1},
    })
    assert.equal(applicationResponse.status(), 201)
    const application = await applicationResponse.json()
    const id = 'e'.repeat(32)
    const release = base + '/v1/audio/transcription-jobs/' + id + '/published-subtitle'
    const readPublished = async () => fetch(release, {headers:{Authorization:'Bearer ' + application.key}})
    const jobs = page.getByRole('button', { name:'转录任务', exact:true })
    await jobs.click()
    const review = page.getByRole('article', { name:'任务：subtitle-fixture.wav' })
    await review.getByRole('button', { name:'查看结果' }).click()
    const panel = page.getByRole('region', { name:'字幕草稿和发布' })
    await page.getByLabel('第 1 段字幕').fill('第一次校对')
    await panel.getByRole('button', { name:'保存字幕草稿' }).click()
    await expect(panel.getByText('已保存版本 1。')).toBeVisible()
    assert.equal((await readPublished()).status, 404)
    await page.getByRole('button', { name:'概览', exact:true }).click()
    await jobs.click()
    await review.getByRole('button', { name:'查看结果' }).click()
    await expect(page.getByLabel('第 1 段字幕')).toHaveValue('第一次校对')
    await panel.getByLabel('接收字幕的应用').selectOption(application.application_id)
    page.once('dialog', dialog => dialog.accept())
    await panel.getByRole('button', { name:'发布已保存版本' }).click()
    await expect(panel.getByText(/已发布给/)).toBeVisible()
    assert.equal((await (await readPublished()).json()).text, '第一次校对')
    await page.getByLabel('第 1 段字幕').fill('未发布的第二稿')
    await expect(panel.getByRole('button', { name:'发布已保存版本' })).toBeDisabled()
    await panel.getByRole('button', { name:'保存字幕草稿' }).click()
    await expect(panel.getByText('已保存版本 2。')).toBeVisible()
    assert.equal((await (await readPublished()).json()).text, '第一次校对')
    await panel.getByLabel('要恢复的版本').selectOption({index:1})
    page.once('dialog', dialog => dialog.accept())
    await panel.getByRole('button', { name:'恢复为新版本' }).click()
    await expect(panel.getByText(/已恢复为新版本 3/)).toBeVisible()
    await expect(page.getByLabel('第 1 段字幕')).toHaveValue('第一次校对')
    page.once('dialog', dialog => dialog.accept())
    await panel.getByRole('button', { name:'撤回发布' }).click()
    await expect(panel.getByText('已撤回该应用的发布。')).toBeVisible()
    assert.equal((await readPublished()).status, 404)
  } finally { await page.close() }
})
