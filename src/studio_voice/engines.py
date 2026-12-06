import io
import re
import subprocess
import wave
from pathlib import Path

import numpy as np
import onnxruntime as ort
from mlx_audio.stt.utils import load as load_asr
from mlx_audio.tts.utils import load as load_tts

ASR = "whisper-large-v3-turbo"
TTS = "kokoro-82m"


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


class Engines:
    def __init__(self, root):
        self.asr = load_asr(str(root / "asr" / ASR))
        self.tts = load_tts(str(root / "tts/kokoro-82m-4bit"))
        self.voices = sorted(path.stem for path in (root / "tts/kokoro-82m-4bit/voices").glob("*.safetensors"))
        self.vad = ort.InferenceSession(str(root / "vad/silero-vad.onnx"), providers=["CPUExecutionProvider"])

    @staticmethod
    def decode(raw):
        process = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-i", "pipe:0", "-vn",
             "-t", "121", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
            input=raw, capture_output=True, timeout=20,
        )
        samples = np.frombuffer(process.stdout, dtype="<f4")
        if process.returncode or not samples.size or samples.size > 120 * 16000:
            raise ValueError("需要可解码且不超过 120 秒的音频")
        return samples

    def transcribe(self, raw, language, temperature):
        result = self.asr.generate(self.decode(raw), language=language, temperature=temperature, verbose=False)
        return correct_transcription(result.text, language)

    def speech_frames(self, text, voice, language, speed):
        if voice not in self.voices:
            raise ValueError("未知音色")
        if language == "j":
            import unidic
            import unidic_lite

            if not (Path(unidic.DICDIR) / "mecabrc").is_file():
                unidic.DICDIR = unidic_lite.DICDIR
        for segment in self.tts.generate(text, voice=voice, speed=speed, lang_code=language):
            pcm = (np.clip(np.asarray(segment.audio), -1, 1) * 32767).astype("<i2")
            if pcm.size:
                yield pcm.tobytes()

    def wav(self, frames):
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as output:
            output.setparams((1, 2, self.tts.config.sample_rate, 0, "NONE", "not compressed"))
            for frame in frames:
                output.writeframes(frame)
            if not output.getnframes():
                raise ValueError("未生成有效音频")
        return buffer.getvalue()

    def synthesize(self, text, voice, language, speed):
        return self.wav(self.speech_frames(text, voice, language, speed))

    def detect(self, raw):
        samples = self.decode(raw)
        context = np.zeros(64, np.float32)
        state = np.zeros((2, 1, 128), np.float32)
        regions = []
        start = None
        for offset in range(0, samples.size, 512):
            frame = samples[offset:offset + 512]
            if frame.size < 512:
                frame = np.pad(frame, (0, 512 - frame.size))
            score, state = self.vad.run(None, {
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
