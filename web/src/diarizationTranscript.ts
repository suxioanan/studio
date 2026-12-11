import type { SpeakerSegment } from './speakerApi'

export type TranscriptFormat = 'txt' | 'srt' | 'vtt' | 'json'
export const UNKNOWN_SPEAKER = 'unknown'

export function anonymousSpeaker(value: string) {
  return /^speaker_[1-9][0-9]{0,2}$/.test(value) ? value : UNKNOWN_SPEAKER
}

export function speakerLabel(value: string) {
  const number = /^speaker_([1-9][0-9]{0,2})$/.exec(value)?.[1]
  return number ? '说话人 ' + number : '未确定说话人'
}

export function timelineTime(value: number) {
  const tenths = Math.round(value * 10)
  const hours = Math.floor(tenths / 36_000)
  const minutes = Math.floor(tenths / 600)
  const remaining = ((tenths % 600) / 10).toFixed(1).padStart(4, '0')
  return hours ? hours + ':' + String(minutes % 60).padStart(2, '0') + ':' + remaining : minutes + ':' + remaining
}

export function subtitleTime(milliseconds: number, separator: string) {
  const format = (value: number, digits = 2) => String(value).padStart(digits, '0')
  return [format(Math.floor(milliseconds / 3_600_000)), format(Math.floor(milliseconds / 60_000) % 60),
    format(Math.floor(milliseconds / 1_000) % 60)].join(':') + separator + format(milliseconds % 1_000, 3)
}

export function subtitleLines(value: string) {
  // Blank lines end a cue; escape text that browsers/players treat as markup.
  return value.replace(/\r\n?/g, '\n').split('\n').map(line => line.trimEnd())
    .filter(line => line.trim().length).join('\n').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

export function transcriptFile(segments: readonly SpeakerSegment[], format: TranscriptFormat) {
  const rows = segments.map(({ speaker, start, end, text }) => ({
    speaker: anonymousSpeaker(speaker), start, end, text,
  })).sort((a, b) => a.start - b.start || a.end - b.end)
  if (format === 'json') {
    return { content: JSON.stringify({ segments: rows }, null, 2) + '\n', mime: 'application/json;charset=utf-8' }
  }
  if (format === 'txt') {
    return {
      content: rows.map(row => timelineTime(row.start) + '–' + timelineTime(row.end) + ' · ' + speakerLabel(row.speaker) + '：' + row.text).join('\n'),
      mime: 'text/plain;charset=utf-8',
    }
  }
  const vtt = format === 'vtt'
  const separator = vtt ? '.' : ','
  const cues = rows.filter(row => row.text.trim()).map((row, index) => {
    const start = Math.round(row.start * 1_000)
    const end = Math.max(start + 1, Math.round(row.end * 1_000))
    const timing = subtitleTime(start, separator) + ' --> ' + subtitleTime(end, separator)
    return (vtt ? '' : (index + 1) + '\n') + timing + '\n' + speakerLabel(row.speaker) + '：' + subtitleLines(row.text)
  })
  return { content: (vtt ? 'WEBVTT\n\n' : '') + cues.join('\n\n') + (cues.length ? '\n' : ''),
    mime: vtt ? 'text/vtt;charset=utf-8' : 'application/x-subrip;charset=utf-8' }
}
