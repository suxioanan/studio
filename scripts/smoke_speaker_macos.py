"""Exercise Studio endpoints with local CAM++, Silero, Whisper and stock macOS voices."""
import argparse
import os
from pathlib import Path
import secrets
import signal
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

import numpy as np
import onnxruntime
from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.engines import Engines, correct_transcription
from studio_voice.realtime import wav_input
from studio_voice.store import digest


def main_test(model):
    root = main.ROOT

    class LocalSpeech:
        def __init__(self):
            from mlx_audio.stt.utils import load
            self.asr = load(str(root / "models/asr" / main.ASR))
            self.vad = onnxruntime.InferenceSession(str(root / "models/vad/silero-vad.onnx"),
                                                     providers=["CPUExecutionProvider"])
            self.device = "Metal"

        def transcribe_samples(self, samples, language, temperature):
            return correct_transcription(
                self.asr.generate(samples, language=language, temperature=temperature, verbose=False).text,
                language,
            )

        def transcribe(self, raw, language, temperature):
            return self.transcribe_samples(Engines.decode(raw), language, temperature)

    with TemporaryDirectory(prefix="studio-speaker-smoke-") as location:
        folder = Path(location)
        key = folder / "key"
        with open(key, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
            output.write(secrets.token_bytes(32))
        sentences = [
            ("Tingting", "今天的项目进展已经整理好了，明天上午九点我们一起核对。"),
            ("Tingting", "这是一段用于验证的合成录音，会议安排在下周三下午三点。"),
            ("Tingting", "请把新的测试报告发给项目负责人，确认之后再提交代码。"),
            ("Tingting", "测试结果已全部记录，我们会在本周末之前完成复查工作。"),
            ("Daniel", "This synthetic example is spoken with a different stock voice for the local check."),
        ]
        audio = []
        for index, (voice, sentence) in enumerate(sentences):
            path = folder / f"clip-{index}.aiff"
            subprocess.run(["/usr/bin/say", "-v", voice, "-o", str(path), sentence],
                           timeout=20, check=True)
            audio.append(path.read_bytes())
        with patch.dict(os.environ, {"STUDIO_DATA": str(folder / "data"), "STUDIO_SPEAKER_MODEL": str(model),
                                     "STUDIO_SPEAKER_KEY_FILE": str(key), "STUDIO_SPEAKER_THRESHOLD": ".75",
                                     "LLM_BASE_URL": "", "LLM_MODEL": "", "LLM_API_KEY": ""}), \
                patch.object(main, "load_engines", LocalSpeech), TestClient(main.app) as client:
            token = secrets.token_urlsafe(32)
            with main.app.state.store.connect() as db:
                db.execute("INSERT INTO keys VALUES ('smoke','isolated',?)", (digest(token),))
                db.execute("UPDATE settings SET value=0 WHERE name IN ('save_user_audio','save_conversation')")
            headers = {"Authorization": f"Bearer {token}"}
            base = "/v1/audio/voiceprint"
            end = time.monotonic() + 60
            while time.monotonic() < end:
                if client.get("/ready").is_success and client.get(base, headers=headers).json().get("available"):
                    break
                time.sleep(.35)
            else:
                raise RuntimeError("Local engines unavailable")
            enrolled = client.post(base + "/enroll", data={"consent": "true"}, headers=headers,
                                   files=[("samples", ("test.aiff", clip, "audio/aiff")) for clip in audio[:3]])
            assert enrolled.is_success and enrolled.json()["enrolled"], enrolled.text
            for index, expected in ((3, "match"), (4, "no_match")):
                result = client.post(base + "/verify", headers=headers,
                                     files={"file": ("test.aiff", audio[index], "audio/aiff")})
                assert result.json() == {"status": expected}, result.text
            print("PASS: actual CAM++ HTTP registration, same voice with different text, different stock voice rejection")

            def pcm(clip):
                return (np.clip(Engines.decode(clip), -1, 1) * 32767).astype("<i2").tobytes()

            silence = bytes(32000)
            expanded = [pcm(audio[index]) for index in (3, 4, 0)]
            file = wav_input(silence.join(expanded))
            transcript = client.post("/v1/audio/diarizations", headers=headers, data={"speaker_count": "2"},
                                     files={"file": ("conversation.wav", file, "audio/wav")})
            assert transcript.is_success, transcript.text
            segments = transcript.json()["segments"]
            encountered = []
            start = 0.0
            for pcm_clip in expanded:
                end = start + len(pcm_clip) / 32000
                labels = {}
                for part in segments:
                    overlap = min(part["end"], end) - max(part["start"], start)
                    if overlap > 0 and part["speaker"] != "unknown":
                        labels[part["speaker"]] = labels.get(part["speaker"], 0) + overlap
                assert labels, segments
                encountered.append(max(labels, key=labels.get))
                start = end + 1
            assert encountered[0] == encountered[2] != encountered[1], encountered
            assert all(part["text"].strip() and part["start"] < part["end"] for part in segments), segments
            print("PASS: actual CAM++ / Silero / Whisper HTTP diarization:", len(segments), "transcribed segments, two speaker labels")

            def send(ws, clip):
                payload = pcm(clip)
                for offset in range(0, len(payload), 1024):
                    ws.send_bytes(payload[offset:offset+1024].ljust(1024, bytes(1)))
                ws.send_json({"type": "commit"})

            with client.websocket_connect("/v1/realtime?speaker_filter=1", headers=headers) as ws:
                assert ws.receive_json()["speaker_filter"]
                send(ws, audio[4])
                rejection = ws.receive_json()
                assert rejection == {"type": "speaker.rejected", "reason": "no_match"}, rejection
                send(ws, audio[3])
                for _ in range(8):
                    event = ws.receive_json()
                    if event["type"] == "transcript.final":
                        assert event["text"].strip()
                        break
                    assert event["type"] in {"speech.start", "speech.end", "metrics.turn"}, event
                else:
                    raise AssertionError("No accepted transcript")
            print("PASS: actual filtered WebSocket rejects the other voice before ASR and transcribes the enrolled voice")
            assert not client.delete(base, headers=headers).json()["enrolled"]
            assert client.post(base + "/verify", headers=headers,
                               files={"file": ("test.aiff", audio[3], "audio/aiff")}).status_code == 409
            print("PASS: template deletion revoked matching in the isolated database")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path, help="Absolute path to the local CAM++ ONNX model")
    args = parser.parse_args()
    signal.alarm(160)
    main_test(args.model.resolve())
