import io
import re
import subprocess
import wave

import numpy as np
import onnxruntime as ort
from .backends import (
    ASR,
    OUTPUT_RATE,
    TTS,
    LinuxCPUBackend,
    LinuxCUDABackend,
    MetalBackend,
    SpeechBackend,
    installed_voices,
)
from .runtime import Runtime


WEEKDAY_QUESTION = re.compile(r"(今天|明天|昨天|后天|前天)(是)?(星期|礼拜|禮拜)节[。！？!?]?")
WEEKDAY_QUESTION_TRADITIONAL = re.compile(r"(今天|明天|昨天|後天|前天)(是)?(星期|禮拜)節[。！？!?]?")


def correct_transcription(text, language):
    if language != "zh":
        return text
    match = WEEKDAY_QUESTION.fullmatch(text.strip())
    if match:
        return "".join(part or "" for part in match.groups()) + "几？"
    match = WEEKDAY_QUESTION_TRADITIONAL.fullmatch(text.strip())
    if match:
        return "".join(part or "" for part in match.groups()) + "幾？"
    return text


class AudioDurationError(ValueError):
    pass


class Engines:
    def __init__(self, root):
        runtime = Runtime.detect()
        runtime.check_cuda()
        self.device = runtime.device
        self.voices = installed_voices(root, runtime)
        backends = {("mac", True): MetalBackend, ("linux", False): LinuxCPUBackend,
                    ("linux", True): LinuxCUDABackend}
        self.backend: SpeechBackend = backends[runtime.platform, runtime.gpu_enabled](root)
        self.vad = ort.InferenceSession(str(root / "vad/silero-vad.onnx"), providers=["CPUExecutionProvider"])

    @staticmethod
    def decode(raw, *, max_seconds=120):
        process = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-i", "pipe:0", "-vn",
             "-t", str(max_seconds + 1), "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
            input=raw, capture_output=True, timeout=20,
        )
        samples = np.frombuffer(process.stdout, dtype="<f4")
        if process.returncode or not samples.size:
            raise ValueError("需要可解码的音频")
        if samples.size > max_seconds * 16000:
            raise AudioDurationError(f"音频不能超过 {max_seconds} 秒")
        return samples

    def transcribe(self, raw, language, temperature):
        return self.transcribe_samples(self.decode(raw), language, temperature)

    def transcribe_samples(self, samples, language, temperature):
        text = self.backend.transcribe(samples, language, temperature)
        return correct_transcription(text, language)

    def transcribe_timed(self, samples, language, temperature=0):
        text, cues = self.backend.transcribe_timed(samples, language, temperature)
        return correct_transcription(text, language), cues

    def speech_frames(self, text, voice, language, speed):
        if voice not in self.voices:
            raise ValueError("未知音色")
        for audio in self.backend.speech(text, voice, language, speed):
            pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
            if pcm.size:
                yield pcm.tobytes()

    def wav(self, frames):
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as output:
            output.setparams((1, 2, OUTPUT_RATE, 0, "NONE", "not compressed"))
            for frame in frames:
                output.writeframes(frame)
            if not output.getnframes():
                raise ValueError("未生成有效音频")
        return buffer.getvalue()

    def synthesize(self, text, voice, language, speed):
        return self.wav(self.speech_frames(text, voice, language, speed))

    def detect(self, raw):
        return detect_pcm_regions(self.vad, self.decode(raw))


def detect_pcm_regions(vad, samples):
    context = np.zeros(64, np.float32)
    state = np.zeros((2, 1, 128), np.float32)
    regions = []
    start = None
    for offset in range(0, samples.size, 512):
        frame = samples[offset:offset + 512]
        if frame.size < 512:
            frame = np.pad(frame, (0, 512 - frame.size))
        score, state = vad.run(None, {
            "input": np.concatenate((context, frame))[None, :],
            "state": state, "sr": np.array(16000, np.int64),
        })
        context = frame[-64:]
        if score.item() >= 0.5:
            if start is None:
                start = offset
        elif start is not None:
            regions.append({"start": start / 16000, "end": offset / 16000})
            start = None
    if start is not None:
        regions.append({"start": start / 16000, "end": samples.size / 16000})
    return regions
