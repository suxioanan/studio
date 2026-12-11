"""Quality feedback and hold-out replacement through Studio's real HTTP routes."""

import math
import unittest
from unittest.mock import patch

from studio_voice.speaker_profiles import SpeakerProfiles
import test_speaker_profiles as profile_fixture
from test_voiceprint import AESGCM, Configured, sample


@unittest.skipUnless(AESGCM, "Install the optional speaker extra for encrypted profile tests")
class ReplacementQualityTest(unittest.TestCase):
    setUp = profile_fixture.SpeakerProfileHttpTest.setUp
    key = profile_fixture.SpeakerProfileHttpTest.key
    enroll = profile_fixture.SpeakerProfileHttpTest.enroll
    share = profile_fixture.SpeakerProfileHttpTest.share
    identify = profile_fixture.SpeakerProfileHttpTest.identify
    gallery = profile_fixture.SpeakerProfileHttpTest.gallery

    def replace(self, identifier, values, probe, *, expected_key=None, headers=profile_fixture.ADMIN, diagnostics=True):
        data = {"consent": "true", "sharing_consent": "true"}
        if diagnostics:
            data["diagnostics"] = "true"
        if expected_key:
            data["key_ids"] = expected_key
        files = [("samples", ("sample.wav", sample(value), "audio/wav")) for value in values]
        files.append(("probe", ("probe.wav", sample(probe), "audio/wav")))
        return self.client.put(f"/api/speaker-profiles/{identifier}/template", headers=headers, files=files, data=data)

    def sealed(self, identifier):
        with self.store.connect() as db:
            return db.execute("SELECT sealed FROM speaker_profiles WHERE id=?", (identifier,)).fetchone()["sealed"]

    def test_short_samples_and_only_defensible_outlier_are_numbered(self):
        files = [("samples", ("fixture.wav", sample(value, duration), "audio/wav"))
                 for value, duration in ((.07, .5), (.08, 2.5), (.09, 1.25))]
        response = self.client.post(profile_fixture.BASE, headers=profile_fixture.ADMIN, files=files,
                                    data={"username": "Quality", "consent": "true"})
        self.assertEqual(response.status_code, 400, response.text)
        payload = response.json()["error"]
        self.assertEqual(payload["sample_index"], 1)
        self.assertEqual(payload["sample_issues"], [
            {"sample_index": 1, "reason": "too_short", "voiced_seconds": .5, "minimum_seconds": 2.0},
            {"sample_index": 3, "reason": "too_short", "voiced_seconds": 1.25, "minimum_seconds": 2.0},
        ])
        outlier = self.enroll(profile_fixture.ADMIN, "Quality", values=(.07, -.08, .09))
        self.assertEqual(outlier.status_code, 400, outlier.text)
        self.assertEqual(outlier.json()["error"]["sample_issues"], [
            {"sample_index": 2, "reason": "inconsistent_samples"},
        ])

        def uncertain(data):
            angles = {7: -50, 8: 0, 9: 50}
            angle = math.radians(angles[round(float(data.mean()) * 100)])
            return [math.cos(angle), math.sin(angle)]

        with patch.object(self.service, "embed", side_effect=uncertain):
            inconsistent = self.enroll(profile_fixture.ADMIN, "Quality")
        self.assertEqual(inconsistent.status_code, 400, inconsistent.text)
        self.assertEqual(inconsistent.json(), {"error": {"message": "inconsistent_samples", "code": 400}})
        self.assertEqual(self.gallery(profile_fixture.ADMIN), [])

    def test_comparison_uses_one_held_out_embedding_and_writes_only_replacement(self):
        reader_id, reader = self.key("identify")
        created = self.enroll(profile_fixture.ADMIN, "Quality candidate").json()
        identifier = created["id"]
        self.assertEqual(self.share(identifier, [reader_id], consent=True).status_code, 200)
        before = self.sealed(identifier)
        original = self.service.embed
        calls = []

        def tracking(data):
            calls.append(round(float(data.mean()), 2))
            return original(data)

        with patch.object(self.service, "embed", side_effect=tracking):
            compared = self.replace(identifier, (-.07, -.08, -.09), -.12, expected_key=reader_id)
        self.assertEqual(compared.status_code, 200, compared.text)
        self.assertEqual(compared.json()["replacement"], {
            "outcome": "improved", "old_score": 0.0, "candidate_score": 1.0, "threshold": .75,
        })
        self.assertEqual(calls, [-.07, -.08, -.09, -.12])
        self.assertNotEqual(self.sealed(identifier), before)
        self.assertEqual(self.gallery(profile_fixture.ADMIN)[0]["key_ids"], [reader_id])
        self.assertEqual(self.identify(reader, value=.12, speaker_id=identifier).json(), {"status": "no_match"})

        # Reconstruct the service from SQLite to verify encrypted replacement actually persisted.
        reconstructed = Configured(self.store)
        self.addCleanup(reconstructed.close)
        result = SpeakerProfiles(reconstructed).identify(reader_id, sample(-.12), identifier)
        self.assertEqual(result["speaker_id"], identifier)
        self.assertEqual(result["status"], "match")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history").fetchone()[0], 0)
        self.assertFalse(list(self.store.directory.glob("recordings/*")))

    def test_no_improvement_or_verification_failure_leave_template_and_grants_unchanged(self):
        reader_id, _ = self.key("identify")
        identifier = self.enroll(profile_fixture.ADMIN, "Keep previous").json()["id"]
        self.assertEqual(self.share(identifier, [reader_id], consent=True).status_code, 200)
        before = self.sealed(identifier)
        same = self.replace(identifier, (.10, .11, .13), .12, expected_key=reader_id)
        self.assertEqual(same.status_code, 200, same.text)
        self.assertEqual(same.json()["replacement"], {
            "outcome": "kept_old", "old_score": 1.0, "candidate_score": 1.0, "threshold": .75,
        })
        failed = self.replace(identifier, (-.07, -.08, -.09), .12, expected_key=reader_id)
        self.assertEqual(failed.status_code, 422, failed.text)
        error = failed.json()["error"]
        self.assertEqual(error["sample_index"], 4)
        self.assertEqual(error["replacement"], {
            "outcome": "candidate_rejected", "old_score": 1.0, "candidate_score": 0.0, "threshold": .75,
        })
        self.assertEqual(self.sealed(identifier), before)
        self.assertEqual(self.gallery(profile_fixture.ADMIN)[0]["key_ids"], [reader_id])

    def test_incomparable_previous_model_and_admin_only_opt_in(self):
        reader_id, reader = self.key("identify")
        identifier = self.enroll(profile_fixture.ADMIN, "After migration").json()["id"]
        self.assertEqual(self.share(identifier, [reader_id], consent=True).status_code, 200)
        bearer = self.replace(identifier, (.10, .11, .13), .12, expected_key=reader_id, headers=reader)
        self.assertEqual(bearer.status_code, 401, bearer.text)
        mixed = self.replace(identifier, (.10, .11, .13), .12, expected_key=reader_id, headers={**profile_fixture.ADMIN, **reader})
        self.assertEqual(mixed.status_code, 403, mixed.text)
        self.assertNotIn("candidate_score", mixed.text)
        with self.store.connect() as db:
            db.execute("UPDATE speaker_profiles SET model='different' WHERE id=?", (identifier,))
        report = self.replace(identifier, (.10, .11, .13), .12, expected_key=reader_id)
        self.assertEqual(report.status_code, 200, report.text)
        self.assertEqual(report.json()["replacement"], {
            "outcome": "old_incomparable", "old_score": None, "candidate_score": 1.0, "threshold": .75,
        })
        legacy = self.replace(identifier, (.10, .11, .13), .12, expected_key=reader_id, diagnostics=False)
        self.assertEqual(legacy.status_code, 204, legacy.text)
        self.assertFalse(legacy.content)


if __name__ == "__main__":
    unittest.main()
