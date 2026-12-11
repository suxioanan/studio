"""Voiceprint storage, authorization, and HTTP contracts; no private recordings."""
import asyncio
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.engines import Engines
from studio_voice.speaker import SpeakerService, VoiceprintError
from studio_voice.store import Store, digest

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None


def sample(value, seconds=2.5):
    return np.full(int(seconds * 16000), value, dtype="<f4").tobytes()


def decode(raw, *, max_seconds=120):
    data = np.frombuffer(raw, dtype="<f4")
    if data.size > max_seconds * 16000:
        raise ValueError()
    return data


def detect(data):
    return [] if not np.any(data) else [{"start": 0, "end": data.size / 16000}]


def embed(data):
    return [1, 0] if data.mean() > 0 else [0, 1]


class Configured(SpeakerService):
    def __init__(self, store):
        super().__init__(store, embed=embed, decode=decode, detect=detect,
                         cipher=AESGCM(b"X" * 32), model_id="test-embed-only")

    def configure(self, path):
        pass


@unittest.skipUnless(AESGCM, "Install the optional speaker extra for encrypted endpoint tests")
class VoiceprintTest(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.store = Store(Path(home.name))
        self.service = Configured(self.store)
        self.addCleanup(self.service.close)
        with self.store.connect() as db:
            db.execute("INSERT INTO keys VALUES ('key-a','A',?)", (digest("secret-a"),))
            db.execute("INSERT INTO keys VALUES ('key-b','B',?)", (digest("secret-b"),))

    def test_enroll_verify_and_delete_no_raw_or_oracle_score(self):
        self.assertEqual(self.service.status("key-a"), {"available": True, "enrolled": False})
        clips = [sample(a) for a in (.07, .08, .09)]
        self.assertTrue(self.service.enroll("key-a", clips)["enrolled"])
        row = self.store.voiceprint("key-a")
        self.assertEqual(row["model"], "test-embed-only")
        self.assertNotIn(np.array([1, 0], dtype="<f4").tobytes(), row["sealed"])
        self.assertEqual(self.service.verify("key-a", sample(.12)), {"status": "match"})
        self.assertEqual(self.service.verify("key-a", sample(-.12)), {"status": "no_match"})
        self.assertEqual(self.service.verify("key-a", sample(.12, .7)), {"status": "too_short"})
        self.assertEqual(self.service.verify("key-a", sample(0)), {"status": "too_short"})
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history").fetchone()[0], 0)
        self.assertFalse(self.service.delete("key-a")["enrolled"])
        self.assertIsNone(self.store.voiceprint("key-a")["sealed"])

    def test_templates_bound_to_owner_and_model(self):
        self.service.enroll("key-a", [sample(a) for a in (.07, .08, .09)])
        with self.assertRaisesRegex(VoiceprintError, "not_enrolled"):
            self.service.verify("key-b", sample(.1))
        row = self.store.voiceprint("key-a")
        self.assertTrue(self.store.write_voiceprint("key-b", row["model"], row["sealed"], None))
        with self.assertRaisesRegex(VoiceprintError, "unavailable"):
            self.service.verify("key-b", sample(.1))
        self.service.model_id = "different-model"
        with self.assertRaisesRegex(VoiceprintError, "not_enrolled"):
            self.service.verify("key-a", sample(.1))

    def test_webm_within_limit_and_exact_rejection_sample(self):
        def webm(seconds):
            return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                                   f"sine=frequency=355:duration={seconds}", "-c:a", "libopus",
                                   "-f", "webm", "pipe:1"], capture_output=True, check=True, timeout=10).stdout
        self.service.decode = Engines.decode
        short = webm(3)
        self.assertEqual(len(self.service._decode(short)), 48000)
        self.assertEqual(len(self.service._decode(webm(20))), 320000)
        with self.assertRaisesRegex(VoiceprintError, "invalid_audio"):
            self.service.verify_pcm("key-a", bytes(13 * 16000 * 2))
        for bad, reason in ((webm(21), "too_long"), (b"not an audio file", "invalid_audio")):
            with self.assertRaises(VoiceprintError) as rejection:
                self.service.enroll("key-a", [short, bad, short])
            self.assertEqual(rejection.exception.sample_index, 2)
            self.assertEqual(rejection.exception.reason, reason)

    def test_duplicate_and_inconsistent_samples_leave_no_template(self):
        with self.assertRaisesRegex(VoiceprintError, "duplicate_samples"):
            self.service.enroll("key-a", [sample(.1)] * 3)
        with self.assertRaisesRegex(VoiceprintError, "inconsistent_samples"):
            self.service.enroll("key-a", [sample(.08), sample(.09), sample(-.1)])
        self.assertFalse(self.service.status("key-a")["enrolled"])

    def test_delete_during_matching_invalidates_inflight_result(self):
        self.service.enroll("key-a", [sample(a) for a in (.07, .08, .09)])
        active, release = Event(), Event()
        result = []
        def pause(data):
            active.set()
            release.wait(2)
            return embed(data)
        def verify():
            try:
                result.append(self.service.verify("key-a", sample(.10)))
            except VoiceprintError as error:
                result.append(error.reason)
        self.service.embed = pause
        job = Thread(target=verify)
        job.start()
        try:
            self.assertTrue(active.wait(2))
            self.service.delete("key-a")
        finally:
            release.set()
            job.join(3)
        self.assertEqual(result, ["not_enrolled"])

    def test_revoke_prevents_stale_enrollment(self):
        self.service.enroll("key-a", [sample(a) for a in (.07, .08, .09)])
        revision = self.store.voiceprint("key-a")["revision"]
        self.store.revoke_key("key-a")
        self.assertIsNone(self.store.voiceprint("key-a"))
        self.assertFalse(self.store.write_voiceprint("key-a", "test", b"stale", revision))
        self.assertFalse(self.store.write_voiceprint("key-a", "test", b"stale", None))

    def test_verification_limit_does_not_free_running_slot_after_cancel(self):
        async def case():
            active, release = Event(), Event()
            def wait():
                active.set()
                release.wait(3)
            first = asyncio.create_task(self.service.run_plan(wait))
            try:
                self.assertTrue(await asyncio.to_thread(active.wait, 1))
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                with self.assertRaisesRegex(VoiceprintError, "busy"):
                    await self.service.run_plan(lambda: None)
            finally:
                release.set()
        asyncio.run(case())


