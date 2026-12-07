import argparse
import os
import subprocess
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("HF_HOME", str(ROOT / "cache/huggingface"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import numpy as np

from studio_voice.backends import OUTPUT_RATE, LinuxSpeech
from studio_voice.engines import Engines
from studio_voice.sample import read_smoke_sample

SAMPLE = ROOT / "data/samples/zh-smoke.wav"
TEXT = "你好，欢迎使用语音服务。"


def prepare_sample():
    if read_smoke_sample(SAMPLE) is not None:
        return
    SAMPLE.parent.mkdir(parents=True, exist_ok=True)
    speech = LinuxSpeech(ROOT / "models")
    audio = np.concatenate(list(speech.speech(TEXT, "zf_xiaobei", "z", 1.1)))
    raw = (np.clip(audio, -1, 1) * 32767).astype("<i2")
    pcm = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(OUTPUT_RATE),
         "-ac", "1", "-i", "pipe:0", "-ar", "16000", "-f", "s16le", "pipe:1"],
        input=raw.tobytes(), capture_output=True, check=True,
    ).stdout
    with tempfile.TemporaryDirectory(dir=SAMPLE.parent) as directory:
        temporary = Path(directory) / SAMPLE.name
        with wave.open(str(temporary), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            output.writeframes(pcm)
        temporary.replace(SAMPLE)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare-sample", action="store_true")
    args = parser.parse_args()
    if args.prepare_sample:
        prepare_sample()
        return
    models = Engines(ROOT / "models")
    for text, voice, language, recognition_language in (
        (TEXT, "zf_xiaobei", "z", "zh"),
        (TEXT, "zm_yunxi", "z", "zh"),
        ("Welcome to Studio Voice.", "af_heart", "a", "en"),
        ("こんにちは。", "jf_alpha", "j", "ja"),
    ):
        audio = models.synthesize(text, voice, language, 1.1)
        transcript = models.transcribe(audio, recognition_language, 0)
        assert transcript.strip(), (voice, transcript)
        print(f"{models.device} / {voice}: {len(audio)} bytes, {transcript}", flush=True)
    assert models.detect(SAMPLE.read_bytes()), "Silero did not detect speech"


if __name__ == "__main__":
    main()
