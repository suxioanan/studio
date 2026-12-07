import io
import os
import tempfile
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from openai import OpenAI

from studio_voice.main import app

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "temporary-verification-password"
SETUP = "temporary-verification-token"
ORIGIN = {"Origin": "http://testserver"}


def verify(client):
    for attempt in range(120):
        if client.get("/ready").status_code == 200:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("Models did not become ready")
    assert client.get("/").status_code == 200
    assert client.get("/docs").status_code == 401
    assert client.get("/v1/models").status_code == 401
    assert client.post("/api/auth/setup", json={"password": PASSWORD, "setup_token": SETUP}).status_code == 403
    assert client.post("/api/auth/setup", headers=ORIGIN,
                       json={"password": PASSWORD, "setup_token": SETUP}).status_code == 200
    assert client.post("/api/auth/login", headers=ORIGIN, json={"password": PASSWORD}).status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    keys = [client.post("/api/keys", headers=ORIGIN, json={"name": name}).json() for name in ("first", "second")]
    first, second = keys
    assert client.get("/api/settings").json() == {"save_user_audio": True, "save_conversation": True}
    with TestClientProxy(app) as transport:
        sdk = OpenAI(http_client=transport, base_url="http://testserver/v1", api_key=first["key"])
        auth = {"Authorization": "Bearer " + first["key"]}
        other = {"Authorization": "Bearer " + second["key"]}
        fixture = ROOT / "data/samples/zh-smoke.wav"
        for keep_audio, keep_text in ((True, True), (True, False), (False, True), (False, False)):
            before = {row["id"] for row in transport.get("/api/history", headers=auth).json()}
            assert client.patch("/api/settings", headers=ORIGIN, json={
                "save_user_audio": keep_audio, "save_conversation": keep_text,
            }).status_code == 200
            with fixture.open("rb") as source:
                result = sdk.audio.transcriptions.create(model="whisper-large-v3-turbo", file=source, language="zh")
            assert "语音服务" in result.text, result.text
            with sdk.audio.speech.with_streaming_response.create(
                model="kokoro-82m", voice="zf_xiaobei", input="你好，欢迎使用语音服务。", response_format="wav",
            ) as result:
                with wave.open(io.BytesIO(result.read())) as audio:
                    assert audio.getframerate() == 24000 and audio.getnframes() > 0
            rows = [row for row in transport.get("/api/history", headers=auth).json() if row["id"] not in before]
            assert sorted(row["kind"] for row in rows) == (
                (["asr"] if keep_audio or keep_text else []) + (["tts"] if keep_text else [])
            ), rows
            for row in rows:
                assert bool(row["text"]) == keep_text
                assert bool(row["has_audio"]) == (keep_audio if row["kind"] == "asr" else keep_text)
                path = "/api/recordings/" + row["id"]
                assert transport.get(path, headers=other).status_code == 404
                if row["has_audio"]:
                    assert transport.get(path, headers=auth).status_code == 200
                assert transport.delete("/api/history/" + row["id"], headers=auth).status_code == 204
        stream = transport.post("/v1/audio/speech", headers=auth, json={
            "input": "你好。\n欢迎使用语音服务。", "response_format": "pcm", "stream": True,
        })
        assert stream.status_code == 200 and stream.headers["x-audio-rate"] == "24000", stream.text
        assert len(stream.content) > 1000 and len(stream.content) % 2 == 0
        response = transport.post("/v1/audio/vad", headers=auth, files={"file": fixture.read_bytes()})
        assert response.status_code == 200 and response.json()["segments"], response.text
        with wave.open(str(fixture)) as sample:
            pcm = sample.readframes(sample.getnframes())
        with client.websocket_connect("/v1/audio/transcriptions/realtime", headers={**auth, **ORIGIN}) as ws:
            assert ws.receive_json()["type"] == "ready"
            for offset in range(0, len(pcm), 1024):
                ws.send_bytes(pcm[offset:offset + 1024].ljust(1024, b"\0"))
            ws.send_json({"type": "commit"})
            for _ in range(10):
                event = ws.receive_json()
                assert event["type"] != "error", event
                if event["type"] == "transcript.final":
                    assert event["text"].strip()
                    break
            else:
                raise AssertionError("missing final realtime transcript")
        config = client.get("/api/realtime/voice").json()
        selected_voice = "zm_yunxi"
        assert config["voice"] == "zf_xiaobei" and selected_voice in config["voices"]
        assert len(config["voices"]) == 8
        assert client.put("/api/realtime/voice", headers=ORIGIN, json={"voice": "af_heart"}).status_code == 400
        history_before = client.get("/api/history").json()
        for voice in config["voices"]:
            preview = client.post("/api/realtime/voice/preview", headers=ORIGIN, json={"voice": voice})
            assert preview.status_code == 200, preview.text
            with wave.open(io.BytesIO(preview.content)) as sample:
                assert sample.getframerate() == 24000 and sample.getnframes() > 0
        assert client.get("/api/history").json() == history_before
        assert client.put("/api/realtime/voice", headers=ORIGIN, json={"voice": selected_voice}).json()["voice"] == selected_voice
        from studio_voice.store import Store
        assert Store(Path(os.environ["STUDIO_DATA"])).get_reply_voice() == selected_voice

        class MockStream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def __aiter__(self):
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="。"))])
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="你好。"))])
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="请继续。"))])

        create = AsyncMock(return_value=MockStream())
        save = app.state.store.save

        def save_with_one_failure(owner, kind, text, audio):
            if kind == "tts" and text == "请继续。":
                raise OSError("isolated history write failure")
            return save(owner, kind, text, audio)
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:1/v1", "LLM_MODEL": "fixture"}):
            with (
                patch("openai.AsyncOpenAI", return_value=AsyncMock()) as mock_llm,
                patch.object(app.state.engines, "synthesize", wraps=app.state.engines.synthesize) as rendered,
                patch.object(app.state.store, "save", side_effect=save_with_one_failure) as saved,
            ):
                mock_llm.return_value.__aenter__.return_value.chat.completions.create = create
                with client.websocket_connect("/v1/realtime", headers={**auth, **ORIGIN}) as ws:
                    assert ws.receive_json()["llm"] is True
                    for offset in range(0, len(pcm), 1024):
                        ws.send_bytes(pcm[offset:offset + 1024].ljust(1024, b"\0"))
                    ws.send_json({"type": "commit"})
                    received_audio = []
                    completed = None
                    for _ in range(20):
                        packet = ws.receive()
                        if packet.get("bytes"):
                            received_audio.append(packet["bytes"])
                        elif "text" in packet:
                            import json
                            event = json.loads(packet["text"])
                            assert event["type"] != "error", event
                            if event["type"] == "reply.delta":
                                assert event["voice"] == selected_voice
                            if event["type"] == "reply.done":
                                completed = event
                                break
                    assert completed and completed["audio_chunks"] == len(received_audio) == 2
                    assert completed["audio_ms"] == round(sum(map(len, received_audio)) / 48, 1)
                    assert create.await_count == 1
                assert [call.args for call in rendered.call_args_list] == [
                    ("你好。", selected_voice, "z", 1.1), ("请继续。", selected_voice, "z", 1.1),
                ]
                assert any(call.args[1:3] == ("tts", "请继续。") for call in saved.call_args_list)
                assert all(len(audio) > 1000 and len(audio) % 2 == 0 for audio in received_audio)
        print("Verified that failed history storage does not drop already-synthesized audio.")
        print("Verified all 8 previews, persistence, and real realtime PCM from the selected voice.")
        print("Verified streamed LLM fixture and real Kokoro reply audio.")
        print("Verified realtime PCM transcription with the real models.")
        assert client.delete("/api/keys/" + first["id"], headers=ORIGIN).status_code == 204
        assert transport.get("/v1/models", headers=auth).status_code == 401
    for _ in range(60):
        current = client.get("/api/system/status").json()
        if not (current["pending"] or current["realtime_connections"]):
            break
        time.sleep(0.1)
    warm = client.post("/api/models/warmup", headers=ORIGIN)
    assert warm.status_code == 200, (warm.text, current)
    assert client.post("/api/models/unload", headers=ORIGIN).status_code == 200
    assert client.get("/ready").status_code == 503
    assert client.post("/api/models/load", headers=ORIGIN).status_code == 200
    assert client.get("/ready").status_code == 200
    print("Verified model warmup, unload and reload.")
    print("Verified ASR/TTS SDK, VAD, authentication, key revocation, history isolation and all storage combinations.")


class TestClientProxy(TestClient):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "run") as directory:
        os.environ.update(STUDIO_DATA=directory, STUDIO_SETUP_TOKEN=SETUP, STUDIO_ORIGIN="http://testserver")
        with TestClient(app) as client:
            verify(client)
