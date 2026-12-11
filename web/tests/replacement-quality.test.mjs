// Run from web/: STUDIO_PLAYWRIGHT_MODULE=/path/to/@playwright/test/index.mjs node --test tests/replacement-quality.test.mjs
import assert from 'node:assert/strict'
import { before, after, test } from 'node:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { createServer as reserveServer } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const { chromium, expect } = await import(process.env.STUDIO_PLAYWRIGHT_MODULE || '@playwright/test')
let server, browser, address, cache
before(async () => {
  // Vite can interpret port 0 as its default; use an isolated ephemeral port explicitly.
  const reserved = reserveServer()
  await new Promise((resolve, reject) => reserved.once('error', reject).listen(0, '127.0.0.1', resolve))
  const { port } = reserved.address()
  await new Promise((resolve, reject) => reserved.close(error => error ? reject(error) : resolve()))
  cache = mkdtempSync(join(tmpdir(), 'studio-quality-vite-'))
  server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)),
    cacheDir: cache,
    server: { host: '127.0.0.1', port, strictPort: true },
  })
  await server.listen()
  address = 'http://127.0.0.1:' + server.httpServer.address().port
  browser = await chromium.launch()
})
after(async () => {
  await browser?.close()
  await server?.close()
  if (cache) rmSync(cache, { recursive: true, force: true })
})

const wav = name => ({ name, mimeType: 'audio/wav', buffer: Buffer.from('synthetic browser fixture') })
const profile = { id: 'existing-profile', username: '现有说话人', created_at: 1711220000, manageable: true, key_ids: [] }

async function setup(page, overrides) {
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname
    const method = route.request().method()
    const handler = overrides[path + ' ' + method]
    if (handler) return handler(route)
    if (path === '/api/auth/status') return route.fulfill({ json: { initialized: true } })
    if (path === '/api/system/status') return route.fulfill({ json: { ready: true } })
    if (path === '/v1/audio/speaker-profiles') return route.fulfill({ json: { available: true, profiles: [profile] } })
    if (path === '/v1/voices') return route.fulfill({ json: { voices: [] } })
    if (path.startsWith('/api/') || path.startsWith('/v1/')) return route.fulfill({ json: {} })
    return route.continue()
  })
  await page.goto(address)
  await page.getByRole('button', { name: '多人声纹库', exact: true }).click()
}

async function fillSamples(page) {
  await page.getByRole('checkbox', { name: /本人录音，并明确同意/ }).check()
  const input = page.getByLabel(/添加声纹样本/)
  for (const name of ['one.wav', 'two.wav', 'three.wav']) await input.setInputFiles(wav(name))
}

test('质量反馈保留原三段并标出问题，只替换被标记的录音', { timeout: 18000 }, async () => {
  const page = await browser.newPage()
  let submissions = 0
  try {
    await setup(page, {
      '/v1/audio/speaker-profiles POST': route => {
        submissions++
        if (submissions === 1) return route.fulfill({ status: 400, json: { error: {
          message: 'too_short', code: 400, sample_index: 2,
          sample_issues: [{ sample_index: 2, reason: 'too_short', voiced_seconds: .55, minimum_seconds: 2 }],
        } } })
        return route.fulfill({ status: 201, json: { ...profile, id: 'new-profile', username: '质量测试' } })
      },
    })
    await page.getByLabel('用户名').fill('质量测试')
    await fillSamples(page)
    const button = page.getByRole('button', { name: '录入声纹档案' })
    await button.click()
    await expect(page.getByRole('alert')).toContainText('第 2 段')
    await expect(page.getByText(/0.55 秒有效人声/)).toBeVisible()
    const recordings = page.getByRole('list', { name: '录入样本' })
    await expect(recordings.getByRole('listitem')).toHaveCount(3)
    await expect(button).toBeDisabled()
    await page.getByLabel('替换第 2 段样本').setInputFiles(wav('improved-two.wav'))
    await expect(recordings.getByRole('listitem').nth(1)).toContainText('improved-two.wav')
    await expect(recordings.getByRole('listitem').nth(0)).toContainText('one.wav')
    await expect(recordings.getByRole('listitem').nth(2)).toContainText('three.wav')
    await button.click()
    await expect(page.getByText('已录入声纹档案，尚未授权给第三方。')).toBeVisible()
    assert.equal(submissions, 2)
  } finally { await page.close() }
})

test('管理员看到同一第 4 段的失败和无改善报告，不误称已替换', { timeout: 18000 }, async () => {
  const page = await browser.newPage()
  let requests = 0
  try {
    await setup(page, {
      '/api/speaker-profiles/existing-profile/template PUT': route => {
        requests++
        assert.match(route.request().postData(), /name="diagnostics"\r\n\r\ntrue/)
        if (requests === 1) return route.fulfill({
          status: 422, json: { error: {
            message: 'replacement_probe_no_match', code: 422, sample_index: 4,
            replacement: { outcome: 'candidate_rejected', old_score: .88, candidate_score: .60, threshold: .75 },
          } },
        })
        return route.fulfill({ json: {
          replacement: { outcome: 'kept_old', old_score: .88, candidate_score: .89, threshold: .75 },
        } })
      },
    })
    await page.getByRole('button', { name: '重新录入声纹' }).click()
    await fillSamples(page)
    const input = page.getByLabel('添加第 4 段独立验证录音')
    await input.setInputFiles(wav('weak-held-out.wav'))
    const submit = page.getByRole('button', { name: '验证并替换声纹' })
    await submit.click()
    const report = page.getByRole('region', { name: '新旧声纹对比' })
    await expect(report).toContainText('新声纹未通过')
    await expect(report).toContainText('0.8800')
    await expect(report).toContainText('0.6000')
    await expect(page.getByText('验证样本：weak-held-out.wav')).toBeVisible()
    await expect(submit).toBeDisabled()
    await input.setInputFiles(wav('fresh-held-out.wav'))
    await submit.click()
    await expect(report).toContainText('已保留原声纹')
    await expect(report).toContainText('0.8900')
    await expect(report).toContainText('不是准确率')
    await expect(page.getByText(/声纹已替换/)).toHaveCount(0)
    assert.equal(requests, 2)
  } finally { await page.close() }
})
