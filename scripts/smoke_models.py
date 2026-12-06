import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("HF_HOME", str(ROOT / "cache/huggingface"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import numpy as np
import onnxruntime as ort
from mlx_audio.stt.utils import load as load_asr
from mlx_audio.tts.utils import load as load_tts


def check_vad():
    session = ort.InferenceSession(
        str(ROOT / "models/vad/silero-vad.onnx"),
        providers=["CPUExecutionProvider"],
    )
    probability, _ = session.run(
        None,
        {
            "input": np.zeros((1, 576), dtype=np.float32),
            "state": np.zeros((2, 1, 128), dtype=np.float32),
            "sr": np.array(16000, dtype=np.int64),
        },
    )
    score = probability.item()
    if not 0 <= score <= 1:
        raise RuntimeError(f"Invalid VAD probability: {score}")
    print(f"Silero CPU: {score:.4f}", flush=True)


def check_chinese():
    tts = load_tts(str(ROOT / "models/tts/kokoro-82m-4bit"))
    segments = list(tts.generate("你好，欢迎使用语音服务。", voice="zf_xiaobei", lang_code="z"))
    audio = np.concatenate([np.asarray(segment.audio).reshape(-1) for segment in segments])
    if not np.isfinite(audio).all() or not np.any(audio):
        raise RuntimeError("Kokoro returned invalid audio")
    sample_rate = tts.config.sample_rate
    print(f"Kokoro: {audio.size / sample_rate:.2f}s at {sample_rate} Hz", flush=True)

    from math import gcd
    from scipy.signal import resample_poly

    divisor = gcd(16000, sample_rate)
    waveform = resample_poly(audio, 16000 // divisor, sample_rate // divisor)
    asr = load_asr(str(ROOT / "models/asr/whisper-large-v3-turbo"))
    result = asr.generate(waveform, language="zh", temperature=0.0, verbose=False)
    if not result.text.strip():
        raise RuntimeError("Whisper returned empty transcription")
    print(f"Whisper: {result.text}", flush=True)


if __name__ == "__main__":
    check_vad()
    check_chinese()
