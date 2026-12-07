import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("HF_HOME", str(ROOT / "cache/huggingface"))

from huggingface_hub import snapshot_download

MAC_MODELS = {
    "mlx-community/whisper-large-v3-turbo-asr-fp16": (
        "asr/whisper-large-v3-turbo",
        "624c19c9af5603fa73b83bce14d4aeea96156d18",
    ),
    "mlx-community/Kokoro-82M-4bit": (
        "tts/kokoro-82m-4bit",
        "e4468a460f6f70b9125a003e0adb1ab7d4904bbd",
    ),
}

LINUX_MODELS = {
    "dropbox-dash/faster-whisper-large-v3-turbo": (
        "asr/whisper-large-v3-turbo-ct2",
        "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
    ),
}


REQUIRED_FILES = {
    "asr/whisper-large-v3-turbo": {
        "config.json": 1301, "tokenizer.json": 2710337, "preprocessor_config.json": 340,
        "generation_config.json": 3772, "model.safetensors": 1613977443,
    },
    "tts/kokoro-82m-4bit": {
        "config.json": 2412, "kokoro-v1_0.safetensors": 282749025,
        **{f"voices/{voice}.safetensors": 522339 for voice in (
            "zf_xiaobei", "zf_xiaoni", "zf_xiaoxiao", "zf_xiaoyi",
            "zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang", "af_heart", "jf_alpha",
        )},
    },
    "asr/whisper-large-v3-turbo-ct2": {
        "config.json": 2263, "tokenizer.json": 2710337, "vocabulary.json": 1068114,
        "preprocessor_config.json": 340, "model.bin": 1617884929,
    },
}


def validate_required_files(destination, files):
    invalid = [
        name for name, expected in files.items()
        if not (path := destination / name).is_file() or path.stat().st_size != expected
    ]
    if invalid:
        raise RuntimeError(f"模型下载不完整：{destination} 缺少或损坏的文件：{', '.join(invalid)}")


def main():
    parser = argparse.ArgumentParser()
    default = os.environ.get("STUDIO_PLATFORM", {"darwin": "mac", "linux": "linux"}.get(sys.platform))
    parser.add_argument("--platform", choices=("mac", "linux"), default=default)

    parser.add_argument("--model", choices=MAC_MODELS.keys() | LINUX_MODELS.keys())
    args = parser.parse_args()
    if args.platform not in {"mac", "linux"}:
        parser.error("--platform 需要为 mac 或 linux")
    models = MAC_MODELS if args.platform == "mac" else LINUX_MODELS
    selection = args.model
    if selection and selection not in models:
        parser.error("所选模型与目标平台不匹配")
    for repository, (directory, revision) in models.items():
        if selection and repository != selection:
            continue
        destination = ROOT / "models" / directory
        print(f"{repository}@{revision}", flush=True)
        marker = destination / ".revision"
        marker.unlink(missing_ok=True)
        snapshot_download(repository, revision=revision, local_dir=destination)
        validate_required_files(destination, REQUIRED_FILES[directory])
        marker.write_text(f"{revision}\n")


if __name__ == "__main__":
    main()
