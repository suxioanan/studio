type ToolReply = { message: string, retry?: () => Promise<string> }
type Player = (index: number) => Promise<ToolReply>
type Pauser = () => string

let play: Player | undefined
let pause: Pauser | undefined
let held = false

export function registerVoicePlayer(callback: Player) {
  play = callback
  return () => { if (play === callback) play = undefined }
}

export function registerNarrationPause(callback: Pauser) {
  pause = callback
  return () => { if (pause === callback) pause = undefined }
}

export function voiceCommandContext() { return { play, pause } }
export function markVoiceCommandPending(value: boolean) { held = value }
export function voiceCommandPending() { return held }
