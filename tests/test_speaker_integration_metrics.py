"""Verify privacy-scoped metrics via the real identify and admin FastAPI routes."""
from collections import defaultdict, deque
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.speaker_api_metrics import IdentifyAPIMetrics
from studio_voice.store import Store, digest


class MinuteAggregationTest(unittest.TestCase):
    def test_bounded_time_window(self):
        now = [0.]
        metrics = IdentifyAPIMetrics(clock=lambda: now[0])
        self.assertIsNone(metrics.snapshot()["failure_rate"])
        for minute in range(65):
            now[0] = float(minute * 60)
            metrics.record(403 if minute < 5 else 200)
        self.assertEqual(metrics.snapshot()["requests"], 60)
        self.assertEqual(metrics.snapshot()["http_failures"], 0)
        now[0] += 3600
        self.assertEqual(metrics.snapshot()["requests"], 0)
        self.assertIsNone(metrics.snapshot()["failure_rate"])


class FixtureSpeaker:
    async def run(self, operation, *args):
        return operation(*args)


class FixtureGallery:
    speaker = FixtureSpeaker()

    def check_identify(self, owner):
        if owner == "test-unscoped":
            raise main.VoiceprintError(403, "speaker_scope_required")

    def list(self, owner):
        return {"available": True, "profiles": []}

    def identify(self, owner, raw, identifier, username, diagnostics):
        assert not diagnostics
        if username == "secret-unknown-local-fixture":
            raise main.VoiceprintError(404, "speaker_not_found")
        if raw == b"short-fixture":
            return {"status": "too_short"}
        return {"status": "no_match"}


class ThirdPartyIdentifyMetricsTest(unittest.TestCase):
    def test_aggregate_includes_bearer_only_and_reuses_actor_limit(self):
        origin = "http://testserver"
        admin = {"Cookie": "studio_session=gallery-test-admin", "Origin": origin}
        keys = {
            "test-identified": "gallery-test-private-identified-token",
            "test-unscoped": "gallery-test-private-unscoped-token",
        }
        bearer = lambda token: {"Authorization": f"Bearer {token}"}
        url = "/v1/audio/speaker-profiles/identify"
        metrics = "/api/speaker-identify/metrics"

        with TemporaryDirectory() as directory:
            db = Store(Path(directory))
            with db.connect() as conn:
                conn.execute("INSERT INTO sessions(hash,expires) VALUES (?,?)",
                             (digest("gallery-test-admin"), time.time() + 30))
                conn.executemany("INSERT INTO keys VALUES (?, ?, ?)",
                                 [(key, "gallery-test-private-key-name", digest(value)) for key, value in keys.items()])
                conn.execute("INSERT INTO speaker_key_access VALUES ('test-identified', 'identify')")
            with patch.object(main.app.state, "store", db, create=True), \
                patch.object(main.app.state, "profiles", FixtureGallery(), create=True), \
                patch.object(main.app.state, "speaker_identify_metrics", IdentifyAPIMetrics()), \
                patch.object(main, "limits", defaultdict(deque)), \
                patch.dict(main.os.environ, {"STUDIO_ORIGIN": origin}):
                client = TestClient(main.app)
                identify = lambda headers, name="demo.fixture", data=b"fixture-audio": client.post(
                    url, headers=headers, data={"username": name}, files={"file": ("test.wav", data, "audio/wav")})
                reader = bearer(keys["test-identified"])
                self.assertEqual(identify(reader).json(), {"status": "no_match"})
                self.assertEqual(identify(reader, data=b"short-fixture").json(), {"status": "too_short"})
                self.assertEqual(identify(reader, "secret-unknown-local-fixture").status_code, 404)
                self.assertEqual(identify(bearer(keys["test-unscoped"])).status_code, 403)
                self.assertEqual(identify(bearer("gallery-test-invalid-token")).status_code, 401)
                self.assertEqual(identify(admin).status_code, 200)  # Not a Bearer call
                self.assertEqual(identify({}).status_code, 401)     # Not a Bearer call
                self.assertEqual(client.post(
                    url, headers={**reader, "Content-Length": str(999 * 1024 * 1024)},
                    content=b"not-read").status_code, 413)
                self.assertEqual(client.get(metrics, headers=reader).status_code, 401)

                # Fill the same authenticated key's real rolling quota via the list endpoint.
                for _ in range(main.ACTOR_RATE_LIMIT_REQUESTS - 3):
                    self.assertEqual(client.get("/v1/audio/speaker-profiles", headers=reader).status_code, 200)
                self.assertEqual(identify(reader).status_code, 429)
                response = client.get(metrics, headers=admin)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.json(), {
                    "window_seconds": 3600, "requests": 7, "http_failures": 5, "failure_rate": .7143,
                    "by_status": {"accepted": 2, "unauthorized": 1, "forbidden": 1, "not_found": 1,
                                  "throttled": 1, "server_error": 0, "other_error": 1},
                    "rate_limit": {"requests": 60, "window_seconds": 60, "shared_with_key": True},
                })
                for identifier in [*keys, *keys.values(), "secret-unknown-local-fixture", "fixture-audio"]:
                    self.assertNotIn(identifier, response.text)
