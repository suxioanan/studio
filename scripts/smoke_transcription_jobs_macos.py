"""Real local async job smoke: macOS stock speech, never the live database."""
import io
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.store import Store, digest
from studio_voice.transcription_jobs import ROUTE


with TemporaryDirectory(prefix="studio-long-job-smoke-") as directory:
    root = Path(directory)
    clips = []
    for index, text in enumerate(("This first sentence is a test of the asynchronous transcription queue.",
                                  "This second sentence is saved in the result from another time segment.")):
        path = root / f"fixture-{index}.aiff"
        subprocess.run(["/usr/bin/say", "-v", "Daniel", "-o", str(path), text], timeout=20, check=True)
        clips.append(subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
                                              "-ar", "16000", "-ac", "1", "-f", "s16le", "-"], timeout=10))
    wave_file = io.BytesIO()
    with wave.open(wave_file, "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        output.writeframes(clips[0] + b"\0\0" * (29 * 16000) + clips[1])
    store = Store(root / "data")
    with store.connect() as db:
        db.execute("INSERT INTO keys VALUES (?,?,?)", ("isolated", "synthetic only", digest("smoke-async-fixture")))
    with patch.dict(os.environ, {"STUDIO_DATA": str(root / "data")}), TestClient(main.app) as client:
        auth = {"Authorization": "Bearer smoke-async-fixture", "Idempotency-Key": "smoke-async-1"}
        submit = client.post(ROUTE, headers=auth, data={"language": "en"},
                             files={"file": ("fixture.wav", wave_file.getvalue(), "audio/wav")})
        assert submit.status_code == 202, submit.text
        identifier = submit.json()["id"]
        for _ in range(90):
            status = client.get(f"{ROUTE}/{identifier}", headers=auth).json()
            if status["status"] == "completed":
                break
            assert status["status"] in ("running", "queued"), status
            time.sleep(1.6)
        else:
            raise TimeoutError("asynchronous smoke did not complete")
        value = client.get(f"{ROUTE}/{identifier}/result", headers=auth).json()
        assert len(value["segments"]) >= 2 and "first" in value["text"].lower() and "second" in value["text"].lower(), value
        assert value["subtitle_timing"] == "model_segments", value["subtitle_timing"]
        assert len(value["cues"]) >= 2
        assert value["cues"][0]["end"] < value["segments"][0]["end"]
        srt = client.get(f"{ROUTE}/{identifier}/result?format=srt", headers=auth)
        vtt = client.get(f"{ROUTE}/{identifier}/result?format=vtt", headers=auth)
        assert " --> " in srt.text and vtt.text.startswith("WEBVTT")
        assert not list((root / "data/transcription-jobs").glob("*.bin"))
        print("PASS: real local ASR queued >30-second synthetic WAV, two voiced results, model-timed SRT/VTT and JSON, removed source")
