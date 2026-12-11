"""Admin application management and existing API authentication, with a private test store."""
import sqlite3
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import test_speaker_profiles as profiles
from studio_voice import main
from studio_voice.store import Store, digest


class ApplicationManagementTest(unittest.TestCase):
    def setUp(self):
        profiles.SpeakerProfileHttpTest.setUp(self)
        self.addCleanup(main.limits.clear)
        main.limits.clear()

    key = profiles.SpeakerProfileHttpTest.key
    enroll = profiles.SpeakerProfileHttpTest.enroll
    share = profiles.SpeakerProfileHttpTest.share
    identify = profiles.SpeakerProfileHttpTest.identify
    gallery = profiles.SpeakerProfileHttpTest.gallery

    def create(self, name, scope="identify", quota=60, days=10):
        result = self.client.post("/api/integrations", headers=profiles.ADMIN, json={
            "name": name, "speaker_access": scope, "requests_per_minute": quota, "expires_in_days": days,
        })
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.headers["cache-control"], "no-store")
        return result.json()

    def rotate(self, item, grace=60, days=30):
        return self.client.post("/api/integrations/" + item["application_id"] + "/rotate",
                                headers=profiles.ADMIN, json={"expires_in_days": days, "grace_minutes": grace})

    @staticmethod
    def auth(item):
        return {"Authorization": "Bearer " + item["key"]}

    def test_rotation_retains_namespace_and_authorized_templates_but_not_cross_app_access(self):
        first = self.create("Partner 1", "all")
        other = self.create("Partner 2")
        old = self.auth(first)
        unrelated = self.auth(other)
        app = first["application_id"]
        self.assertEqual(self.client.get("/api/integrations", headers=old).status_code, 401)
        self.assertEqual(self.client.get("/api/settings", headers=old).status_code, 401)
        self.assertEqual(self.client.get("/v1/audio/voiceprint", headers=old).status_code, 200)
        self.assertEqual(self.client.get("/v1/audio/voiceprint", headers=unrelated).status_code, 403)
        admin_profile = self.enroll(profiles.ADMIN, "Shared with app").json()["id"]
        private_profile = self.enroll(old, "Owned by app").json()["id"]
        self.assertEqual(self.identify(old, username="Shared with app").status_code, 404)
        targets = self.client.get("/api/speaker-grant-targets", headers=profiles.ADMIN).json()
        self.assertTrue(any(row["id"] == app and row["target_type"] == "application" for row in targets))
        self.assertEqual(self.share(admin_profile, [app]).status_code, 400)
        self.assertEqual(self.share(admin_profile, [app], consent=True).status_code, 200)

        rotated = self.rotate(first, 15)
        self.assertEqual(rotated.status_code, 201, rotated.text)
        second = rotated.json()
        new = self.auth(second)
        self.assertLess(second["previous_expires_at"], first["expires_at"])
        self.assertEqual(self.rotate(first).status_code, 409)
        for auth in (old, new):
            self.assertEqual(self.identify(auth, username="Shared with app").json()["speaker_id"], admin_profile)
            self.assertEqual(self.identify(auth, username="Owned by app").json()["speaker_id"], private_profile)
        self.assertEqual(self.identify(unrelated, username="Shared with app").status_code, 404)
        self.assertEqual(self.identify(unrelated, username="Owned by app").status_code, 404)

        wrong_parent = self.client.delete(f'/api/integrations/{other["application_id"]}/keys/{first["id"]}',
                                          headers=profiles.ADMIN)
        self.assertEqual(wrong_parent.status_code, 404)
        legacy_revoke = self.client.delete(f"/api/keys/{app}", headers=profiles.ADMIN)
        self.assertEqual(legacy_revoke.status_code, 404)
        revoked = self.client.delete(f'/api/integrations/{app}/keys/{first["id"]}', headers=profiles.ADMIN)
        self.assertEqual(revoked.status_code, 204)
        self.assertEqual(self.client.get(profiles.BASE, headers=old).status_code, 401)
        self.assertEqual(self.identify(new, username="Owned by app").json()["speaker_id"], private_profile)
        self.assertEqual(self.identify(new, username="Shared with app").json()["speaker_id"], admin_profile)
        overview = self.client.get("/api/integrations", headers=profiles.ADMIN)
        for credential in (first, second, other):
            self.assertNotIn(credential["key"], overview.text)
        self.assertNotIn('"hash"', overview.text)
        self.assertEqual({key["id"] for key in self.client.get("/api/keys", headers=profiles.ADMIN).json()}, {"profile-old"})

    def test_expired_key_rejected_and_app_keys_share_live_quota(self):
        first = self.create("Quota", "all", 2)
        second = self.rotate(first).json()
        old, new = self.auth(first), self.auth(second)
        self.assertEqual(self.client.get(profiles.BASE, headers=old).status_code, 200)
        self.assertEqual(self.client.get("/v1/audio/voiceprint", headers=new).status_code, 200)
        self.assertEqual(self.client.get(profiles.BASE, headers=new).status_code, 429)
        self.assertEqual(self.client.patch("/api/integrations/" + first["application_id"], headers=profiles.ADMIN,
                                           json={"requests_per_minute": 3}).status_code, 204)
        self.assertEqual(self.client.get(profiles.BASE, headers=old).status_code, 200)
        with self.store.connect() as db:
            db.execute("UPDATE integration_keys SET expires_at=? WHERE id=?", (time.time() - 1, first["id"]))
        self.assertEqual(self.client.get(profiles.BASE, headers=old).status_code, 401)
        # Expiration follows stored timestamps, and does not reset the app's shared quota.
        self.assertEqual(self.client.get(profiles.BASE, headers=new).status_code, 429)
        other = self.create("Separate quota", "all", 1)
        self.assertEqual(self.client.get(profiles.BASE, headers=self.auth(other)).status_code, 200)
        _, legacy = self.key("all")
        self.assertEqual(self.client.get(profiles.BASE, headers=legacy).status_code, 200)

    def test_natural_grace_cannot_extend_old_key_and_zero_grace_cuts_over(self):
        first = self.create("No extending old keys", "all")
        until = time.time() + 120
        with self.store.connect() as db:
            db.execute("UPDATE integration_keys SET expires_at=? WHERE id=?", (until, first["id"]))
        rotated = self.rotate(first, 1440).json()
        self.assertEqual(rotated["previous_expires_at"], until)
        with self.store.connect() as db:
            db.execute("UPDATE integration_keys SET expires_at=? WHERE id=?", (time.time() - 1, first["id"]))
        final = self.rotate(first, 0)
        self.assertEqual(final.status_code, 201, final.text)
        self.assertEqual(self.client.get(profiles.BASE, headers=self.auth(rotated)).status_code, 401)
        self.assertEqual(self.client.get(profiles.BASE, headers=self.auth(final.json())).status_code, 200)

    def test_unlimited_permanent_key_remains_revocable_and_old_key_gets_deadline(self):
        first = self.create("Temporary testing only", "all", -1, -1)
        self.assertEqual(first["expires_at"], -1)
        auth = self.auth(first)
        for _ in range(65):  # Larger than the default app key limit.
            self.assertEqual(self.client.get(profiles.BASE, headers=auth).status_code, 200)
        self.assertNotIn(first["application_id"], main.limits)
        rotated = self.rotate(first, 15, -1)
        self.assertEqual(rotated.status_code, 201, rotated.text)
        new = rotated.json()
        self.assertEqual(new["expires_at"], -1)
        self.assertGreater(new["previous_expires_at"], time.time())
        self.assertLess(new["previous_expires_at"], time.time() + 15 * 60 + 2)
        self.assertEqual(self.rotate(first).status_code, 409)
        with self.store.connect() as db:
            db.execute("UPDATE integration_keys SET expires_at=? WHERE id=?", (time.time() - 1, first["id"]))
        self.assertEqual(self.client.get(profiles.BASE, headers=auth).status_code, 401)
        self.assertEqual(self.client.get(profiles.BASE, headers=self.auth(new)).status_code, 200)
        app_url = "/api/integrations/" + first["application_id"]
        self.assertEqual(self.client.patch(app_url, headers=profiles.ADMIN,
                                           json={"requests_per_minute": 0}).status_code, 422)
        self.assertEqual(self.client.patch(app_url, headers=profiles.ADMIN,
                                           json={"requests_per_minute": 1}).status_code, 204)
        self.assertEqual(self.client.get(profiles.BASE, headers=self.auth(new)).status_code, 200)
        self.assertEqual(self.client.get(profiles.BASE, headers=self.auth(new)).status_code, 429)
        self.assertEqual(self.client.delete(app_url + "/keys/" + new["id"], headers=profiles.ADMIN).status_code, 204)
        self.assertEqual(self.client.get(profiles.BASE, headers=self.auth(new)).status_code, 401)


