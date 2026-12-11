"""Third-party speaker gallery regression through the actual FastAPI routes."""

import os
from pathlib import Path
import sqlite3
import time
import unittest
from contextlib import ExitStack
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.store import Store, digest
from test_voiceprint import AESGCM, Configured, FakeAsr, sample


BASE = "/v1/audio/speaker-profiles"
ADMIN_SESSION = "temporary-admin-profile-session"
ADMIN = {"Cookie": f"studio_session={ADMIN_SESSION}", "Origin": "http://testserver"}


class SpeakerScopeMigrationTest(unittest.TestCase):
    def test_legacy_key_scopes_migrate_without_grant_changes(self):
        with TemporaryDirectory() as location:
            directory = Path(location)
            db_path = directory / "database/studio.db"
            db_path.parent.mkdir()
            with sqlite3.connect(db_path) as db:
                db.executescript("""
                    CREATE TABLE speaker_key_access (
                        key_id TEXT PRIMARY KEY, access TEXT NOT NULL CHECK(access IN ('identify','manage'))
                    );
                    CREATE TABLE speaker_profile_grants (
                        profile_id TEXT NOT NULL, key_id TEXT NOT NULL, consent_at REAL NOT NULL,
                        PRIMARY KEY(profile_id, key_id)
                    );
                    INSERT INTO speaker_key_access VALUES ('r','identify'), ('m','manage');
                    INSERT INTO speaker_profile_grants VALUES ('profile','r',1.0);
                """)
            store = Store(directory)
            with store.connect() as db:
                self.assertEqual(dict(db.execute("SELECT key_id, access FROM speaker_key_access")), {
                    "r": "identify", "m": "manage",
                })
                db.execute("INSERT INTO speaker_key_access VALUES ('combined','all')")
            with Store(directory).connect() as db:
                self.assertEqual(db.execute("SELECT access FROM speaker_key_access WHERE key_id='combined'").fetchone()[0], "all")
                self.assertEqual(tuple(db.execute("SELECT * FROM speaker_profile_grants").fetchone()), ("profile", "r", 1.0))


