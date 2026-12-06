import hashlib
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4


DEFAULT_REPLY_VOICE = "zf_xiaobei"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Store:
    def __init__(self, directory):
        self.directory = directory
        self.database = directory / "database/studio.db"
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS admin (id INTEGER PRIMARY KEY CHECK(id=1), hash TEXT);
                CREATE TABLE IF NOT EXISTS sessions (hash TEXT PRIMARY KEY, expires REAL);
                CREATE TABLE IF NOT EXISTS keys (id TEXT PRIMARY KEY, name TEXT, hash TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value INTEGER);
                INSERT OR IGNORE INTO settings VALUES ('save_user_audio',1), ('save_conversation',1);
                CREATE TABLE IF NOT EXISTS reply_voice (
                    id INTEGER PRIMARY KEY CHECK(id=1), voice TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS history (
                    id TEXT PRIMARY KEY, owner TEXT, kind TEXT, created REAL,
                    text TEXT, path TEXT
                );
                CREATE INDEX IF NOT EXISTS history_created ON history(created);
                CREATE TABLE IF NOT EXISTS storage_policy (
                    id INTEGER PRIMARY KEY CHECK(id=1), retention_days INTEGER, quota_mb INTEGER
                );
                INSERT OR IGNORE INTO storage_policy (id) VALUES (1);
                CREATE TABLE IF NOT EXISTS pending_file_deletions (path TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS metrics (
                    kind TEXT, created REAL, latency REAL, ok INTEGER
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def get_reply_voice(self):
        with self.connect() as db:
            row = db.execute("SELECT voice FROM reply_voice WHERE id=1").fetchone()
            return row["voice"] if row else DEFAULT_REPLY_VOICE

    def set_reply_voice(self, voice):
        with self.connect() as db:
            db.execute("""INSERT INTO reply_voice VALUES (1,?)
                          ON CONFLICT(id) DO UPDATE SET voice=excluded.voice""", (voice,))

    def policy(self):
        with self.connect() as db:
            policy = dict(db.execute("SELECT retention_days,quota_mb FROM storage_policy WHERE id=1").fetchone())
            policy["audio_bytes"] = self.audio_bytes(db)
            return policy

    def audio_bytes(self, db):
        size = 0
        for (filename,) in db.execute(
            "SELECT path FROM history WHERE path IS NOT NULL UNION SELECT path FROM pending_file_deletions"
        ):
            try:
                size += self.audio_path(filename).stat().st_size
            except FileNotFoundError:
                continue
        return size

    def audio_path(self, filename):
        path = Path(filename).resolve()
        if not any(path.is_relative_to(self.directory / folder) for folder in ("recordings", "synthesized")):
            raise ValueError("音频路径超出存储目录")
        return path

    def set_policy(self, retention_days, quota_mb):
        with self.connect() as db:
            db.execute("UPDATE storage_policy SET retention_days=?,quota_mb=? WHERE id=1",
                       (retention_days, quota_mb))

    def prune(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            days = db.execute("SELECT retention_days FROM storage_policy WHERE id=1").fetchone()[0]
            removed = 0
            if days is not None:
                cutoff = time.time() - days * 86400
                db.execute("""INSERT OR IGNORE INTO pending_file_deletions
                              SELECT path FROM history WHERE created<? AND path IS NOT NULL""", (cutoff,))
                removed = db.execute("DELETE FROM history WHERE created<?", (cutoff,)).rowcount
        self.flush_deleted_audio()
        return removed

    def flush_deleted_audio(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for (filename,) in db.execute("SELECT path FROM pending_file_deletions").fetchall():
                self.audio_path(filename).unlink(missing_ok=True)
                db.execute("DELETE FROM pending_file_deletions WHERE path=?", (filename,))

    def save(self, owner, kind, text, audio):
        path = None
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                settings = dict(db.execute("SELECT name,value FROM settings"))
                text = text if settings["save_conversation"] else None
                save_audio = settings["save_user_audio" if kind == "asr" else "save_conversation"]
                quota = db.execute("SELECT quota_mb FROM storage_policy WHERE id=1").fetchone()[0]
                if save_audio and quota is not None:
                    save_audio = self.audio_bytes(db) + len(audio) <= quota * 1024 * 1024
                if text is None and not save_audio:
                    return
                identifier = uuid4().hex
                if save_audio:
                    folder = "recordings" if kind == "asr" else "synthesized"
                    suffix = ".bin" if kind == "asr" else ".wav"
                    path = self.directory / folder / datetime.now().strftime("%Y/%m/%d") / (identifier + suffix)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as output:
                        output.write(audio)
                db.execute("INSERT INTO history VALUES (?,?,?,?,?,?)",
                           (identifier, owner, kind, time.time(), text, str(path) if path else None))
        except BaseException:
            if path:
                path.unlink(missing_ok=True)
            raise
