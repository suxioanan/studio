import hashlib
import io
import tempfile
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient
import numpy as np

from studio_voice import main
from studio_voice.store import digest
from studio_voice.speaker import VoiceprintError
from studio_voice.voice_replicas import FILENAME, MAX_UPLOAD, MAX_OUTPUT_TOKENS, ROUTE, ReplicaEngine, labeled_wav
from test_voiceprint import AESGCM


LOCAL = {"Cookie": "studio_session=replica-fixture-session", "Origin": "http://127.0.0.1"}


def sample(seconds=5, active=True, channels=1):
    wave_out = io.BytesIO()
    samples = 24000 * seconds
    value = np.sin(np.arange(samples) * 2 * np.pi * 220 / 24000) * 2500 if active else np.zeros(samples)
    with wave.open(wave_out, "wb") as output:
        output.setparams((channels, 2, 24000, 0, "NONE", "not compressed"))
        output.writeframes(np.repeat(value, channels).astype("<i2").tobytes())
    return wave_out.getvalue()


class Engine:
    available = True

    def __init__(self):
        self.calls = []
        self.entered = Event()
        self.delay = None

    def synthesize(self, pcm, transcript, text, language):
        self.calls.append((len(pcm), transcript, text, language))
        self.entered.set()
        if self.delay:
            self.delay.wait(4)
        return labeled_wav(np.zeros(24000, dtype=np.float32))


@unittest.skipUnless(AESGCM, "Test needs the installed encrypted reference extra")
class ReplicaHttpTest(unittest.TestCase):
    def setUp(self):
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(TemporaryDirectory()))
        self.engine = Engine()
        stack.enter_context(patch.dict(os.environ, {"STUDIO_DATA": str(self.home), "STUDIO_ORIGIN": "http://127.0.0.1"}))
        stack.enter_context(patch.object(main, "ReplicaEngine", return_value=self.engine))
        stack.enter_context(patch.object(main, "load_engines", return_value=object()))
        self.client = stack.enter_context(TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 45600)))
        self.store = main.app.state.store
        with self.store.connect() as db:
            db.execute("INSERT INTO sessions VALUES (?,?)", (digest("replica-fixture-session"), time.time() + 600))
        main.limits.clear()
        self.addCleanup(main.limits.clear)

    def enroll(self, consent=True, raw=None, kind="authorized"):
        return self.client.post(ROUTE, headers=LOCAL, data={
            "name": "fixture voice", "transcript": "this is the confidential reference transcript",
            "consent": str(consent).lower(), "consent_kind": kind,
        }, files={"file": ("reference.wav", sample() if raw is None else raw, "audio/wav")})

    def preview(self, identifier):
        return self.client.post(f"{ROUTE}/{identifier}/speech", headers=LOCAL, json={"text": "test preview", "language": "english"})

    def test_private_reference_and_wav_then_revoke(self):
        self.assertEqual(self.client.get(ROUTE).status_code, 401)
        mixed = {**LOCAL, "Authorization": "Bearer no-console-upgrade"}
        self.assertEqual(self.client.get(ROUTE, headers=mixed).status_code, 401)
        self.assertEqual(self.client.get(ROUTE, headers={**LOCAL, "Host": "studio.example.invalid"}).status_code, 403)
        self.assertEqual(self.enroll(consent=False).status_code, 400)
        self.assertEqual(self.enroll(raw=sample(2)).json()["error"]["message"], "replica_reference_duration")
        self.assertEqual(self.enroll(raw=sample(active=False)).json()["error"]["message"], "replica_reference_quiet")
        enrolled = self.enroll()
        self.assertEqual(enrolled.status_code, 201, enrolled.text)
        self.assertEqual(enrolled.headers["cache-control"], "no-store")
        profile = enrolled.json()
        identifier = profile["id"]
        status = self.client.get(ROUTE, headers=LOCAL)
        self.assertEqual(status.json()["voices"], [profile])
        self.assertNotIn("confidential", status.text)
        with self.store.connect() as db:
            encrypted = db.execute("SELECT sealed FROM voice_replicas WHERE id=?", (identifier,)).fetchone()[0]
            self.assertNotIn(b"confidential", encrypted)
            self.assertNotIn(sample()[1000:1100], encrypted)
        self.assertEqual((self.home / "voice-replica.key").stat().st_mode & 0o777, 0o600)
        response = self.preview(identifier)
        self.assertEqual(response.status_code, 200, response.text if not response.is_success else "")
        self.assertEqual(response.headers["x-studio-synthetic"], "voice-replica")
        self.assertIn(FILENAME, response.headers["content-disposition"])
        self.assertIn(b"synthetic replica", response.content)
        with wave.open(io.BytesIO(response.content)) as generated:
            self.assertEqual(generated.getframerate(), 24000)
        self.assertEqual(self.engine.calls[0][1:], ("this is the confidential reference transcript", "test preview", "english"))
        self.assertEqual(self.client.delete(f"{ROUTE}/{identifier}", headers=LOCAL).status_code, 204)
        self.assertEqual(self.preview(identifier).status_code, 404)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM voice_replicas").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 0)

    def test_revoke_during_generation_prevents_return(self):
        identifier = self.enroll(kind="self").json()["id"]
        self.engine.delay = Event()
        result = []
        thread = Thread(target=lambda: result.append(self.preview(identifier)))
        thread.start()
        try:
            self.assertTrue(self.engine.entered.wait(3))
            self.assertEqual(self.client.delete(f"{ROUTE}/{identifier}", headers=LOCAL).status_code, 204)
        finally:
            self.engine.delay.set()
            thread.join(6)
        self.assertEqual(result[0].status_code, 409)
        self.assertEqual(result[0].json()["error"]["message"], "replica_revoked_during_generation")

    def test_disabled_audio_storage_disallows_new_replica(self):
        with self.store.connect() as db:
            db.execute("UPDATE settings SET value=0 WHERE name='save_user_audio'")
        self.assertFalse(self.client.get(ROUTE, headers=LOCAL).json()["can_store_reference"])
        self.assertEqual(self.enroll().status_code, 403)
        self.assertFalse((self.home / "voice-replica.key").exists())

    def test_large_reference_never_rolls_over_to_disk(self):
        raw = sample(seconds=12, channels=2)
        self.assertGreater(len(raw), 1024 * 1024)
        with patch.object(tempfile.SpooledTemporaryFile, "rollover", side_effect=AssertionError("plaintext rollover")):
            self.assertEqual(self.enroll(raw=raw).status_code, 201)

    def test_actual_byte_cap_and_authorization_precede_parse(self):
        fields = {"name": "large", "transcript": "fixture", "consent": "true", "consent_kind": "self"}
        data = b"x" * (MAX_UPLOAD + 1)
        with patch.object(tempfile.SpooledTemporaryFile, "rollover", side_effect=AssertionError("plaintext rollover")):
            too_big = self.client.post(ROUTE, headers=LOCAL, data=fields, files={"file": ("large.wav", data)})
            self.assertEqual(too_big.status_code, 413, too_big.text)
            understated = self.client.post(ROUTE, headers={**LOCAL, "Content-Length": "60"}, data=fields,
                                           files={"file": ("large.wav", data + b"x" * 70000)})
            self.assertEqual(understated.status_code, 413, understated.text)
            self.assertEqual(understated.json()["error"]["message"], "replica_upload_too_large")
        with patch("studio_voice.main.read_replica_upload", side_effect=AssertionError("parsed before authentication")):
            self.assertEqual(self.client.post(ROUTE, data=fields, files={"file": ("sample.wav", sample())}).status_code, 401)

    def test_http_returns_no_wav_for_limited_output(self):
        identifier = self.enroll().json()["id"]
        with patch.object(self.engine, "synthesize", side_effect=VoiceprintError(422, "replica_output_limit")):
            result = self.preview(identifier)
        self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(result.json()["error"]["message"], "replica_output_limit")
        self.assertNotIn("x-studio-synthetic", result.headers)


