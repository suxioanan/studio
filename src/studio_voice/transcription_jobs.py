"""Persistent polling queue for bounded, local asynchronous plain transcription."""
import asyncio
import hashlib
import json
import logging
import math
import html
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
from fastapi import HTTPException

ROUTE = "/v1/audio/transcription-jobs"
MAX_BYTES = 64 * 1024 * 1024
MAX_SECONDS = 30 * 60
TOTAL_BYTES = 256 * 1024 * 1024
TTL = 86400
RATE = 16000
logger = logging.getLogger(__name__)


def enabled(db):
    return db.execute("""SELECT count(*) FROM settings WHERE value=1 AND
                       name IN ('save_user_audio','save_conversation')""").fetchone()[0] == 2


class Queue:
    def __init__(self, store):
        self.store = store
        self.folder = store.directory / "transcription-jobs"
        self.folder.mkdir(mode=0o700, exist_ok=True)

    def path(self, identifier):
        return self.folder / (identifier + ".bin")

    @staticmethod
    def require(db):
        if not enabled(db):
            raise HTTPException(403, "async_storage_disabled")

    @staticmethod
    def public(row):
        return {field: row[field] for field in
                ("id", "name", "language", "status", "done", "total", "error", "created_at", "expires_at")} | {
                    "retryable": row["status"] == "failed" and row["source_bytes"] > 0,
                }

    @staticmethod
    def owned(db, owner, identifier):
        row = db.execute("""SELECT * FROM transcription_jobs
                         WHERE owner=? AND id=? AND expires_at>?""",
                         (owner, identifier, time.time())).fetchone()
        if not row:
            raise HTTPException(404, "job_not_found")
        return row

    def submit(self, owner, raw, language, name, request_key):
        digest = hashlib.sha256(language.encode() + b"\0")
        digest.update(raw)
        signature = digest.hexdigest()
        identifier = uuid4().hex
        now = time.time()
        source = self.path(identifier)
        created = False
        try:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.require(db)
                if owner != "admin" and not db.execute(
                    "SELECT 1 FROM keys WHERE id=? UNION ALL SELECT 1 FROM integration_apps WHERE id=?",
                    (owner, owner),
                ).fetchone():
                    raise HTTPException(401, "API Key 无效或已过期")
                existing = db.execute("""SELECT * FROM transcription_jobs
                                       WHERE owner=? AND request_key=?""", (owner, request_key)).fetchone()
                if existing:
                    if existing["expires_at"] <= now:
                        raise HTTPException(409, "job_key_expired")
                    if signature != existing["signature"]:
                        raise HTTPException(409, "job_key_conflict")
                    return self.public(existing)
                if db.execute("""SELECT count(*) FROM transcription_jobs WHERE owner=?
                              AND status IN ('queued','running','cancelling')""", (owner,)).fetchone()[0] >= 4:
                    raise HTTPException(429, "job_owner_queue_full")
                count, used = db.execute("SELECT count(*), COALESCE(sum(source_bytes),0) FROM transcription_jobs").fetchone()
                if count >= 500 or used + len(raw) > TOTAL_BYTES:
                    raise HTTPException(429, "job_storage_full")
                quota = db.execute("SELECT quota_mb FROM storage_policy WHERE id=1").fetchone()[0]
                if quota is not None and self.store.audio_bytes(db) + len(raw) > quota * 1024 * 1024:
                    raise HTTPException(429, "job_storage_full")
                with os.fdopen(os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as target:
                    created = True
                    target.write(raw)
                    target.flush()
                    os.fsync(target.fileno())
                db.execute("""INSERT INTO transcription_jobs
                    (id,owner,request_key,signature,name,language,status,source_bytes,created_at,expires_at)
                    VALUES (?,?,?,?,?,?,'queued',?,?,?)""",
                    (identifier, owner, request_key, signature, name, language, len(raw), now, now + TTL))
                return self.public(self.owned(db, owner, identifier))
        except BaseException:
            if created:
                source.unlink(missing_ok=True)
            raise

    def list(self, owner):
        with self.store.connect() as db:
            self.require(db)
            return [self.public(row) for row in db.execute("""SELECT * FROM transcription_jobs
                    WHERE owner=? AND expires_at>? ORDER BY created_at DESC,id LIMIT 50""", (owner, time.time()))]

    def get(self, owner, identifier, result=False):
        with self.store.connect() as db:
            self.require(db)
            row = self.owned(db, owner, identifier)
            if not result:
                return self.public(row)
            if row["status"] != "completed":
                raise HTTPException(409, "job_result_not_ready")
            stored = json.loads(row["segments"])
            segments = [{k: row[k] for k in ("start", "end", "text")} for row in stored]
            cues = []
            modes = set()
            for segment in stored:
                if not segment["text"].strip():
                    continue
                if segment.get("cues"):
                    cues.extend(segment["cues"])
                    modes.add("model_segments")
                else:
                    cues.append({k: segment[k] for k in ("start", "end", "text")})
                    modes.add("chunk")
            timing = "mixed" if len(modes) > 1 else next(iter(modes), "none")
            return {"text": "\n".join(segment["text"] for segment in segments if segment["text"]),
                    "segments": segments, "cues": cues, "subtitle_timing": timing}

    def action(self, owner, identifier, retry):
        drop = False
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require(db)
            row = self.owned(db, owner, identifier)
            status = row["status"]
            if retry:
                if status in ("queued", "running"):
                    return self.public(row)
                if status != "failed" or not row["source_bytes"] or not self.path(identifier).is_file():
                    raise HTTPException(409, "job_not_retryable")
                if db.execute("""SELECT count(*) FROM transcription_jobs WHERE owner=?
                              AND status IN ('queued','running','cancelling')""", (owner,)).fetchone()[0] >= 4:
                    raise HTTPException(429, "job_owner_queue_full")
                db.execute("UPDATE transcription_jobs SET status='queued', error=NULL WHERE id=?", (identifier,))
            elif status == "running":
                db.execute("UPDATE transcription_jobs SET status='cancelling' WHERE id=?", (identifier,))
            elif status == "queued":
                db.execute("""UPDATE transcription_jobs SET status='cancelled', source_bytes=0,
                              segments='[]' WHERE id=?""", (identifier,))
                drop = True
            elif status not in ("cancelled", "cancelling"):
                raise HTTPException(409, "job_not_cancellable")
            response = self.public(self.owned(db, owner, identifier))
        if drop:
            self.path(identifier).unlink(missing_ok=True)
        return response

    def sweep(self, recover=False):
        with self.store.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            if recover:
                db.execute("UPDATE transcription_jobs SET status='queued' WHERE status='running'")
                db.execute("""UPDATE transcription_jobs SET status='cancelled', source_bytes=0, segments='[]'
                              WHERE status='cancelling'""")
            if enabled(db):
                db.execute("DELETE FROM transcription_jobs WHERE expires_at<=?", (time.time(),))
            else:
                db.execute("DELETE FROM transcription_jobs")
            keep = {row[0] for row in db.execute("SELECT id FROM transcription_jobs WHERE source_bytes>0")}
            for source in self.folder.glob("*.bin"):
                if source.stem not in keep:
                    source.unlink(missing_ok=True)

    def claim(self):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not enabled(db):
                return None
            row = db.execute("""SELECT * FROM transcription_jobs WHERE status='queued' AND expires_at>?
                              ORDER BY created_at,id LIMIT 1""", (time.time(),)).fetchone()
            if row:
                db.execute("UPDATE transcription_jobs SET status='running' WHERE id=?", (row["id"],))
            return row

    def running(self, identifier):
        with self.store.connect() as db:
            return enabled(db) and db.execute("""SELECT 1 FROM transcription_jobs
                    WHERE id=? AND status='running' AND expires_at>?""", (identifier, time.time())).fetchone() is not None

    def checkpoint(self, identifier, segments, total):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if enabled(db):
                db.execute("""UPDATE transcription_jobs SET segments=?, done=?, total=?
                    WHERE id=? AND status='running' AND expires_at>?""",
                    (json.dumps(segments, ensure_ascii=False), len(segments), total, identifier, time.time()))

    def finish(self, identifier, error=None, retryable=False):
        drop = False
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status, expires_at FROM transcription_jobs WHERE id=?", (identifier,)).fetchone()
            if not row:
                return
            if row["status"] == "cancelling" or row["expires_at"] <= time.time() or not enabled(db):
                db.execute("""UPDATE transcription_jobs
                              SET status='cancelled', source_bytes=0, segments='[]', error=NULL WHERE id=?""",
                           (identifier,))
                drop = True
            elif row["status"] == "running":
                db.execute("""UPDATE transcription_jobs SET status=?, error=?,
                              source_bytes=CASE WHEN ? THEN source_bytes ELSE 0 END WHERE id=?""",
                           ("failed" if error else "completed", error, bool(error and retryable), identifier))
                drop = not (error and retryable)
        if drop:
            self.path(identifier).unlink(missing_ok=True)


def decode(path: Path):
    with path.open("rb") as source:
        result = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
                                 "-i", "pipe:0", "-vn", "-t", str(MAX_SECONDS + 1), "-ac", "1",
                                 "-ar", str(RATE), "-f", "s16le", "pipe:1"],
                                stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=75)
    if result.returncode or not result.stdout or len(result.stdout) % 2:
        raise ValueError("invalid_audio")
    pcm = np.frombuffer(result.stdout, dtype="<i2")
    if pcm.size > MAX_SECONDS * RATE:
        raise ValueError("audio_too_long")
    return pcm


