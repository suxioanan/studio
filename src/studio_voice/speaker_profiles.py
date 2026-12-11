"""Consent-based, scoped speaker galleries. Never reads personal voiceprints."""
import os
import time
import unicodedata
from uuid import uuid4

import numpy as np

from .integrations import app_access
from .speaker import VoiceprintError, unit

PROFILE_ROUTE = "/v1/audio/speaker-profiles"
MAX_PROFILES = 32  # Each key may also be explicitly granted the admin's 32 profiles.
MAX_GRANTS = 32
MATCH_MARGIN = 0.08
GALLERY_THRESHOLD = 0.85
REPLACEMENT_IMPROVEMENT = 0.02


def key_access(db, owner):
    if owner.startswith('app_'):
        row = app_access(db, owner)
        return row['access'] if row else 'none'
    row = db.execute(
        "SELECT COALESCE(a.access,'none') AS access FROM keys k "
        "LEFT JOIN speaker_key_access a ON a.key_id=k.id WHERE k.id=?",
        (owner,),
    ).fetchone()
    return row["access"] if row else "none"


def _require(db, owner, *, manage=False):
    if owner != "admin":
        access = key_access(db, owner)
        if access not in (("manage", "all") if manage else ("manage", "identify", "all")):
            raise VoiceprintError(403, "speaker_scope_required")


def _username_key(value):
    return unicodedata.normalize("NFC", value.strip())


def _username(value):
    value = _username_key(value)
    if not value or len(value) > 80 or any(unicodedata.category(ch).startswith("C") for ch in value):
        raise VoiceprintError(400, "invalid_speaker_username")
    return value


def _public(row, owner, key_ids=None):
    result = {"id": row["id"], "label": row["label"],
              "username": _username_key(row["label"]), "created_at": row["created_at"],
              "manageable": row["owner"] == owner}
    if owner == "admin" and row["owner"] == "admin":
        result["key_ids"] = key_ids or []
    return result


