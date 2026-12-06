import os
import secrets
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from studio_voice.main import app

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = {"Origin": "http://testserver"}


def verify(client):
    for attempt in range(120):
        if client.get("/ready").is_success:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("Models not ready")
    password = secrets.token_urlsafe(24)
    client.post("/api/auth/setup", headers=ORIGIN, json={
        "password": password, "setup_token": os.environ["STUDIO_SETUP_TOKEN"],
    }).raise_for_status()
    client.post("/api/auth/login", headers=ORIGIN, json={"password": password}).raise_for_status()
    key = client.post("/api/keys", headers=ORIGIN, json={"name": "verification"}).json()["key"]
    auth = {**ORIGIN, "Authorization": f"Bearer {key}"}
    endpoint = "/v1/audio/speech"
    sample = (ROOT / "data/samples/zh-smoke.wav").read_bytes()
    assert client.post(endpoint, headers=auth, json={"input": "字" * 2001}).status_code == 422
    assert client.post("/v1/audio/transcriptions", headers=auth, files={"file": b"invalid"}).status_code == 400
    result_codes = []
    audio_request = {"input": "你好，欢迎使用本地语音服务。"}
    for _ in range(5):
        with ThreadPoolExecutor(max_workers=8) as workers:
            requests = [workers.submit(client.post, endpoint, headers=auth, json=audio_request) for _ in range(8)]
            statuses = [request.result().status_code for request in requests]
            assert 200 in statuses and set(statuses) <= {200, 429}, statuses
            result_codes.extend(statuses)
        asr = client.post("/v1/audio/transcriptions", headers=auth, files={"file": ("sample.wav", sample)})
        asr.raise_for_status()
        assert "语音服务" in asr.json()["text"]
        assert client.get("/api/system/status").json()["pending"] == 0
    assert 429 in result_codes
    print(f"5 rounds: {result_codes.count(200)} successful TTS, {result_codes.count(429)} bounded rejections, 5 successful ASR.")
    print("Input validation, queue recovery and ASR/TTS with an unreachable LLM passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "run") as directory:
        os.environ.update(STUDIO_DATA=directory, STUDIO_SETUP_TOKEN=secrets.token_urlsafe(24),
                          STUDIO_ORIGIN="http://testserver", LLM_BASE_URL="http://127.0.0.1:1/v1",
                          LLM_MODEL="unavailable")
        with TestClient(app) as client:
            verify(client)
