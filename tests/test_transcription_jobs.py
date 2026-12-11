import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.store import Store, digest
from studio_voice.transcription_jobs import Queue, ROUTE, timed_chunk, subtitle_file
from test_voiceprint import AESGCM, Configured

ADMIN = {"Cookie": "studio_session=job-fixture-session", "Origin": "http://testserver"}


def audio(seconds=1, level=1024):
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(level.to_bytes(2, "little", signed=True) * (16000 * seconds))
    return output.getvalue()


class Engine:
    def __init__(self):
        self.turns = 0
        self.entered = Event()
        self.wait = None
        self.fail_once = False

    def transcribe_samples(self, pcm, language, temperature):
        self.turns += 1
        self.entered.set()
        if self.wait:
            self.wait.wait(4)
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("synthetic interruption")
        return "fixture " + language


@unittest.skipUnless(AESGCM, 'Tests use the local encrypted speaker fixture')
class TranscriptionJobsTest(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.env = patch.dict(os.environ, {"STUDIO_DATA": self.folder.name, "STUDIO_ORIGIN": "http://testserver"})
        self.env.start()
        self.addCleanup(self.env.stop)
        for name, value in [("load_engines", lambda: self.engine), ("SpeakerService", Configured)]:
            fixture = patch.object(main, name, value)
            fixture.start()
            self.addCleanup(fixture.stop)
        self.store = Store(Path(self.folder.name))
        with self.store.connect() as db:
            db.execute("INSERT INTO sessions VALUES (?,?)", (digest("job-fixture-session"), time.time() + 600))
            db.executemany("INSERT INTO keys VALUES (?,?,?)", [
                ("job-key-a", "Application A", digest("job-fixture-a")),
                ("job-key-b", "Application B", digest("job-fixture-b")),
            ])
        self.auth = {"Authorization": "Bearer job-fixture-a"}
        self.other = {"Authorization": "Bearer job-fixture-b"}
        main.limits.clear()
        self.addCleanup(main.limits.clear)

    def submit(self, client, key, contents=None):
        return client.post(ROUTE, headers={**self.auth, "Idempotency-Key": key}, data={"language": "en"},
                           files={"file": ("synthetic.wav", audio() if contents is None else contents, "audio/wav")})

    def wait(self, client, identifier, status):
        for _ in range(40):
            response = client.get(ROUTE + "/" + identifier, headers=self.auth)
            self.assertEqual(response.status_code, 200, response.text)
            row = response.json()
            if row["status"] == status:
                return row
            time.sleep(.12)
        self.fail(f"expected {status}, got {row}")

    def test_same_key_replays_and_result_is_private_audio_removed(self):
        with TestClient(main.app) as client:
            first = self.submit(client, "test-unique", audio(32))
            self.assertEqual(first.status_code, 202, first.text)
            self.assertEqual(first.headers["cache-control"], "no-store")
            identifier = first.json()["id"]
            replay = self.submit(client, "test-unique", audio(32))
            self.assertEqual(replay.json()["id"], identifier)
            conflict = self.submit(client, "test-unique", audio(1, 1800))
            self.assertEqual((conflict.status_code, conflict.json()["error"]["message"]), (409, "job_key_conflict"))
            self.assertEqual(client.get(f"{ROUTE}/{identifier}", headers=self.other).status_code, 404)
            self.assertEqual(client.get(ROUTE, headers=self.other).json(), {"jobs": []})
            complete = self.wait(client, identifier, "completed")
            self.assertEqual((complete["done"], complete["total"]), (2, 2))
            result = client.get(f"{ROUTE}/{identifier}/result", headers=self.auth).json()
            self.assertEqual(result["text"], "fixture en\nfixture en")
            self.assertEqual(result["segments"][0]["end"], result["segments"][1]["start"])
            self.assertEqual(result["segments"][-1]["end"], 32.0)
            self.assertEqual(client.get(f"{ROUTE}/{identifier}/result", headers=self.other).status_code, 404)
            self.assertEqual(result["subtitle_timing"], "chunk")
            self.assertEqual(result["cues"], result["segments"])
            srt = client.get(f"{ROUTE}/{identifier}/result?format=srt", headers=self.auth)
            self.assertIn("1\n00:00:00,000 --> ", srt.text)
            self.assertTrue(srt.headers["content-disposition"].endswith('studio-transcription.srt"'))
            vtt = client.get(f"{ROUTE}/{identifier}/result?format=vtt", headers=self.auth)
            self.assertTrue(vtt.text.startswith("WEBVTT\n\n"))
            self.assertEqual(client.get(f"{ROUTE}/{identifier}/result?format=vtt", headers=self.other).status_code, 404)

            self.assertFalse(Queue(self.store).path(identifier).exists())
            self.assertEqual(self.engine.turns, 2)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 0)

    def test_running_and_queued_cancellation_drops_sources_and_no_late_result(self):
        self.engine.wait = Event()
        with TestClient(main.app) as client:
            blocker = self.submit(client, "blocker").json()["id"]
            self.assertTrue(self.engine.entered.wait(3))
            queued = self.submit(client, "queued").json()["id"]
            running_result = client.post(f"{ROUTE}/{blocker}/cancel", headers=self.auth)
            queued_result = client.post(f"{ROUTE}/{queued}/cancel", headers=self.auth)
            self.assertEqual(running_result.json()["status"], "cancelling")
            self.assertEqual(queued_result.json()["status"], "cancelled")
            self.engine.wait.set()
            self.wait(client, blocker, "cancelled")
            for identifier in (blocker, queued):
                self.assertEqual(client.get(f"{ROUTE}/{identifier}/result", headers=self.auth).status_code, 409)
                self.assertFalse(Queue(self.store).path(identifier).exists())
            self.assertEqual(self.engine.turns, 1)

    def test_failed_job_can_retry_and_privacy_controls_purge_all_job_data(self):
        self.engine.fail_once = True
        with TestClient(main.app) as client:
            identifier = self.submit(client, "retry").json()["id"]
            failure = self.wait(client, identifier, "failed")
            self.assertTrue(failure["retryable"])
            self.assertTrue(Queue(self.store).path(identifier).exists())
            self.assertEqual(client.post(f"{ROUTE}/{identifier}/retry", headers=self.auth).status_code, 202)
            self.wait(client, identifier, "completed")
            invalid = self.submit(client, "broken", b"not audio").json()["id"]
            self.assertFalse(self.wait(client, invalid, "failed")["retryable"])
            self.assertEqual(client.patch("/api/settings", headers=ADMIN, json={"save_user_audio": False}).status_code, 200)
            self.assertEqual(self.submit(client, "blocked").status_code, 403)
            self.assertEqual(client.get(ROUTE, headers=self.auth).status_code, 403)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM transcription_jobs").fetchone()[0], 0)
            self.assertFalse(list(Queue(self.store).folder.glob("*.bin")))

    def test_recovers_existing_running_job_from_saved_checkpoint(self):
        queue = Queue(self.store)
        prior = queue.submit("job-key-a", audio(32), "en", "synthetic.wav", "recover")
        identifier = prior["id"]
        self.assertEqual(queue.claim()["id"], identifier)
        queue.checkpoint(identifier, [{"start": 0, "end": 28.0, "text": "checkpoint"}], 2)
        with TestClient(main.app) as client:
            complete = self.wait(client, identifier, "completed")
            self.assertEqual(complete["done"], 2)
            payload = client.get(f"{ROUTE}/{identifier}/result", headers=self.auth).json()
            self.assertEqual(payload["text"], "checkpoint\nfixture en")
            self.assertEqual(self.engine.turns, 1)


class SubtitleTimingTest(unittest.TestCase):
    def test_model_cues_clipped_and_offset_without_dropping_text(self):
        class Timed:
            def transcribe_timed(self, _values, _language):
                return "First <line>. Second.", [
                    {"start": -.01, "end": 1.2, "text": "First <line>."},
                    {"start": 1.5, "end": 35, "text": " Second."},
                    {"start": float("nan"), "end": 2, "text": "ignored"},
                ]

        row = timed_chunk(Timed(), None, "en", 30*16000, 60*16000)
        self.assertEqual([(entry["start"], entry["end"]) for entry in row["cues"]], [(30, 31.2), (31.5, 60)])
        srt = subtitle_file(row["cues"], "srt")
        self.assertIn("00:00:30,000 --> 00:00:31,200", srt)
        self.assertIn("First &lt;line&gt;.", srt)

    def test_invalid_model_timing_keeps_a_coarse_span_instead_of_losing_text(self):
        class Timed:
            def transcribe_timed(self, _values, _language):
                return "first second", [{"start": 0, "end": 1, "text": "first"}]
        row = timed_chunk(Timed(), None, "en", 0, 48000)
        self.assertEqual(row, {"start": 0, "end": 3, "text": "first second", "cues": []})
