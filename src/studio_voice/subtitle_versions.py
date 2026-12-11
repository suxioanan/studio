"""Versioned subtitle drafts and explicitly published snapshots."""
import json
import time
from typing import Annotated
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

from .transcription_jobs import Queue

ADMIN_ROUTE = "/api/transcription-jobs"
MAX_BODY = 768 * 1024
MAX_VERSIONS = 30
VersionId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class Cue(BaseModel):
    start: float = Field(ge=0, le=1800, allow_inf_nan=False)
    end: float = Field(gt=0, le=1800, allow_inf_nan=False)
    text: str = Field(max_length=2000)
    speaker: str = Field(default="", pattern=r"^(?:说话人 [1-8])?$")

    @model_validator(mode="after")
    def span(self):
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class VersionBase(BaseModel):
    base_version: VersionId | None


class Draft(VersionBase):
    cues: list[Cue] = Field(max_length=2000)


class Publication(BaseModel):
    version_id: VersionId


class Subtitles:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _job(db, job):
        Queue.require(db)
        row = Queue.owned(db, "admin", job)
        if row["status"] != "completed":
            raise HTTPException(409, "job_result_not_ready")
        return row

    @staticmethod
    def _version(db, job, version):
        row = db.execute("SELECT * FROM subtitle_versions WHERE job_id=? AND id=?", (job, version)).fetchone()
        if row is None:
            raise HTTPException(404, "subtitle_version_not_found")
        return row

    @staticmethod
    def _view(row, content=False):
        result = {name: row[name] for name in ("id", "version", "created_at", "restored_from")}
        if content:
            result["cues"] = json.loads(row["cues"])
        return result

    def list(self, job):
        with self.store.connect() as db:
            self._job(db, job)
            versions = db.execute("""SELECT id,version,created_at,restored_from FROM subtitle_versions
                                  WHERE job_id=? ORDER BY version DESC""", (job,)).fetchall()
            grants = db.execute("""SELECT recipient,version_id,published_at FROM subtitle_publications
                                WHERE job_id=? ORDER BY published_at DESC""", (job,)).fetchall()
            apps = db.execute("""SELECT id,name FROM integration_apps WHERE access IN ('none','all')
                              ORDER BY name""").fetchall()
            return {"versions": [self._view(row) for row in versions], "publications": list(map(dict, grants)),
                    "applications": list(map(dict, apps))}

    def get(self, job, version):
        with self.store.connect() as db:
            self._job(db, job)
            return self._view(self._version(db, job, version), True)

    def save(self, job, expected, cues=None, restored_from=None):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._job(db, job)
            existing = db.execute("""SELECT id,version,cues FROM subtitle_versions
                                  WHERE job_id=? ORDER BY version DESC LIMIT 1""", (job,)).fetchone()
            if expected != (existing["id"] if existing else None):
                raise HTTPException(409, "subtitle_version_changed")
            if restored_from:
                encoded = self._version(db, job, restored_from)["cues"]
            else:
                if sum(len(cue.text) for cue in cues) > 100000:
                    raise HTTPException(413, "subtitle_text_limit")
                encoded = json.dumps([cue.model_dump() for cue in cues], ensure_ascii=False, separators=(",", ":"))
                if len(encoded.encode()) > MAX_BODY:
                    raise HTTPException(413, "subtitle_text_limit")
            if existing and not restored_from and encoded == existing["cues"]:
                return self._view(self._version(db, job, existing["id"]), True)
            number = (existing["version"] if existing else 0) + 1
            if number > MAX_VERSIONS:
                raise HTTPException(409, "subtitle_version_limit")
            identifier = uuid4().hex
            db.execute("INSERT INTO subtitle_versions VALUES (?,?,?,?,?,?)",
                       (identifier, job, number, time.time(), restored_from, encoded))
            return self._view(self._version(db, job, identifier), True)

    def publish(self, job, recipient, version):
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._job(db, job)
            if not db.execute("SELECT 1 FROM integration_apps WHERE id=? AND access IN ('none','all')",
                              (recipient,)).fetchone():
                raise HTTPException(404, "subtitle_application_not_found")
            row = self._version(db, job, version)
            if not any(cue["text"].strip() for cue in json.loads(row["cues"])):
                raise HTTPException(422, "subtitle_empty")
            db.execute("""INSERT INTO subtitle_publications VALUES (?,?,?,?)
                       ON CONFLICT(job_id,recipient) DO UPDATE SET version_id=excluded.version_id,
                       published_at=excluded.published_at""", (job, recipient, version, now))
        return {"recipient": recipient, "version_id": version, "published_at": now}

    def revoke(self, job, recipient):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._job(db, job)
            db.execute("DELETE FROM subtitle_publications WHERE job_id=? AND recipient=?", (job, recipient))

    def shared(self, job, owner):
        with self.store.connect() as db:
            Queue.require(db)
            row = db.execute("""SELECT v.id,v.version,v.cues,p.published_at,t.expires_at
                FROM subtitle_publications p
                JOIN subtitle_versions v ON v.id=p.version_id AND v.job_id=p.job_id
                JOIN transcription_jobs t ON t.id=p.job_id
                WHERE p.job_id=? AND p.recipient=? AND t.status='completed' AND t.expires_at>?""",
                (job, owner, time.time())).fetchone()
            if row is None:
                raise HTTPException(404, "published_subtitle_not_found")
            cues = sorted((cue for cue in json.loads(row["cues"]) if cue["text"].strip()),
                          key=lambda cue: (cue["start"], cue["end"]))
            return {"version_id": row["id"], "version": row["version"], "published_at": row["published_at"],
                    "expires_at": row["expires_at"], "text": "\n".join(cue["text"] for cue in cues), "cues": cues}
