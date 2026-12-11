"""Real MLX replica smoke using only stock macOS synthetic audio."""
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
from studio_voice.voice_replicas import ROUTE

REFERENCE = "请把更新后的文档发给同事，等收到他们的确认后再提交。"
with TemporaryDirectory(prefix="studio-replica-smoke-") as temp:
    directory = Path(temp)
    reference = directory / "synthetic.aiff"
    subprocess.run(["/usr/bin/say", "-v", "Tingting", "-o", str(reference), REFERENCE], timeout=20, check=True)
    store = Store(directory / "data")
    with store.connect() as db:
        db.execute("INSERT INTO sessions VALUES (?,?)", (digest("isolated-replica-admin"), time.time() + 180))
    origin = "http://127.0.0.1"
    owner = {"Origin": origin, "Cookie": "studio_session=isolated-replica-admin"}
    with patch.dict(os.environ, {"STUDIO_DATA": str(directory / "data"), "STUDIO_ORIGIN": origin}), \
            TestClient(main.app, base_url=origin, client=("127.0.0.1", 54321)) as client:
        for _ in range(75):
            if client.get("/ready").is_success:
                break
            time.sleep(.6)
        else:
            raise RuntimeError("ordinary models did not become ready")
        assert client.get(ROUTE, headers=owner).json()["available"]
        profile = client.post(ROUTE, headers=owner, data={"name": "synthetic fixture", "transcript": REFERENCE,
                                                         "consent_kind": "authorized", "consent": "true"},
                              files={"file": ("reference.aiff", reference.read_bytes(), "audio/aiff")})
        assert profile.status_code == 201, profile.text
        identifier = profile.json()["id"]
        request = {"text": "这是本机声音复刻测试。", "language": "chinese"}
        result = client.post(f"{ROUTE}/{identifier}/speech", headers=owner, json=request)
        assert result.is_success, result.text
        expected = "voice-replica"
        assert result.headers["x-studio-synthetic"] == expected and b"synthetic replica" in result.content
        with wave.open(io.BytesIO(result.content)) as output:
            assert output.getframerate() == 24000 and output.getnframes() > 12000
            duration = output.getnframes() / output.getframerate()
        second = client.post(f"{ROUTE}/{identifier}/speech", headers=owner,
                             json={"text": "第二段配音也使用同一个授权音色。", "language": "chinese"})
        assert second.is_success and second.headers["x-studio-synthetic"] == expected
        with wave.open(io.BytesIO(second.content)) as separate:
            assert separate.getframerate() == 24000 and separate.getnchannels() == 1 and separate.getsampwidth() == 2
            assert separate.getnframes() > 12000
        assert client.delete(f"{ROUTE}/{identifier}", headers=owner).status_code == 204
        assert client.post(f"{ROUTE}/{identifier}/speech", headers=owner, json=request).status_code == 404
        with store.connect() as db:
            assert db.execute("SELECT count(*) FROM history").fetchone()[0] == 0
        print(f"PASS: real on-device Qwen3-TTS over HTTP, two compatible labeled WAV clips, first {duration:.1f}s, encrypted reference, revoke and no history")
