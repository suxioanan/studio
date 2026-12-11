// Run in web/: STUDIO_PLAYWRIGHT_MODULE=/path/to/@playwright/test/index.mjs node --test tests/diarization-editor.test.mjs
import assert from 'node:assert/strict'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { createServer as createHttpServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { before, after, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const { chromium, expect } = await import(process.env.STUDIO_PLAYWRIGHT_MODULE || '@playwright/test')
let server, http, browser, base, temp
before(async () => {
  temp = await mkdtemp(join(tmpdir(), 'studio-diarization-ui-'))
  server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)), cacheDir: join(temp, 'vite'),
    server: { middlewareMode: true, hmr: false },
  })
  http = createHttpServer(server.middlewares)
  await new Promise((resolve, reject) => { http.once('error', reject); http.listen(0, '127.0.0.1', resolve) })
  base = 'http://127.0.0.1:' + http.address().port
  browser = await chromium.launch()
})
after(async () => {
  await browser?.close()
  if (http) await new Promise(resolve => http.close(resolve))
  await server?.close()
  if (temp) await rm(temp, { recursive: true, force: true })
})

const segments = [
  { speaker: 'speaker_1', start: 0, end: 1.1, text: '原始欢迎词' },
  { speaker: 'speaker_2', start: 1.23456, end: 3.4, text: '第二人回答' },
  { speaker: 'unknown', start: 3.5, end: 3.5001, text: '短回应' },
]

function wav(name) {
  // 5 seconds of synthetic PCM for browser playback/seek, not human recording.
  const bytes = Buffer.alloc(44 + 5 * 32000)
  bytes.write('RIFF', 0); bytes.writeUInt32LE(bytes.length - 8, 4); bytes.write('WAVEfmt ', 8)
  bytes.writeUInt32LE(16, 16); bytes.writeUInt16LE(1, 20); bytes.writeUInt16LE(1, 22)
  bytes.writeUInt32LE(16000, 24); bytes.writeUInt32LE(32000, 28)
  bytes.writeUInt16LE(2, 32); bytes.writeUInt16LE(16, 34)
  bytes.write('data', 36); bytes.writeUInt32LE(bytes.length - 44, 40)
  return { name, mimeType: 'audio/wav', buffer: bytes }
}

async function checkout(page) {
  const mutations = []
  await page.route(/\/(api|v1)\//, async route => {
    const request = route.request(), path = new URL(request.url()).pathname
    if (request.method() !== 'GET') mutations.push(path)
    const json = {
      '/api/auth/status': { initialized: true },
      '/api/system/status': { ready: true },
      '/api/metrics': {},
      '/api/settings': {},
      '/v1/voices': { voices: [] },
      '/v1/audio/diarizations': { segments },
    }[path]
    await route.fulfill({ json: json ?? { error: { message: 'unexpected endpoint' } }, status: json ? 200 : 404 })
  })
  await page.goto(base)
  await page.getByRole('button', { name: '语音识别', exact: true }).click()
  await page.getByLabel('音频文件').setInputFiles(wav('private-audio.wav'))
  await page.getByRole('checkbox', { name: /区分不同说话人/ }).check()
  await page.getByRole('button', { name: '分角色转录' }).click()
  await expect(page.getByRole('region', { name: '分角色转录编辑器' })).toBeVisible()
  return mutations
}

async function download(page, type) {
  const pending = page.waitForEvent('download')
  await page.getByRole('button', { name: '导出 ' + type, exact: true }).click()
  const file = await pending
  assert.equal(file.suggestedFilename(), 'studio-voice.' + type.toLowerCase())
  return readFile(await file.path(), 'utf8')
}

test('clicking a timestamp seeks and plays the local file through the actual console', async () => {
  const page = await browser.newPage()
  try {
    await checkout(page)
    const audio = page.getByLabel('原始音频')
    await expect.poll(() => audio.evaluate(node => node.readyState)).toBeGreaterThanOrEqual(1)
    assert.match(await audio.getAttribute('src'), /^blob:/)
    assert.equal(await audio.evaluate(node => node.duration), 5)
    await page.getByRole('button', { name: '从时间戳播放第 2 段' }).click()
    await expect.poll(() => audio.evaluate(node => node.currentTime)).toBeGreaterThanOrEqual(1.23)
    assert.ok((await audio.evaluate(node => node.currentTime)) < 2.5)
    assert.equal(await audio.evaluate(node => node.paused), false)
  } finally { await page.close() }
})