@unittest.skipUnless(AESGCM, "Install the optional speaker extra for encrypted profile endpoint tests")
class SpeakerProfileHttpTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {"STUDIO_DATA": home, "STUDIO_ORIGIN": "http://testserver"}))
        stack.enter_context(patch.object(main, "load_engines", return_value=FakeAsr()))
        stack.enter_context(patch.object(main, "SpeakerService", Configured))
        self.client = stack.enter_context(TestClient(main.app))
        self.store = main.app.state.store
        self.service = main.app.state.speaker
        with self.store.connect() as db:
            db.execute("INSERT INTO sessions(hash,expires) VALUES (?,?)",
                       (digest(ADMIN_SESSION), time.time() + 600))
            # A row from an older deployment has no explicit gallery scope.
            db.execute("INSERT INTO keys(id,name,hash) VALUES (?,?,?)",
                       ("profile-old", "Legacy", digest("profile-old-test-secret")))

    def key(self, access, name=None):
        response = self.client.post("/api/keys", headers=ADMIN,
                                    json={"name": name or f"Fixture {access}", "speaker_access": access})
        self.assertTrue(response.is_success, response.text)
        values = response.json()
        return values["id"], {"Authorization": f"Bearer {values['key']}"}

    def enroll(self, headers, username, *, values=(.07, .08, .09), consent=True, field="username"):
        files = [("samples", ("synthetic.wav", sample(value), "audio/wav")) for value in values]
        data = {field: username, **({"consent": "true"} if consent else {})}
        return self.client.post(BASE, headers=headers, files=files, data=data)

    def share(self, identifier, keys, *, consent=None, headers=ADMIN):
        data = {"key_ids": keys}
        if consent is not None:
            data["consent"] = consent
        return self.client.put(f"/api/speaker-profiles/{identifier}/grants", headers=headers, json=data)

    def identify(self, headers, value=.12, *, seconds=2.5, speaker_id=None, username=None):
        data = {key: val for key, val in {"speaker_id": speaker_id, "username": username}.items()
                if val is not None}
        files = {"file": ("fixture.wav", sample(value, seconds), "audio/wav")}
        return self.client.post(BASE + "/identify", headers=headers, files=files, data=data)

    def gallery(self, headers):
        response = self.client.get(BASE, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["available"])
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        return response.json()["profiles"]

    def test_legacy_keys_and_dedicated_scopes_do_not_escalate(self):
        legacy = {"Authorization": "Bearer profile-old-test-secret"}
        _, default = self.key("none")
        reader_id, reader = self.key("identify")
        manager_id, manager = self.key("manage")
        registered = self.client.get("/api/keys", headers=ADMIN)
        self.assertEqual(registered.status_code, 200, registered.text)
        scopes = {row["id"]: row["speaker_access"] for row in registered.json()}
        self.assertEqual(scopes["profile-old"], "none")
        self.assertEqual(scopes[reader_id], "identify")
        self.assertEqual(scopes[manager_id], "manage")

        self.assertEqual(self.client.get(BASE).status_code, 401)
        for key in (legacy, default):
            self.assertEqual(self.client.get(BASE, headers=key).status_code, 403)
            self.assertEqual(self.identify(key).status_code, 403)
        # Active admin cookies cannot upgrade a bearer token.
        self.assertEqual(self.client.get(BASE, headers={**ADMIN, **legacy}).status_code, 403)
        for key in (reader, manager):
            self.assertEqual(self.client.get("/v1/audio/voiceprint", headers=key).status_code, 403)
        self.assertEqual(self.client.get("/v1/audio/voiceprint", headers=legacy).status_code, 200)
        self.assertEqual(self.gallery(reader), [])
        self.assertEqual(self.enroll(reader, "Forbidden enrollment").status_code, 403)
        self.assertEqual(self.enroll(manager, "No consent", consent=False).status_code, 400)
        self.assertEqual(self.gallery(manager), [])

    def test_all_combines_business_apis_without_administrative_or_implicit_profile_access(self):
        key_id, all_key = self.key("all")
        _, unrelated_key = self.key("manage")
        self.assertEqual(self.client.get("/v1/audio/voiceprint", headers=all_key).status_code, 200)
        for path in ("/api/keys", "/api/settings", "/openapi.json"):
            self.assertEqual(self.client.get(path, headers=all_key).status_code, 401)
        self.assertEqual(self.client.post("/api/keys", headers=all_key, json={"name": "denied"}).status_code, 401)

        admin_profile = self.enroll(ADMIN, "Shared").json()
        other_profile = self.enroll(unrelated_key, "Unrelated").json()
        own = self.enroll(all_key, "Mine")
        self.assertEqual(own.status_code, 201, own.text)
        own_id = own.json()["id"]
        self.assertEqual([row["id"] for row in self.gallery(all_key)], [own_id])
        self.assertEqual(self.identify(all_key, username="Shared").status_code, 404)
        self.assertEqual(self.identify(all_key, username="Unrelated").status_code, 404)
        self.assertEqual(self.share(admin_profile["id"], [key_id], consent=True).status_code, 200)
        self.assertEqual(self.identify(all_key, username="Shared").json()["speaker_id"], admin_profile["id"])
        self.assertEqual(self.identify(all_key, username="Mine").json()["speaker_id"], own_id)
        self.assertEqual(self.client.delete(f'{BASE}/{admin_profile["id"]}', headers=all_key).status_code, 404)

        self.assertEqual(self.client.delete(f"/api/keys/{key_id}", headers=ADMIN).status_code, 204)
        self.assertEqual(self.client.get("/v1/audio/voiceprint", headers=all_key).status_code, 401)
        self.assertEqual(self.client.get(BASE, headers=all_key).status_code, 401)
        self.assertEqual(self.gallery(ADMIN)[0]["key_ids"], [])
        self.assertEqual([row["id"] for row in self.gallery(unrelated_key)], [other_profile["id"]])

    def test_sharing_is_explicit_read_only_and_revocable(self):
        reader_id, reader = self.key("identify")
        manager_id, manager = self.key("manage")
        ordinary_id, _ = self.key("none")
        _, other = self.key("identify", "Other consumer")
        bad = self.enroll(ADMIN, "Missing consent", consent=False)
        self.assertEqual(bad.status_code, 400, bad.text)
        enrollment = self.enroll(ADMIN, "Opted-in speaker")
        self.assertEqual(enrollment.status_code, 201, enrollment.text)
        owned = enrollment.json()
        identifier = owned["id"]
        self.assertTrue(owned["manageable"])
        self.assertEqual(owned["key_ids"], [])
        self.assertIn("created_at", owned)
        self.assertEqual(self.gallery(reader), [])
        self.assertEqual(self.identify(reader, speaker_id=identifier).status_code, 404)
        self.assertEqual(self.share(identifier, [reader_id], headers=reader, consent=True).status_code, 401)
        no_consent = self.share(identifier, [reader_id, manager_id])
        self.assertEqual(no_consent.status_code, 400, no_consent.text)
        self.assertEqual(no_consent.json()["error"]["message"], "sharing_consent_required")
        cannot_grant_ordinary = self.share(identifier, [ordinary_id], consent=True)
        self.assertEqual(cannot_grant_ordinary.status_code, 400, cannot_grant_ordinary.text)
        self.assertEqual(cannot_grant_ordinary.json()["error"]["message"], "invalid_grants")
        granted = self.share(identifier, [reader_id, manager_id], consent=True)
        self.assertEqual(granted.status_code, 200, granted.text)
        self.assertCountEqual(granted.json()["key_ids"], [reader_id, manager_id])
        self.assertEqual(self.gallery(other), [])
        self.assertEqual(self.identify(other, speaker_id=identifier).status_code, 404)
        for key in (reader, manager):
            rows = self.gallery(key)
            self.assertEqual([row["id"] for row in rows], [identifier])
            self.assertFalse(rows[0]["manageable"])
            self.assertNotIn("key_ids", rows[0])
            result = self.identify(key, speaker_id=identifier)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.headers.get("cache-control"), "no-store")
            self.assertEqual(result.json(), {"status": "match", "speaker_id": identifier, "label": "Opted-in speaker", "username": "Opted-in speaker"})
            remove = self.client.delete(f"{BASE}/{identifier}", headers=key)
            self.assertIn(remove.status_code, {403, 404}, remove.text)
        revoked = self.share(identifier, [manager_id])
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(self.gallery(reader), [])
        self.assertEqual(self.identify(reader).json(), {"status": "no_match"})
        self.assertEqual(self.identify(reader, speaker_id=identifier).status_code, 404)
        key_deleted = self.client.delete(f"/api/keys/{manager_id}", headers=ADMIN)
        self.assertEqual(key_deleted.status_code, 204, key_deleted.text)
        self.assertEqual(self.client.get(BASE, headers=manager).status_code, 401)
        self.assertEqual(self.gallery(ADMIN)[0]["key_ids"], [])
        self.assertEqual(self.client.delete(f"{BASE}/{identifier}", headers=ADMIN).status_code, 204)
        self.assertEqual(self.gallery(ADMIN), [])

    def test_revoked_grant_cannot_release_a_model_result_already_in_flight(self):
        reader_id, reader = self.key("identify")
        enrollment = self.enroll(ADMIN, "Revocable")
        self.assertEqual(enrollment.status_code, 201, enrollment.text)
        identifier = enrollment.json()["id"]
        self.assertEqual(self.share(identifier, [reader_id], consent=True).status_code, 200)
        active, release = Event(), Event()
        responses = []

        def pause(data):
            active.set()
            release.wait(3)
            return [1, 0]

        with patch.object(self.service, "embed", side_effect=pause):
            job = Thread(target=lambda: responses.append(self.identify(reader, username="Revocable")))
            job.start()
            try:
                self.assertTrue(active.wait(2))
                self.assertEqual(self.share(identifier, []).status_code, 200)
            finally:
                release.set()
                job.join(4)
        self.assertFalse(job.is_alive())
        self.assertEqual(len(responses), 1)
        response = responses[0]
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json(), {"error": {"message": "changed", "code": 409}})
        self.assertNotIn("Revocable", response.text)
        self.assertNotIn(identifier, response.text)

    def test_replace_only_after_independent_match_preserves_id_username_and_grants(self):
        reader_id, reader = self.key("identify")
        profile = self.enroll(ADMIN, "Replaceable").json()
        identifier = profile["id"]
        url = f"/api/speaker-profiles/{identifier}/template"

        def replace(probe_value, *, sharing=True, headers=ADMIN, grants=True):
            data = {"consent": "true", "sharing_consent": str(sharing).lower()}
            if grants:
                data["key_ids"] = reader_id
            files = [("samples", ("synthetic.wav", sample(v), "audio/wav")) for v in (-.07, -.08, -.09)]
            files.append(("probe", ("synthetic.wav", sample(probe_value), "audio/wav")))
            return self.client.put(url, headers=headers, data=data, files=files)

        self.assertEqual(self.share(identifier, [reader_id], consent=True).status_code, 200)
        self.assertEqual(replace(-.12, headers=reader).status_code, 401)
        for args, expected in [({"sharing": False}, "sharing_consent_required"),
                               ({"grants": False}, "changed")]:
            result = replace(-.12, **args)
            self.assertEqual(result.json()["error"]["message"], expected, result.text)
        reused = replace(-.07)
        self.assertEqual(reused.json()["error"]["message"], "duplicate_probe", reused.text)
        failed = replace(.12)
        self.assertEqual(failed.status_code, 422, failed.text)
        self.assertEqual(failed.json()["error"]["message"], "replacement_probe_no_match")
        self.assertEqual(failed.json()["error"]["sample_index"], 4)
        self.assertEqual(self.identify(reader, value=.12, username="Replaceable").json()["status"], "match")
        success = replace(-.12)
        self.assertEqual(success.status_code, 204, success.text)
        self.assertEqual(self.identify(reader, value=.12, username="Replaceable").json(), {"status": "no_match"})
        match = self.identify(reader, value=-.12, username="Replaceable").json()
        self.assertEqual(match, {"status": "match", "speaker_id": identifier,
                                 "label": "Replaceable", "username": "Replaceable"})
        self.assertEqual(self.gallery(ADMIN)[0]["key_ids"], [reader_id])

    def test_console_target_diagnostics_never_reach_bearer_keys(self):
        reader_id, reader = self.key("identify")
        profile = self.enroll(ADMIN, "Fixture").json()
        self.assertEqual(self.share(profile["id"], [reader_id], consent=True).status_code, 200)

        def check(headers, targeted=True):
            fields = {"diagnostics": "true", **({"username": "Fixture"} if targeted else {})}
            files = {"file": ("fixture.wav", sample(-.12), "audio/wav")}
            return self.client.post(BASE + "/identify", headers=headers, data=fields, files=files)

        result = check(ADMIN)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"status": "no_match", "score": 0.0, "threshold": .75})
        self.assertEqual(check(ADMIN, False).status_code, 403)
        self.assertEqual(check({**ADMIN, **reader}).status_code, 403)
        self.assertNotIn("score", self.identify(ADMIN, username="Fixture").json())

    def test_username_target_is_exact_scoped_and_never_falls_back(self):
        reader_id, reader = self.key("identify")
        _, other = self.key("identify")
        first = self.enroll(ADMIN, " Café ")
        second = self.enroll(ADMIN, "other", values=(-.07, -.08, -.09), field="label")
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(second.status_code, 201, second.text)
        one, two = first.json()["id"], second.json()["id"]
        self.assertEqual(first.json()["username"], "Café")
        self.assertEqual(self.share(one, [reader_id], consent=True).status_code, 200)
        self.assertEqual(self.share(two, [reader_id], consent=True).status_code, 200)
        match = self.identify(reader, username="  Cafe\u0301 ")
        self.assertEqual(match.json(), {"status": "match", "speaker_id": one, "label": "Café", "username": "Café"})
        self.assertEqual(self.identify(reader, username="Café", value=-.13).json(), {"status": "no_match"})
        self.assertEqual(self.identify(reader, username="other", value=-.13).json()["username"], "other")
        unknown = self.identify(reader, username="café")
        unauthorized = self.identify(other, username="Café")
        self.assertEqual((unknown.status_code, unknown.json()), (404, unauthorized.json()))
        self.assertEqual(unauthorized.status_code, 404)
        for invalid in ("", "   "):
            result = self.identify(reader, username=invalid)
            self.assertEqual(result.status_code, 400, result.text)
        both = self.identify(reader, username="Café", speaker_id=one)
        self.assertEqual(both.json()["error"]["message"], "conflicting_speaker_target")

    def test_username_conflicts_are_scoped_and_legacy_duplicates_fail_closed(self):
        manager_id, manager = self.key("manage")
        _, other = self.key("manage")
        existing = self.enroll(ADMIN, "Cafe\u0301").json()["id"]
        duplicate = self.enroll(ADMIN, "Café")
        self.assertEqual(duplicate.json()["error"]["message"], "speaker_username_conflict")
        separate = self.enroll(manager, "Café").json()["id"]
        self.assertEqual(self.enroll(other, "Café").status_code, 201)
        conflicting = self.share(existing, [manager_id], consent=True)
        self.assertEqual(conflicting.json()["error"]["message"], "speaker_username_conflict")
        self.assertEqual(self.client.delete(f"{BASE}/{separate}", headers=manager).status_code, 204)
        self.assertEqual(self.share(existing, [manager_id], consent=True).status_code, 200)
        self.assertEqual(self.enroll(manager, "Café").status_code, 409)
        legacy = self.enroll(ADMIN, "previous label").json()["id"]
        with self.store.connect() as db:
            db.execute("UPDATE speaker_profiles SET label=? WHERE id=?", ("Cafe\u0301", legacy))
        result = self.identify(ADMIN, username="Café")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["error"]["message"], "ambiguous_speaker_username")
        self.assertEqual(self.identify(ADMIN, speaker_id=legacy).status_code, 200)
        self.assertEqual(self.identify(manager, username="Café").json()["speaker_id"], existing)

    def test_manage_owns_its_profiles_and_ambiguous_results_do_not_disclose_candidates(self):
        _, manager = self.key("manage")
        _, other = self.key("manage", "Separate owner")
        first = self.enroll(manager, "One", values=(.07, .08, .09))
        second = self.enroll(manager, "Two", values=(.10, .11, .12))
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(second.status_code, 201, second.text)
        first_id, second_id = first.json()["id"], second.json()["id"]
        self.assertEqual(self.gallery(other), [])
        self.assertEqual(self.identify(other, speaker_id=first_id).status_code, 404)
        self.assertFalse(self.share(first_id, [], headers=ADMIN).is_success)

        short = self.identify(manager, seconds=.3)
        self.assertEqual(short.status_code, 200, short.text)
        self.assertEqual(short.json(), {"status": "too_short"})
        missing = self.identify(manager, -.15)
        self.assertEqual(missing.status_code, 200, missing.text)
        self.assertEqual(missing.json(), {"status": "no_match"})
        uncertain = self.identify(manager)
        self.assertEqual(uncertain.status_code, 200, uncertain.text)
        self.assertEqual(uncertain.json(), {"status": "uncertain"})
        pinned = self.identify(manager, speaker_id=first_id)
        self.assertEqual(pinned.status_code, 200, pinned.text)
        self.assertEqual(pinned.json(), {"status": "match", "speaker_id": first_id, "label": "One", "username": "One"})

        self.assertEqual(self.client.delete(f"{BASE}/{first_id}", headers=manager).status_code, 204)
        self.assertEqual(self.identify(manager, speaker_id=first_id).status_code, 404)
        self.assertEqual(self.identify(manager).json(), {"status": "match", "speaker_id": second_id, "label": "Two", "username": "Two"})
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history").fetchone()[0], 0)
        self.assertFalse(list(self.store.directory.glob("recordings/*")))


if __name__ == "__main__":
    unittest.main()