def boundaries(pcm):
    start = 0
    while start < pcm.size:
        end = min(pcm.size, start + 30 * RATE)
        if pcm.size > end + RATE:
            # Prefer a quiet boundary near each 30-second cut.
            step = RATE // 5
            end = min(range(end - 2 * RATE, end + RATE, step),
                      key=lambda offset: np.mean(np.abs(pcm[offset-step:offset].astype(np.float32))))
        yield start, end
        start = end


def timed_chunk(engines, values, language, start, end):
    if hasattr(engines, "transcribe_timed"):
        text, candidates = engines.transcribe_timed(values, language)
    else:
        text, candidates = engines.transcribe_samples(values, language, 0), []
    origin, limit = start / RATE, end / RATE
    cues = []
    for row in candidates:
        try:
            a, b, words = float(row["start"]), float(row["end"]), row["text"].strip()
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if not words or not math.isfinite(a) or not math.isfinite(b):
            continue
        a, b = round(max(origin, origin + a), 3), round(min(limit, origin + b), 3)
        if b > a:
            cues.append({"start": a, "end": b, "text": words})
    cues.sort(key=lambda cue: (cue["start"], cue["end"]))
    # If model timestamps lost some text, keep the complete text in one coarse block.
    normalize = lambda value: "".join(value.split())
    if normalize("".join(cue["text"] for cue in cues)) != normalize(text):
        cues = []
    return {"start": round(origin, 3), "end": round(limit, 3), "text": text, "cues": cues}


