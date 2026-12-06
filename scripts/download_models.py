import argparse
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("HF_HOME", str(ROOT / "cache/huggingface"))

from huggingface_hub import snapshot_download

MODELS = {
    "mlx-community/whisper-large-v3-turbo-asr-fp16": (
        "asr/whisper-large-v3-turbo",
        "624c19c9af5603fa73b83bce14d4aeea96156d18",
    ),
    "mlx-community/Kokoro-82M-4bit": (
        "tts/kokoro-82m-4bit",
        "e4468a460f6f70b9125a003e0adb1ab7d4904bbd",
    ),
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", choices=MODELS)
    selection = parser.parse_args().model
    for repository, (directory, revision) in MODELS.items():
        if selection and repository != selection:
            continue
        destination = ROOT / "models" / directory
        print(f"{repository}@{revision}", flush=True)
        snapshot_download(repository, revision=revision, local_dir=destination)
        (destination / ".revision").write_text(f"{revision}\n")


if __name__ == "__main__":
    main()