class ReplicaEngineReviewTests(unittest.TestCase):
    def test_missing_empty_and_same_size_corruption_fail(self):
        with TemporaryDirectory() as home:
            path = Path(home)
            contents = {"config.json": b"config", "tokenizer.json": b"words"}
            engine = ReplicaEngine(path, True, {name: (len(value), hashlib.sha256(value).hexdigest())
                                                for name, value in contents.items()})
            self.assertFalse(engine.available)
            for name in contents:
                (path / name).touch()
            self.assertFalse(engine.available)
            for name, value in contents.items():
                (path / name).write_bytes(value)
            self.assertTrue(engine.available)
            corrupted = path / "tokenizer.json"
            timestamp = corrupted.stat()
            corrupted.write_bytes(b"wrong")
            os.utime(corrupted, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
            self.assertFalse(engine.available)
            corrupted.write_bytes(contents[corrupted.name])
            self.assertTrue(engine.available)

    def test_token_limit_rejects_partial_audio_but_finished_audio_is_labeled(self):
        import sys
        from types import ModuleType, SimpleNamespace

        mlx = ModuleType("mlx")
        core = ModuleType("mlx.core")
        core.array = lambda value: value
        mlx.core = core
        utility = ModuleType("mlx_audio.tts.utils")
        tokens = [MAX_OUTPUT_TOKENS]
        model = SimpleNamespace(config=SimpleNamespace(tts_model_type="base"),
            speech_tokenizer=SimpleNamespace(has_encoder=True), sample_rate=24000,
            generate=lambda **_: [SimpleNamespace(token_count=tokens[0], sample_rate=24000,
                                                  audio=np.zeros(24000, dtype=np.float32))])
        utility.load_model = lambda _: model
        with TemporaryDirectory() as home, patch.dict(sys.modules, {"mlx": mlx, "mlx.core": core,
                                                                    "mlx_audio.tts.utils": utility}):
            path = Path(home)
            (path / "config.json").write_bytes(b"ok")
            engine = ReplicaEngine(path, True, {"config.json": (2, hashlib.sha256(b"ok").hexdigest())})
            with self.assertRaises(VoiceprintError) as result:
                engine.synthesize(sample(), "test", "preview", "english")
            self.assertEqual(result.exception.reason, "replica_output_limit")
            tokens[0] = 20
            self.assertIn(b"synthetic replica", engine.synthesize(sample(), "test", "preview", "english"))
