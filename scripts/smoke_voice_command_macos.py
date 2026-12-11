"""Real local ASR command smoke with macOS synthetic phrases only."""
from base64 import b64decode
import io
import os
import wave
import numpy as np
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.store import Store, digest

URL = "/api/voice-command/transcribe"
ORIGIN = "http://127.0.0.1"
PHRASES = [
    ("暂停配音。", {"action":"pause_narration"}),
    ("播放第二段。", {"action":"play_segment","index":2}),
    ("查询转录进度。", {"action":"transcription_progress"}),
    ("请不要播放第二段。", None),
    ("今天几月几号？", {"action":"local_date"}),
    ("现在几点？", {"action":"local_time"}),
    ("今天星期几？", {"action":"local_weekday"}),
    ("北京今天天气怎么样？", {"action":"weather", "city":"北京", "day":"today"}),
]

with TemporaryDirectory(prefix="studio-command-smoke-") as temp:
    home = Path(temp)
    store = Store(home / "data")
    with store.connect() as db:
        db.execute("INSERT INTO sessions VALUES (?,?)", (digest("command-smoke-fixture"), time.time()+300))
    with patch.dict(os.environ, {"STUDIO_DATA":str(home / "data"), "STUDIO_ORIGIN":ORIGIN}), \
            TestClient(main.app, base_url=ORIGIN, client=("127.0.0.1", 45520)) as client:
        for _ in range(75):
            if client.get("/ready").is_success:
                break
            time.sleep(.6)
        else:
            raise RuntimeError("model did not become ready")
        headers = {"Origin":ORIGIN, "Cookie":"studio_session=command-smoke-fixture", "Content-Type":"application/octet-stream"}
        for i, (phrase, expected) in enumerate(PHRASES):
            sample = home / f"{i}.aiff"
            subprocess.run(["/usr/bin/say", "-v", "Tingting", "-o", str(sample), phrase], timeout=15, check=True)
            with patch.object(main, "lookup_weather", new_callable=AsyncMock,
                              return_value=("北京今天晴，最低零下二度，最高八度。", "open_meteo")) as fixture:
                result = client.post(URL, content=sample.read_bytes(), headers=headers)
                if expected and expected["action"] == "weather":
                    fixture.assert_awaited_once()
                    assert result.json()["weather_source"] == "open_meteo"
                else:
                    fixture.assert_not_called()
            payload = result.json()
            assert result.is_success and payload["command"] == expected, (i, payload.get("transcript"))
            if expected and (expected["action"].startswith("local_") or expected["action"] == "weather"):
                assert payload["answer"].endswith("。")
                audio = b64decode(payload["announcement_wav"], validate=True)
                with wave.open(io.BytesIO(audio)) as speech:
                    assert speech.getframerate() == 24000 and speech.getnframes() >= 4800
            else:
                assert "announcement_wav" not in payload
        weak = home / "weak.aiff"
        subprocess.run(["/usr/bin/say", "-v", "Tingting", "-o", str(weak), "查询转录进度。"], timeout=15, check=True)
        pcm = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-i", str(weak), "-ac","1",
                                       "-ar","16000","-f","f32le","-"], timeout=10)
        speech = np.frombuffer(pcm,dtype="<f4")
        scale = .004 / max(float(np.max(np.abs(speech))), .001)
        padded = np.pad(speech * scale, (16000*3,16000*2))
        assert np.sqrt(np.mean(padded**2)) < .004
        buf = io.BytesIO()
        with wave.open(buf,"wb") as out:
            out.setparams((1,2,16000,0,"NONE","not compressed"))
            out.writeframes((padded * 32767).astype("<i2").tobytes())
        result = client.post(URL, content=buf.getvalue(), headers=headers)
        assert result.status_code == 200 and result.json()["command"] == {"action":"transcription_progress"}, result.text
        with store.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 0
        print("PASS: actual local ASR recognized existing and local clock commands, synthesized clock answers, handled quiet speech, rejected negation, no audio history")
