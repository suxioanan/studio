export const NARRATION_TEXT_LIMIT = 1600
export const NARRATION_SEGMENT_LIMIT = 32
export const NARRATION_SEGMENT_TEXT_LIMIT = 120
const SPLIT_TARGET = 64
const SAMPLE_RATE = 24000

export function splitNarration(text: string) {
  const clean = text.replace(/\r\n?/g, '\n').trim()
  if (!clean.length || clean.length > NARRATION_TEXT_LIMIT) throw new Error('请粘贴 1–1600 字的稿件。')
  const segments: string[] = []
  for (const paragraph of clean.split(/\n+/)) {
    let remaining = paragraph.trim()
    while (remaining.length > SPLIT_TARGET) {
      let offset = 0
      let sentence = 0
      let clause = 0
      let space = 0
      for (const char of remaining) {
        if (offset + char.length > SPLIT_TARGET) break
        offset += char.length
        if (offset < SPLIT_TARGET * .35) continue
        const next = remaining[offset] ?? ''
        if (/[。！？!?]/u.test(char) || (char === '.' && /\s/.test(next))) sentence = offset
        else if (/[，、；：,;:]/u.test(char)) clause = offset
        else if (/\s/u.test(char)) space = offset
      }
      const end = sentence || clause || space || offset
      segments.push(remaining.slice(0, end).trim())
      remaining = remaining.slice(end).trimStart()
    }
    if (remaining) segments.push(remaining)
  }
  if (segments.length > NARRATION_SEGMENT_LIMIT) throw new Error('稿件拆分超过 32 段，请把稿件分成两批。')
  return segments
}

function tag(view: DataView, offset: number) {
  return String.fromCharCode(...new Uint8Array(view.buffer, view.byteOffset + offset, 4))
}

function putTag(view: DataView, offset: number, text: string) {
  for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i))
}

export function narrationPCM(buffer: ArrayBuffer) {
  const view = new DataView(buffer)
  const invalid = () => new Error('音频格式不一致或已损坏，请重新生成该段。')
  if (view.byteLength < 44 || tag(view, 0) !== 'RIFF' || tag(view, 8) !== 'WAVE'
      || view.getUint32(4, true) !== view.byteLength - 8) throw invalid()
  let format = false
  let data: ArrayBuffer | undefined
  for (let at = 12; at + 8 <= view.byteLength;) {
    const kind = tag(view, at)
    const size = view.getUint32(at + 4, true)
    const start = at + 8
    if (start + size > view.byteLength) throw invalid()
    if (kind === 'fmt ') {
      if (format || size < 16 || view.getUint16(start,true) !== 1 || view.getUint16(start+2,true) !== 1
          || view.getUint32(start+4,true) !== SAMPLE_RATE || view.getUint32(start+8,true) !== SAMPLE_RATE * 2
          || view.getUint16(start+12,true) !== 2 || view.getUint16(start+14,true) !== 16) throw invalid()
      format = true
    } else if (kind === 'data') {
      if (data || size < 2 || size % 2 || size > SAMPLE_RATE * 2 * 35) throw invalid()
      data = buffer.slice(start, start + size)
    }
    at = start + size + (size % 2)
  }
  if (!format || !data) throw invalid()
  return data
}

export function joinNarration(parts: ArrayBuffer[], gapMs: number) {
  if (!parts.length || parts.length > NARRATION_SEGMENT_LIMIT || ![0, 200, 450].includes(gapMs)) {
    throw new Error('缺少待合并的音频，或停顿设置无效。')
  }
  if (parts.some(part => part.byteLength < 2 || part.byteLength % 2 || part.byteLength > SAMPLE_RATE * 2 * 35)) {
    throw new Error('存在无效的配音片段。')
  }
  const silence = new ArrayBuffer(SAMPLE_RATE * 2 * gapMs / 1000)
  const audioSize = parts.reduce((sum, part) => sum + part.byteLength, 0) + silence.byteLength * (parts.length - 1)
  const comment = new TextEncoder().encode('Studio Voice: synthetic replica narration; not an original recording.\0')
  const metaSize = 12 + comment.length + (comment.length % 2)
  const meta = new DataView(new ArrayBuffer(8 + metaSize))
  putTag(meta,0,'LIST'); meta.setUint32(4,metaSize,true); putTag(meta,8,'INFOICMT')
  meta.setUint32(16,comment.length,true); new Uint8Array(meta.buffer,20).set(comment)
  const header = new DataView(new ArrayBuffer(44))
  putTag(header,0,'RIFF'); header.setUint32(4,36 + audioSize + meta.byteLength,true)
  putTag(header,8,'WAVEfmt '); header.setUint32(16,16,true); header.setUint16(20,1,true)
  header.setUint16(22,1,true); header.setUint32(24,SAMPLE_RATE,true)
  header.setUint32(28,SAMPLE_RATE*2,true); header.setUint16(32,2,true); header.setUint16(34,16,true)
  putTag(header,36,'data'); header.setUint32(40,audioSize,true)
  const blocks: ArrayBuffer[] = [header.buffer]
  for (const [index, part] of parts.entries()) {
    if (index && silence.byteLength) blocks.push(silence)
    blocks.push(part)
  }
  blocks.push(meta.buffer)
  return new Blob(blocks, { type: 'audio/wav' })
}