class FakeAsr:
    def transcribe_samples(self, samples, language, temperature):
        return f"{language}: local text"


@unittest.skipUnless(AESGCM, "Install the optional speaker extra for encrypted endpoint tests")
class SpeakerHttpTest(unittest.TestCase):
    def test_three_endpoints_and_file_labels_on_actual_fastapi_routes(self):
        with TemporaryDirectory() as home, patch.dict(os.environ, {"STUDIO_DATA": home}), \
                patch.object(main, "load_engines", return_value=FakeAsr()), \
                patch.object(main, "SpeakerService", Configured), TestClient(main.app) as client:
            with main.app.state.store.connect() as db:
                db.execute("INSERT INTO keys VALUES ('a','first',?)", (digest("secret-http-a"),))
                db.execute("INSERT INTO keys VALUES ('b','second',?)", (digest("secret-http-b"),))
            headers = {"Authorization": "Bearer secret-http-a"}
            alternate = {"Authorization": "Bearer secret-http-b"}
            base = "/v1/audio/voiceprint"
            clips = [("samples", ("clip.wav", sample(a), "audio/wav")) for a in (.07, .08, .09)]
            self.assertEqual(client.get(base).status_code, 401)
            self.assertEqual(client.post(base + "/enroll", files=clips, headers=headers).status_code, 400)
            rejected = client.post(base + "/enroll", files=[clips[0], clips[0], clips[2]],
                                   data={"consent": "true"}, headers=headers)
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(rejected.json()["error"]["sample_index"], 2)
            enrolled = client.post(base + "/enroll", files=clips, data={"consent": "true"}, headers=headers)
            self.assertEqual(enrolled.status_code, 200, enrolled.text)
            self.assertEqual(client.get(base, headers=alternate).json(), {"available": True, "enrolled": False})
            file = {"file": ("verify.wav", sample(.1, 4), "audio/wav")}
            self.assertEqual(client.post(base + "/verify", files=file, headers=headers).json(), {"status": "match"})
            for _ in range(100):
                if client.get("/ready").is_success:
                    break
                time.sleep(.01)
            diar = client.post("/v1/audio/diarizations", files=file, data={"language": "en"}, headers=alternate)
            self.assertEqual(diar.status_code, 200, diar.text)
            self.assertEqual(diar.json()["segments"], [{"speaker": "speaker_1", "start": 0.0, "end": 4.0, "text": "en: local text"}])
            self.assertFalse(client.delete(base, headers=headers).json()["enrolled"])
            self.assertEqual(client.post(base + "/verify", files=file, headers=headers).status_code, 409)
            with main.app.state.store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM history").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