def subtitle_file(cues, kind):
    vtt = kind == "vtt"
    decimal = "." if vtt else ","
    def stamp(ms):
        return f"{ms//3600000:02d}:{ms//60000%60:02d}:{ms//1000%60:02d}{decimal}{ms%1000:03d}"

    entries = []
    for cue in cues:
        lines = [html.escape(line.strip(), quote=False) for line in cue["text"].splitlines() if line.strip()]
        if not lines:
            continue
        if cue.get("speaker"):
            lines[0] = html.escape(cue["speaker"], quote=False) + "：" + lines[0]
        start = round(cue["start"] * 1000)
        end = max(start + 1, round(cue["end"] * 1000))
        number = "" if vtt else f"{len(entries)+1}\n"
        entries.append(number + stamp(start) + " --> " + stamp(end) + "\n" + "\n".join(lines))
    return ("WEBVTT\n\n" if vtt else "") + "\n\n".join(entries) + ("\n" if entries else "")


async def work(app, queue, infer):
    await asyncio.to_thread(queue.sweep, True)
    last_sweep = time.monotonic()
    while True:
        job = None
        try:
            if time.monotonic() >= last_sweep + 30:
                await asyncio.to_thread(queue.sweep)
                last_sweep = time.monotonic()
            if app.state.engines is not None and not app.state.model_transition:
                job = await asyncio.to_thread(queue.claim)
            if job is None:
                await asyncio.sleep(.5)
                continue
            identifier = job["id"]
            pcm = await asyncio.to_thread(decode, queue.path(identifier))
            chunks = list(boundaries(pcm))
            segments = json.loads(job["segments"])
            await asyncio.to_thread(queue.checkpoint, identifier, segments, len(chunks))
            for start, end in chunks[len(segments):]:
                result = None
                while await asyncio.to_thread(queue.running, identifier):
                    try:
                        values = pcm[start:end].astype(np.float32) / 32768
                        result = await infer(SimpleNamespace(app=app), "asr_job",
                                             lambda engines: timed_chunk(engines, values, job["language"], start, end))
                        break
                    except HTTPException as error:
                        if error.status_code in (429, 503):
                            await asyncio.sleep(.5)
                        else:
                            raise
                if result is None or not await asyncio.to_thread(queue.running, identifier):
                    break
                segments.append(result)
                await asyncio.to_thread(queue.checkpoint, identifier, segments, len(chunks))
                await asyncio.sleep(.05)
            await asyncio.to_thread(queue.finish, identifier)
        except ValueError as error:
            if not job:
                raise
            reason = str(error) if str(error) in ("invalid_audio", "audio_too_long") else "job_processing_failed"
            await asyncio.to_thread(queue.finish, job["id"], reason, reason == "job_processing_failed")
        except FileNotFoundError:
            if job:
                await asyncio.to_thread(queue.finish, job["id"], "audio_unavailable")
            else:
                await asyncio.sleep(1)
        except Exception:
            logger.warning("Asynchronous transcription could not complete", exc_info=False)
            if job:
                await asyncio.to_thread(queue.finish, job["id"], "job_processing_failed", True)
            await asyncio.sleep(1)
