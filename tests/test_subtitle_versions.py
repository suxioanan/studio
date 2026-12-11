import time
import unittest

import test_speaker_profiles as fixture
from studio_voice.transcription_jobs import Queue

JOB = "d" * 32
ADMIN_PATH = "/api/transcription-jobs/" + JOB
PUBLIC_PATH = fixture.BASE.removesuffix("speaker-profiles") + "transcription-jobs/" + JOB + "/published-subtitle"
RAW = PUBLIC_PATH.removesuffix("published-subtitle") + "result"
CUES = [{"start": 1.2, "end": 2.3, "text": "first reviewed text", "speaker": "说话人 2"}]


class SubtitleVersionsTest(unittest.TestCase):
    def setUp(self):
        fixture.SpeakerProfileHttpTest.setUp(self)
        self.addCleanup(fixture.main.limits.clear)
        fixture.main.limits.clear()
        self.seed()

    def seed(self):
        with self.store.connect() as db:
            now = time.time()
            db.execute("""INSERT INTO transcription_jobs
                    (id,owner,request_key,signature,name,language,status,source_bytes,created_at,expires_at,done,total,segments)
                    VALUES (?,'admin','fixture','fixture','internal-audio.wav','zh','completed',0,?,?,1,1,?)""",
                       (JOB, now, now + 600, '[{"start":0,"end":2.3,"text":"raw transcript"}]'))

    def app(self, name, scope="none"):
        result = self.client.post("/api/integrations", headers=fixture.ADMIN, json={
            "name": name, "speaker_access": scope, "requests_per_minute": 120, "expires_in_days": 1,
        })
        self.assertEqual(result.status_code, 201, result.text)
        data = result.json()
        return data["application_id"], {"Authorization": "Bearer " + data["key"]}

    def save(self, cues, expected=None):
        return self.client.post(ADMIN_PATH + "/subtitle-versions", headers=fixture.ADMIN,
                                json={"base_version": expected, "cues": cues})

    def grant(self, app, version):
        return self.client.put(ADMIN_PATH + "/subtitle-publications/" + app, headers=fixture.ADMIN,
                               json={"version_id": version})

    def test_versions_conflict_restore_and_original_never_modified(self):
        one = self.save(CUES)
        self.assertEqual(one.status_code, 201, one.text)
        one = one.json()
        self.assertEqual(self.save(CUES, one["id"]).json()["id"], one["id"])
        two = self.save([{**CUES[0], "text": "second draft"}], one["id"]).json()
        denied = self.save(CUES, one["id"])
        self.assertEqual((denied.status_code, denied.json()["error"]["message"]), (409, "subtitle_version_changed"))
        restored = self.client.post(ADMIN_PATH + "/subtitle-versions/" + one["id"] + "/restore",
                                    headers=fixture.ADMIN, json={"base_version": two["id"]})
        self.assertEqual(restored.status_code, 201, restored.text)
        self.assertEqual(restored.json()["version"], 3)
        self.assertEqual(restored.json()["restored_from"], one["id"])
        self.assertEqual(restored.json()["cues"], CUES)
        raw = self.client.get(RAW, headers=fixture.ADMIN)
        self.assertEqual(raw.json()["text"], "raw transcript")
        self.assertEqual(self.save([{**CUES[0], "end": 0}], restored.json()["id"]).status_code, 422)

    def test_publication_is_explicit_per_app_immutable_until_republished_and_expired(self):
        recipient, bearer = self.app("intended")
        _, other = self.app("other")
        no_transfer, _ = self.app("only speaker", "identify")
        one = self.save(CUES).json()
        self.assertEqual(self.client.get(PUBLIC_PATH, headers=bearer).status_code, 404)
        self.assertEqual(self.client.get(ADMIN_PATH + "/subtitle-versions", headers=bearer).status_code, 401)
        self.assertEqual(self.grant(no_transfer, one["id"]).status_code, 404)
        self.assertEqual(self.grant(recipient, one["id"]).status_code, 200)
        self.assertEqual(self.client.get(PUBLIC_PATH, headers=other).status_code, 404)
        self.assertEqual(self.client.get(RAW, headers=bearer).status_code, 404)
        two = self.save([{**CUES[0], "text": "not published second version"}], one["id"]).json()
        response = self.client.get(PUBLIC_PATH, headers=bearer)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertEqual(response.json()["text"], "first reviewed text")
        rotation = self.client.post("/api/integrations/" + recipient + "/rotate", headers=fixture.ADMIN,
                                    json={"expires_in_days": 1, "grace_minutes": 15})
        self.assertEqual(rotation.status_code, 201, rotation.text)
        next_bearer = {"Authorization": "Bearer " + rotation.json()["key"]}
        self.assertEqual(self.client.get(PUBLIC_PATH, headers=next_bearer).json()["text"], "first reviewed text")

        self.assertNotIn("internal-audio", response.text)
        vtt = self.client.get(PUBLIC_PATH + "?format=vtt", headers=bearer)
        self.assertIn("说话人 2：first reviewed text", vtt.text)
        self.assertTrue(vtt.text.startswith("WEBVTT"))
        self.assertEqual(self.grant(recipient, two["id"]).status_code, 200)
        revoke = self.client.delete(ADMIN_PATH + "/subtitle-publications/" + recipient, headers=fixture.ADMIN)
        self.assertEqual(revoke.status_code, 204)
        self.assertEqual(self.client.get(PUBLIC_PATH, headers=bearer).status_code, 404)
        self.assertEqual(self.grant(recipient, two["id"]).status_code, 200)
        with self.store.connect() as db:
            db.execute("UPDATE transcription_jobs SET expires_at=? WHERE id=?", (time.time() - 1, JOB))
        self.assertEqual(self.client.get(PUBLIC_PATH, headers=bearer).status_code, 404)
        Queue(self.store).sweep()
        with self.store.connect() as db:
            for table in ("subtitle_publications", "subtitle_versions"):
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