class IntegrationUnlimitedMigrationTest(unittest.TestCase):
    def test_existing_app_and_key_survive_constraint_migration(self):
        with TemporaryDirectory() as home:
            directory = Path(home)
            path = directory / "database/studio.db"
            path.parent.mkdir()
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE integration_apps (id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, access TEXT NOT NULL,
                        requests_per_minute INTEGER NOT NULL CHECK(requests_per_minute BETWEEN 1 AND 600), created_at REAL);
                    CREATE TABLE integration_keys (id TEXT PRIMARY KEY, application_id TEXT NOT NULL, hash TEXT UNIQUE,
                        created_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL,
                        FOREIGN KEY(application_id) REFERENCES integration_apps(id));
                    INSERT INTO integration_apps VALUES ('app_existing','Previous app','all',37,10);
                """)
                db.execute("INSERT INTO integration_keys VALUES ('test-key','app_existing',?,10,100,NULL)", (digest("test-key"),))
            with Store(directory).connect() as db:
                self.assertEqual(db.execute("SELECT requests_per_minute FROM integration_apps").fetchone()[0], 37)
                self.assertEqual(tuple(db.execute("SELECT application_id,expires_at FROM integration_keys").fetchone()), ("app_existing", 100.0))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                db.execute("UPDATE integration_apps SET requests_per_minute=-1")
            with Store(directory).connect() as db:
                self.assertEqual(db.execute("SELECT requests_per_minute FROM integration_apps").fetchone()[0], -1)
