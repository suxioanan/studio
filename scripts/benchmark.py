import io
import json
import os
import platform
import resource
import time
import wave
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("HF_HOME", str(ROOT / "cache/huggingface"))

from studio_voice.engines import Engines

CASES = {
    "short_zh": ("你好，欢迎使用语音服务。", "zf_xiaobei", "z", "zh"),
    "long_zh": ("今天我们测试本地语音服务。\n系统会先合成语音，再识别合成后的声音。\n这个测试用于观察连续请求中的实际耗时。", "zf_xiaobei", "z", "zh"),
    "short_en": ("Hello, welcome to the local voice service.", "af_heart", "a", "en"),
    "short_ja": ("こんにちは。音声サービスへようこそ。", "jf_alpha", "j", "ja"),
    "mixed_zh_en": ("你好，欢迎使用 Studio Voice 本地语音服务。", "zf_xiaobei", "z", "zh"),
}


def seconds_of_audio(raw):
    with wave.open(io.BytesIO(raw)) as audio:
        return audio.getnframes() / audio.getframerate()


def measure(call):
    start = time.perf_counter()
    result = call()
    return result, round((time.perf_counter() - start) * 1000, 1)


def summary(samples):
    ordered = sorted(samples)
    return {
        "samples_ms": samples,
        "p50_ms": ordered[round(0.5 * (len(samples) - 1))],
        "p95_ms": ordered[round(0.95 * (len(samples) - 1))],
    }


def main():
    engines, load_ms = measure(lambda: Engines(ROOT / "models"))
    report = {"system": platform.platform(), "model_load_ms": load_ms, "cases": {}}
    for name, (text, voice, tts_language, asr_language) in CASES.items():
        tts, asr = [], []
        for index in range(4):
            audio, synth_ms = measure(lambda: engines.synthesize(text, voice, tts_language, 1.1))
            transcript, asr_ms = measure(lambda: engines.transcribe(audio, asr_language, 0))
            tts.append(synth_ms)
            asr.append(asr_ms)
            print(f"{name} sample {index + 1}: TTS {synth_ms} ms, ASR {asr_ms} ms", flush=True)
        report["cases"][name] = {
            "tts_first_ms": tts[0], "tts_warm": summary(tts[1:]),
            "asr_first_ms": asr[0], "asr_warm": summary(asr[1:]),
            "audio_seconds": round(seconds_of_audio(audio), 2), "transcript": transcript,
        }
    report["peak_process_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report["model_revisions"] = {
        file.parent.name: file.read_text().strip() for file in (ROOT / "models").glob("*/*/.revision")
    }
    destination = ROOT / "reports" / f"benchmark-{datetime.now():%Y%m%d}.json"
    destination.parent.mkdir(exist_ok=True)
    destination.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(destination)


if __name__ == "__main__":
    main()