test('edited text, reassignment and merged anonymous labels export to SRT, VTT, JSON and TXT', async () => {
  const page = await browser.newPage({ acceptDownloads: true })
  try {
    const mutations = await checkout(page)
    const first = page.getByRole('list', { name: '分角色转录结果' }).getByRole('listitem').first()
    await first.getByRole('button', { name: '编辑文字' }).click()
    const edited = '校订 <句子> & 标点\n\n第二行'
    await page.getByRole('textbox', { name: '第 1 段文字' }).fill(edited)
    await first.getByRole('button', { name: '完成' }).click()
    await expect(first).toContainText('校订 <句子> & 标点')
    await page.getByRole('combobox', { name: '第 3 段说话人' }).selectOption('speaker_2')
    await page.getByText('合并说话人标签', { exact: true }).click()
    await page.getByRole('combobox', { name: '被合并的说话人' }).selectOption('speaker_2')
    await page.getByRole('combobox', { name: '保留的说话人' }).selectOption('speaker_1')
    await page.getByRole('button', { name: '合并标签' }).click()
    await expect(page.getByText(/已将 说话人 2 的 2 段并入 说话人 1/)).toBeVisible()
    const json = await download(page, 'JSON')
    assert.deepEqual(JSON.parse(json), { segments: segments.map((row, index) => ({
      ...row, speaker: 'speaker_1', ...(index === 0 ? { text: edited } : {}),
    })) })
    assert.doesNotMatch(json, /private-audio|blob:|speaker_id/)
    const srt = await download(page, 'SRT')
    assert.match(srt, /^1\n00:00:00,000 --> 00:00:01,100\n说话人 1：校订 &lt;句子&gt; &amp; 标点\n第二行\n\n2\n00:00:01,235 --> 00:00:03,400/)
    assert.match(srt, /3\n00:00:03,500 --> 00:00:03,501\n说话人 1：短回应/)
    const vtt = await download(page, 'VTT')
    assert.match(vtt, /^WEBVTT\n\n00:00:00\.000 --> 00:00:01\.100\n说话人 1：/)
    assert.doesNotMatch(vtt, /说话人 2|<句子>/)
    assert.match(await download(page, 'TXT'), /说话人 1：校订 <句子> & 标点/)
    assert.deepEqual(mutations, ['/v1/audio/diarizations'])
    page.once('dialog', dialog => dialog.accept())
    await page.getByRole('button', { name: '恢复原始结果' }).click()
    await expect(first).toContainText('原始欢迎词')
    await expect(page.getByRole('combobox', { name: '第 3 段说话人' })).toHaveValue('unknown')
  } finally { await page.close() }
})

test('file replacement clears edited results and releases the old local audio link', async () => {
  const page = await browser.newPage()
  try {
    await page.addInitScript(() => {
      const revoke = URL.revokeObjectURL.bind(URL)
      window.revokedAudio = []
      URL.revokeObjectURL = url => { window.revokedAudio.push(url); revoke(url) }
    })
    await checkout(page)
    const audio = page.getByLabel('原始音频')
    const origUrl = await audio.getAttribute('src')
    await page.getByRole('button', { name: '编辑文字' }).first().click()
    await page.getByRole('textbox', { name: '第 1 段文字' }).fill('不会自动保存的编辑')
    await page.getByLabel('音频文件').setInputFiles(wav('new.wav'))
    await expect(page.getByRole('region', { name: '分角色转录编辑器' })).toHaveCount(0)
    assert.ok(await page.evaluate(url => window.revokedAudio.includes(url), origUrl))
    await page.getByRole('button', { name: '分角色转录' }).click()
    await expect(page.getByText('原始欢迎词')).toBeVisible()
    await expect(page.getByText('不会自动保存的编辑')).toHaveCount(0)
  } finally { await page.close() }
})
