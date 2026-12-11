"""Paced Studio WebSocket acceptance with stock macOS voices and local models only."""
import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.store import digest

ORIGIN = "http://127.0.0.1"
WS = "ws://127.0.0.1/v1/realtime?speaker_filter=1&speaker_focus=1"


def exercise(model):
    with TemporaryDirectory(prefix="studio-focus-") as temp:
        home = Path(temp)
        key = home / "speaker.key"
        key.write_bytes(secrets.token_bytes(32))
        key.chmod(0o600)
        sentences = [
            ("Tingting", "今天的项目进展已经整理好了，明天上午九点我们一起核对。"),
            ("Tingting", "这是一段用于验证的合成录音，会议安排在下周三下午三点。"),
            ("Tingting", "请把新的测试报告发给项目负责人，确认之后再提交代码。"),
            ("Meijia", "我想问一下价格是多少，我们什么时候可以安排测试？"),
            ("Tingting", "嗯好的好的。"),
            ("Tingting", "我想插一句，我们先检查一下今天的安排。"),
        ]
        samples = []
        for i, (voice, phrase) in enumerate(sentences):
            sample = home / f"clip-{i}.aiff"
            subprocess.run(["/usr/bin/say", "-v", voice, "-o", str(sample), phrase], timeout=20, check=True)
            samples.append(sample.read_bytes())
        config = {"STUDIO_DATA":str(home/"data"), "STUDIO_SPEAKER_MODEL":str(model),
                  "STUDIO_SPEAKER_KEY_FILE":str(key), "STUDIO_SPEAKER_THRESHOLD":".75",
                  "STUDIO_ORIGIN":ORIGIN, "LLM_BASE_URL":"", "LLM_MODEL":"", "LLM_API_KEY":""}
        with patch.dict(os.environ, config), TestClient(main.app, base_url=ORIGIN, client=("127.0.0.1", 47001)) as client:
            token = secrets.token_urlsafe(32)
            headers = {"Cookie":"studio_session="+token, "Origin":ORIGIN}
            with main.app.state.store.connect() as db:
                db.execute("INSERT INTO sessions VALUES (?,?)", (digest(token), time.time()+300))
                db.execute("UPDATE settings SET value=0 WHERE name IN ('save_user_audio','save_conversation')")
            ready = time.monotonic()+75
            while not client.get("/ready").is_success:
                if time.monotonic() > ready: raise RuntimeError("models unavailable")
                time.sleep(.3)
            result = client.post("/v1/audio/voiceprint/enroll", headers=headers, data={"consent":"true"},
                                 files=[("samples",("test.aiff", clip, "audio/aiff")) for clip in samples[:3]])
            assert result.is_success and result.json()["enrolled"], result.text

            def play_case(sample, expectation, *, focused=True):
                pcm = (np.clip(main.Engines.decode(sample), -1, 1) * 32767).astype("<i2").tobytes()
                path = WS if focused else WS.split("?")[0]
                with client.websocket_connect(path, headers=headers) as socket:
                    received = socket.receive_json()
                    assert received.get("speaker_focus", False) is focused
                    # Hold the server's existing playback gate open; the browser's real
                    # AudioBufferSourceNode stop is covered separately by the Chromium test.
                    socket.send_json({"type":"playback","active":True})
                    start = time.monotonic()
                    for idx in range(0, len(pcm), 1024):
                        socket.send_bytes(pcm[idx:idx+1024].ljust(1024,b"\0"))
                        time.sleep(max(0, start+(idx//1024+1)*.032-time.monotonic()))
                    socket.send_json({"type":"commit"})
                    events = []
                    while len(events) < 8:
                        event = socket.receive_json()
                        events.append(event)
                        if not focused and event["type"] == "speech.start":
                            return {"result": "started_new_turn"}
                        if event["type"] == "focus.outcome":
                            break
                    assert events[-1]["type"] == "focus.outcome", events
                    assert events[-1]["result"] in expectation, events
                    assert any(event["type"] == "speech.start" for event in events) == (
                        events[-1]["result"] == "interrupted"), events
                    return events[-1]

            results = {
                "same_other_voice_normal_mode": play_case(samples[3], set(), focused=False),
                "other_voice": play_case(samples[3], {"no_match"}),
                "short_acknowledgement": play_case(samples[4], {"acknowledgement","too_short","unclear"}),
                "enrolled_speaker_interrupts": play_case(samples[5], {"interrupted"}),
            }
            with main.app.state.store.connect() as db:
                assert db.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 0
            print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=main.ROOT/"models/speaker/campplus.onnx")
    args = parser.parse_args()
    signal.alarm(145)
    exercise(args.model.resolve())
