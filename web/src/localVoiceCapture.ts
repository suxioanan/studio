import { onBeforeUnmount, shallowRef } from 'vue'

export const AUDIO_TYPES = 'audio/*,.m4a,.flac,.webm'
const SAMPLE_MILLIS = 8000

/** Eight-second local capture. Audio never leaves this helper until explicitly submitted. */
export function useLocalVoiceCapture<T extends string>(accept: (target: T, file: File) => void,
  fail: (message: string) => void, options?: { maxMillis?: number, discardOnLimit?: boolean, echoCancellation?: boolean,
    audioConstraints?: () => MediaTrackConstraints, onStream?: (stream?: MediaStream) => void,
    describeError?: (failure: unknown) => string }) {
  const recording = shallowRef<T>()
  const activeRecording = shallowRef(false)
  const microphone = typeof navigator.mediaDevices?.getUserMedia === 'function' && typeof MediaRecorder !== 'undefined'
  let version = 0
  let index = 0
  let active: MediaRecorder | undefined
  let stream: MediaStream | undefined
  let timer: ReturnType<typeof setTimeout> | undefined

  function discard() {
    version++
    clearTimeout(timer)
    if (active) {
      active.ondataavailable = active.onerror = active.onstop = null
      if (active.state !== 'inactive') active.stop()
      active = undefined
    }
    stream?.getTracks().forEach(track => track.stop())
    stream = undefined
    options?.onStream?.()
    recording.value = undefined
    activeRecording.value = false
  }

  async function capture(target: T) {
    if (recording.value === target) {
      if (active && active.state !== 'inactive') active.stop()
      else discard()
      return
    }
    if (recording.value || !microphone) return
    const ticket = ++version
    recording.value = target
    try {
      const media = await navigator.mediaDevices.getUserMedia({ audio: options?.audioConstraints?.() ??
        (options?.echoCancellation ? { echoCancellation: true } : true) })
      if (ticket !== version) { media.getTracks().forEach(track => track.stop()); return }
      stream = media
      const recorder = new MediaRecorder(media)
      active = recorder
      const audio: Blob[] = []
      recorder.ondataavailable = event => { if (event.data.size) audio.push(event.data) }
      recorder.onerror = () => {
        if (ticket !== version) return
        discard()
        fail('录音失败，请重试或选择音频文件。')
      }
      recorder.onstop = () => {
        if (ticket !== version) return
        discard()
        const ext = recorder.mimeType.includes('mp4') ? 'm4a' : recorder.mimeType.includes('ogg') ? 'ogg' : 'webm'
        accept(target, new File(audio, 'voice-' + ++index + '.' + ext, { type: recorder.mimeType }))
      }
      recorder.start()
      activeRecording.value = true
      options?.onStream?.(media)
      timer = setTimeout(() => {
        if (options?.discardOnLimit) {
          discard()
          fail('指令录音太长，没有执行。请松开后重试一句短指令。')
        } else if (recorder.state !== 'inactive') recorder.stop()
      }, options?.maxMillis ?? SAMPLE_MILLIS)
    } catch (failure) {
      if (ticket !== version) return
      discard()
      fail(options?.describeError?.(failure) ?? '无法启动麦克风，请检查权限，或选择音频文件。')
    }
  }

  onBeforeUnmount(discard)
  return { recording, activeRecording, microphone, discard, capture }
}
