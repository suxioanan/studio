import json
import os
import secrets
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from studio_voice.engines import Engines

from studio_voice.main import app

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = {"Origin": "http://testserver"}


def verify(client):
    for _ in range(120):
        if client.get("/ready").status_code == 200:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("Models not ready")
    password = secrets.token_urlsafe(24)
    credentials = {"password": password, "setup_token": os.environ["STUDIO_SETUP_TOKEN"]}
    client.post("/api/auth/setup", headers=ORIGIN, json=credentials).raise_for_status()
    client.post("/api/auth/login", headers=ORIGIN, json={"password": password}).raise_for_status()
    with wave.open(str(ROOT / "data/samples/zh-smoke.wav")) as audio:
        pcm = audio.readframes(audio.getnframes())
    clip = client.post("/v1/audio/speech", headers=ORIGIN,
                       json={"input": "等一下我想问一下今天星期几", "voice": "zf_xiaobei"})
    clip.raise_for_status()
    cue = (np.clip(Engines.decode(clip.content), -1, 1) * 32767).astype("<i2").tobytes()
    with client.websocket_connect("/v1/realtime", headers=ORIGIN) as socket:
        ready = socket.receive_json()
        assert ready["llm"] and ready["button_interrupt"]
        rounds = []
        for turn in range(5):
            for offset in range(0, len(pcm), 1024):
                socket.send_bytes(pcm[offset:offset + 1024].ljust(1024, b"\0"))
            socket.send_json({"type": "commit"})
            start = time.monotonic()
            transcript = first_audio = None
            reply = []
            timing = None
            while True:
                packet = socket.receive()
                if packet.get("bytes"):
                    first_audio = first_audio or time.monotonic()
                    continue
                event = json.loads(packet["text"])
                if event["type"] == "error":
                    raise RuntimeError(event["message"])
                if event["type"] == "transcript.final":
                    transcript = event["text"]
                if event["type"] == "reply.delta":
                    reply.append(event["text"])
                if event["type"] == "metrics.turn":
                    timing = event["timings_ms"]
                if event["type"] == "reply.done":
                    socket.send_json({"type": "playback", "active": False, "turn": event["turn"]})
                    time.sleep(0.55)
                    break
            assert transcript and reply and first_audio and timing, (transcript, reply, timing)
            marks = ("asr_queued", "asr_start", "asr_text", "llm_request", "llm_first_text",
                     "first_phrase", "tts_queued", "tts_start", "tts_audio", "pcm_sent")
            assert [timing[key] for key in marks] == sorted(timing[key] for key in marks), timing
            print("Stages:", json.dumps(timing), flush=True)
            latency = first_audio - start
            rounds.append(latency)
            print(f"Round {turn + 1}: first reply audio {latency:.2f}s; "
                  f"{len(''.join(reply))} reply characters", flush=True)
        ordered = sorted(rounds)
        print(f"Commit to first PCM: P50 {ordered[2]:.2f}s, observed max {ordered[-1]:.2f}s", flush=True)

        for offset in range(0, len(pcm), 1024):
            socket.send_bytes(pcm[offset:offset + 1024].ljust(1024, b"\0"))
        socket.send_json({"type": "commit"})
        while not (packet := socket.receive()).get("bytes"):
            if json.loads(packet["text"])["type"] == "error":
                raise AssertionError(packet)
        interruption_start = time.monotonic()
        for offset in range(0, len(cue), 1024):
            socket.send_bytes(cue[offset:offset + 1024].ljust(1024, b"\0"))
        socket.send_json({"type": "commit"})
        while True:
            packet = socket.receive()
            if "text" in packet:
                event = json.loads(packet["text"])
                if event["type"] == "speech.start":
                    break
        print(f"Injected speech to server interruption event: {time.monotonic() - interruption_start:.3f}s "
              "(unpaced PCM, excludes browser playback)", flush=True)

        # Manually stop the current reply, then ask an ordinary question on the same socket.
        old_turn = event["turn"]
        def expect_ack(target, status):
            socket.send_json({"type": "interrupt", "turn": target})
            while True:
                packet = socket.receive()
                if packet.get("text"):
                    event = json.loads(packet["text"])
                    assert event["type"] not in ("error", "speech.start"), event
                    if event["type"] == "reply.interrupted":
                        assert (event["turn"], event["status"]) == (target, status)
                        return
        expect_ack(old_turn, "interrupted")
        expect_ack(old_turn, "already_interrupted")
        for offset in range(0, len(pcm), 1024):
            socket.send_bytes(pcm[offset:offset + 1024].ljust(1024, b"\0"))
        socket.send_json({"type": "commit"})
        new_turn = None
        got_audio = False
        while True:
            packet = socket.receive()
            if packet.get("bytes"):
                assert new_turn is not None, "Old audio after interrupt acknowledgement"
                got_audio = True
                continue
            event = json.loads(packet["text"])
            assert event["type"] != "error", event
            if event["type"] == "speech.start":
                new_turn = event["turn"]
                assert new_turn == old_turn + 1
                socket.send_json({"type": "interrupt", "turn": old_turn})
            elif event["type"] == "reply.interrupted":
                assert event["turn"] == old_turn and event["status"] == "ignored"
            else:
                assert event["turn"] == new_turn
            if event["type"] == "reply.done":
                assert got_audio
                break


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "run") as directory:
        os.environ.update(STUDIO_DATA=directory, STUDIO_SETUP_TOKEN=secrets.token_urlsafe(24),
                          STUDIO_ORIGIN="http://testserver")
        with TestClient(app) as client:
            verify(client)