class SpeakerProfiles:
    def __init__(self, speaker):
        self.speaker = speaker
        self.store = speaker.store

    def _rows(self, db, owner, identifier=None):
        _require(db, owner)
        return db.execute(
            """SELECT p.*, (SELECT g.consent_at FROM speaker_profile_grants g
                    WHERE g.profile_id=p.id AND g.key_id=?) AS granted_at FROM speaker_profiles p
               WHERE (? IS NULL OR p.id=?) AND (
                 p.owner=? OR (? <> 'admin' AND p.owner='admin' AND EXISTS (
                   SELECT 1 FROM speaker_profile_grants g WHERE g.profile_id=p.id AND g.key_id=?
                 )))
               ORDER BY p.created_at,p.id""",
            (owner, identifier, identifier, owner, owner, owner),
        ).fetchall()

    def list(self, owner):
        with self.store.connect() as db:
            rows = self._rows(db, owner)
            grants = {}
            if owner == "admin":
                for row in db.execute("""SELECT g.profile_id,g.key_id FROM speaker_profile_grants g
                    JOIN speaker_profiles p ON p.id=g.profile_id WHERE p.owner='admin'
                    ORDER BY g.key_id"""):
                    grants.setdefault(row["profile_id"], []).append(row["key_id"])
            return {"available": self.speaker.available,
                    "profiles": [_public(row, owner, grants.get(row["id"])) for row in rows]}

    @staticmethod
    def _aad(owner, identifier, model):
        return f"studio-speaker-gallery-v1:{owner}:{identifier}:{model}".encode()

    def check_enrollment(self, owner, username=None):
        with self.store.connect() as db:
            _require(db, owner, manage=True)
            if db.execute("SELECT COUNT(*) FROM speaker_profiles WHERE owner=?", (owner,)).fetchone()[0] >= MAX_PROFILES:
                raise VoiceprintError(409, "profile_limit")
            if username is not None and any(_username_key(row["label"]) == username for row in self._rows(db, owner)):
                raise VoiceprintError(409, "speaker_username_conflict")
        if not self.speaker.available:
            raise VoiceprintError(503, "unavailable")

    def enroll(self, owner, username, consent, clips):
        self.check_enrollment(owner)
        if not consent:
            raise VoiceprintError(400, "consent_required")
        username = _username(username)
        self.check_enrollment(owner, username)
        data = self.speaker.build_template(clips)
        identifier = uuid4().hex
        model = self.speaker.model_id
        nonce = os.urandom(12)
        sealed = nonce + self.speaker.cipher.encrypt(nonce, data, self._aad(owner, identifier, model))
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _require(db, owner, manage=True)
            if db.execute("SELECT COUNT(*) FROM speaker_profiles WHERE owner=?", (owner,)).fetchone()[0] >= MAX_PROFILES:
                raise VoiceprintError(409, "profile_limit")
            # An enrollment or grant may have happened while the model was running.
            if any(_username_key(row["label"]) == username for row in self._rows(db, owner)):
                raise VoiceprintError(409, "speaker_username_conflict")
            db.execute("INSERT INTO speaker_profiles VALUES (?,?,?,?,?,?)",
                       (identifier, owner, username, now, model, sealed))
        return _public({"id": identifier, "owner": owner, "label": username, "created_at": now}, owner)

    def delete(self, owner, identifier):
        with self.store.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            _require(db, owner, manage=True)
            if not db.execute("DELETE FROM speaker_profiles WHERE owner=? AND id=?", (owner, identifier)).rowcount:
                raise VoiceprintError(404, "speaker_not_found")
            db.execute("DELETE FROM speaker_profile_grants WHERE profile_id=?", (identifier,))

    def grants(self, identifier, key_ids, consent):
        key_ids = sorted(set(key_ids))
        if len(key_ids) > MAX_GRANTS:
            raise VoiceprintError(400, "invalid_grants")
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            profile = db.execute(
                "SELECT label FROM speaker_profiles WHERE id=? AND owner='admin'", (identifier,),
            ).fetchone()
            if not profile:
                raise VoiceprintError(404, "speaker_not_found")
            old = {row["key_id"] for row in db.execute(
                "SELECT key_id FROM speaker_profile_grants WHERE profile_id=?", (identifier,))}
            for key in key_ids:
                if key_access(db, key) not in ("identify", "manage", "all"):
                    raise VoiceprintError(400, "invalid_grants")
            additions = set(key_ids) - old
            if additions and not consent:
                raise VoiceprintError(400, "sharing_consent_required")
            for key in additions:
                if any(_username_key(row["label"]) == _username_key(profile["label"]) for row in self._rows(db, key)):
                    raise VoiceprintError(409, "speaker_username_conflict")
            for key in old - set(key_ids):
                db.execute("DELETE FROM speaker_profile_grants WHERE profile_id=? AND key_id=?", (identifier, key))
            for key in additions:
                db.execute("INSERT INTO speaker_profile_grants VALUES (?,?,?)", (identifier, key, now))
        return {"key_ids": key_ids}

    def _replacement_old_score(self, identifier, row, probe_vector):
        if row["model"] != self.speaker.model_id:
            return None
        try:
            sealed = row["sealed"]
            plain = self.speaker.cipher.decrypt(sealed[:12], sealed[12:],
                                               self._aad("admin", identifier, row["model"]))
            previous = unit(np.frombuffer(plain, dtype="<f4"))
            if previous.shape == probe_vector.shape:
                return float(np.clip(previous @ probe_vector, -1, 1))
        except Exception:
            # A new qualifying recording can still replace an unreadable / incompatible template.
            pass
        return None

    def replace(self, identifier, clips, probe, consent, sharing_consent, expected_key_ids, diagnostics=False):
        if not consent:
            raise VoiceprintError(400, "consent_required")
        if not self.speaker.available:
            raise VoiceprintError(503, "unavailable")

        def snapshot(db):
            profile = db.execute(
                "SELECT model,sealed FROM speaker_profiles WHERE owner='admin' AND id=?", (identifier,),
            ).fetchone()
            grants = db.execute(
                "SELECT key_id, consent_at FROM speaker_profile_grants WHERE profile_id=? ORDER BY key_id",
                (identifier,),
            ).fetchall()
            return profile, [tuple(row) for row in grants]

        with self.store.connect() as db:
            before, grants = snapshot(db)
        if before is None:
            raise VoiceprintError(404, "speaker_not_found")
        if sorted(expected_key_ids) != [key for key, _ in grants]:
            raise VoiceprintError(409, "changed")
        if grants and not sharing_consent:
            raise VoiceprintError(400, "sharing_consent_required")
        template, probe_vector = self.speaker.replacement_embeddings(clips, probe)
        threshold = self.speaker.threshold
        candidate_score = float(np.clip(template @ probe_vector, -1, 1))
        old_score = self._replacement_old_score(identifier, before, probe_vector) if diagnostics else None
        outcome = "candidate_rejected" if candidate_score < threshold else (
            "old_incomparable" if old_score is None else
            "kept_old" if old_score >= threshold and candidate_score - old_score < REPLACEMENT_IMPROVEMENT else
            "improved"
        )
        comparison = {"outcome": outcome, "old_score": None if old_score is None else round(old_score, 4),
                      "candidate_score": round(candidate_score, 4), "threshold": threshold} if diagnostics else None

        with self.store.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            current, current_grants = snapshot(db)
            if current is None or dict(current) != dict(before) or current_grants != grants:
                raise VoiceprintError(409, "changed")
            if outcome == "candidate_rejected":
                raise VoiceprintError(422, "replacement_probe_no_match", 4, replacement=comparison)
            if outcome != "kept_old":
                model = self.speaker.model_id
                nonce = os.urandom(12)
                sealed = nonce + self.speaker.cipher.encrypt(nonce, template.astype("<f4").tobytes(),
                                                            self._aad("admin", identifier, model))
                db.execute("UPDATE speaker_profiles SET model=?, sealed=? WHERE owner='admin' AND id=?",
                           (model, sealed, identifier))
        return comparison

    def check_identify(self, owner):
        with self.store.connect() as db:
            _require(db, owner)
        if not self.speaker.available:
            raise VoiceprintError(503, "unavailable")

    def identify(self, owner, raw, identifier=None, username=None, diagnostics=False):
        self.check_identify(owner)
        if identifier is not None and username is not None:
            raise VoiceprintError(400, "conflicting_speaker_target")
        if username is not None:
            username = _username(username)
        targeted = identifier is not None or username is not None
        if diagnostics and (owner != "admin" or not targeted):
            raise VoiceprintError(403, "speaker_diagnostics_not_allowed")

        def candidates(db):
            rows = self._rows(db, owner, identifier)
            return rows if username is None else [row for row in rows if _username_key(row["label"]) == username]

        with self.store.connect() as db:
            rows = candidates(db)
        if targeted and not rows:
            raise VoiceprintError(404, "speaker_not_found")
        if not rows:
            return {"status": "no_match"}
        if username is not None and len(rows) != 1:
            # Older databases allowed duplicate labels; never guess which person was meant.
            raise VoiceprintError(409, "ambiguous_speaker_username")
        try:
            sample = self.speaker.file_embedding(raw)
        except VoiceprintError as error:
            if error.reason == "too_short":
                return {"status": "too_short"}
            raise
        scores = []
        for row in rows:
            if row["model"] != self.speaker.model_id:
                raise VoiceprintError(503, "speaker_reenroll_required")
            try:
                sealed = row["sealed"]
                plain = self.speaker.cipher.decrypt(sealed[:12], sealed[12:],
                                                   self._aad(row["owner"], row["id"], row["model"]))
                template = unit(np.frombuffer(plain, dtype="<f4"))
                if template.shape != sample.shape:
                    raise ValueError()
            except Exception:
                raise VoiceprintError(503, "unavailable") from None
            scores.append((float(sample @ template), row))
        # A delete, revoke, or new grant during inference invalidates the whole comparison.
        with self.store.connect() as db:
            current = candidates(db)
        access_snapshot = lambda entries: [(row["id"], row["granted_at"], row["sealed"]) for row in entries]
        if access_snapshot(current) != access_snapshot(rows):
            raise VoiceprintError(409, "changed")
        scores.sort(key=lambda pair: pair[0], reverse=True)
        score, best = scores[0]
        threshold = self.speaker.threshold if targeted else max(GALLERY_THRESHOLD, self.speaker.threshold)
        detail = {"score": round(score, 4), "threshold": threshold} if diagnostics else {}
        if score < threshold:
            return {"status": "no_match", **detail}
        if len(scores) > 1 and score - scores[1][0] < MATCH_MARGIN:
            return {"status": "uncertain"}
        return {"status": "match", "speaker_id": best["id"], "label": best["label"],
                "username": _username_key(best["label"]), **detail}
