from datetime import datetime, timedelta, timezone
from base64 import b64decode
import os
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import numpy as np

from studio_voice import main
from studio_voice.store import digest
from studio_voice.voice_commands import match_command, MAX_COMMAND_BYTES, prepare_command_audio, local_clock_answer
from studio_voice.speaker import VoiceprintError


class VoiceCommandParserTest(unittest.TestCase):
    def test_allowlisted_single_commands(self):
        for phrase, result in {
            "暂停配音。": {"action": "pause_narration"},
            "请帮我暂停长文配音队列！": {"action": "pause_narration"},
            "播放第二段。": {"action": "play_segment", "index": 2},
            "请试听第２５段。": {"action": "play_segment", "index": 25},
            "听第一百零一段": {"action": "play_segment", "index": 101},
            "请播放第一千九百九十九段！": {"action": "play_segment", "index": 1999},
            "查一下最近的转录任务。": {"action": "transcription_progress"},
            "查询转路进度": {"action": "transcription_progress"},
            "今天是幾月幾號？": {"action": "local_date"},
            "现在几点了？": {"action": "local_time"},
            "今天周几": {"action": "local_weekday"},
        }.items():
            self.assertEqual(match_command(phrase), result)

    def test_negations_ambiguity_and_multi_commands_are_rejected(self):
        for phrase in ("不要暂停配音", "我刚刚说了暂停配音", "暂停配音。播放第二段",
                       "播放第1十段", "播放第二十百段", "播放第2001段", "播放第0段",
                       "请撤销密钥", "不要查询转路进度", "查询转录进度，再播放第二段", "请不要播放第二段", "播放",
                       "暂停配音，然后关闭服务器", "暂停配音；", "不是问今天几号", "今天星期几，播放第二段",
                       "纽约现在几点", "今天星期几今天天气怎么样", "查询系统密码"):
            self.assertIsNone(match_command(phrase), phrase)


    def test_calendar_uses_local_day_and_formats_time(self):
        utc = datetime(2026, 12, 12, 16, tzinfo=timezone.utc)
        local = utc.astimezone(timezone(timedelta(hours=8)))
        self.assertEqual(local_clock_answer("local_date", local), "今天是2026年12月13日。")
        self.assertEqual(local_clock_answer("local_weekday", local), "今天是星期日。")
        self.assertEqual(local_clock_answer("local_time", local), "现在是0点整。")
        self.assertEqual(local_clock_answer("local_time", local.replace(hour=21, minute=5)), "现在是21点05分。")
        self.assertIsNone(local_clock_answer("weather", local))


class QuietMicrophoneTest(unittest.TestCase):
    def test_short_quiet_burst_amid_silence_reaches_recognizer(self):
        old_input = np.zeros(8*16000, np.float32)
        old_input[16000:24000] = np.sin(np.arange(8000, dtype=np.float32)/8)*.003
        self.assertLess(np.sqrt(np.mean(old_input**2)), .004)
        adjusted = prepare_command_audio(old_input, None)
        self.assertGreater(float(np.max(adjusted)), .03)

    def test_silence_and_spikes_are_still_rejected(self):
        noisy = np.zeros(32000, np.float32)
        noisy[1200] = .35
        for samples in (np.zeros(32000, np.float32), noisy):
            with self.assertRaises(VoiceprintError) as outcome:
                prepare_command_audio(samples, None)
            self.assertEqual(outcome.exception.reason, "voice_command_too_quiet")


class VoiceCommandHttpTest(unittest.TestCase):
    def test_local_session_and_final_in_memory_recognition_without_history(self):
        wav = b"RIFF" + bytes(4) + b"WAVE" + bytes(50)

        class SyntheticEngine:
            phrase = "请播放第二段。"
            renderer_fails = False
            rendered = None
            def decode(self, raw, *, max_seconds):
                if max_seconds != 8:
                    raise AssertionError("missing cap")
                return np.full(4800, 0.1, dtype=np.float32)

            def transcribe_samples(self, pcm, language, temperature):
                return self.phrase

            def synthesize(self, text, voice, language, speed):
                assert (voice, language, speed) == ("zf_xiaobei", "z", 1.0)
                self.rendered = text
                if self.renderer_fails:
                    raise ValueError("fixture synthesis failure")
                return wav

        engine = SyntheticEngine()

        with TemporaryDirectory() as temp, patch.dict(os.environ, {"STUDIO_DATA": temp, "STUDIO_ORIGIN": "http://127.0.0.1"}), \
                patch.object(main, "load_engines", return_value=engine), \
                TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 45550)) as c:
            main.limits.clear()
            self.addCleanup(main.limits.clear)
            path = "/api/voice-command/transcribe"
            with main.app.state.store.connect() as db:
                db.execute("INSERT INTO sessions VALUES (?,?)", (digest("synthetic-voice-command"), time.time()+300))
            h = {"Origin":"http://127.0.0.1", "Cookie":"studio_session=synthetic-voice-command",
                 "Content-Type":"application/octet-stream"}
            for _ in range(20):
                if c.get("/ready").is_success:
                    break
                time.sleep(.10)
            self.assertEqual(c.post(path, content=b"synthetic", headers={"Content-Type":h["Content-Type"]}).status_code, 401)
            self.assertEqual(c.post(path, content=b"synthetic", headers={**h,"Host":"example.invalid"}).status_code, 403)
            self.assertEqual(c.post(path, content=b"synthetic", headers={**h,"Authorization":"Bearer test"}).status_code, 401)
            self.assertEqual(c.post(path, content=b"synthetic", headers={**h,"Origin":"http://localhost:9999"}).status_code, 403)
            self.assertEqual(c.post(path, content=b"", headers=h).status_code, 400)
            # Streaming body is bounded independently of the claimed Content-Length.
            large = c.post(path, content=(bytes(1024*1024) for _ in range(4)), headers=h)
            self.assertEqual(large.status_code, 413)
            parsed = c.post(path, content=b"synthetic", headers=h)
            self.assertEqual(parsed.status_code, 200, parsed.text)
            self.assertEqual(parsed.headers["cache-control"], "no-store")
            self.assertEqual(parsed.json()["command"], {"action":"play_segment","index":2})
            self.assertNotIn("answer", parsed.json())
            self.assertIsNone(engine.rendered)
            engine.phrase = "现在几点"
            clock = c.post(path, content=b"synthetic", headers=h)
            self.assertEqual(clock.status_code, 200)
            payload = clock.json()
            self.assertEqual(payload["command"], {"action": "local_time"})
            self.assertRegex(payload["answer"], r"^现在是[0-9]+点([0-9]{2}分|整)。$")
            self.assertEqual(payload["answer"], engine.rendered)
            self.assertEqual(b64decode(payload["announcement_wav"]), wav)
            engine.renderer_fails = True
            text_only = c.post(path, content=b"synthetic", headers=h)
            self.assertEqual(text_only.status_code, 200)
            self.assertIn("answer", text_only.json())
            self.assertNotIn("announcement_wav", text_only.json())
            with main.app.state.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 0)
