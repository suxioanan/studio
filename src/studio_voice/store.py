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
                CREATE TABLE IF NOT EXISTS voice_replicas (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, consent_kind TEXT NOT NULL CHECK(consent_kind IN ('self','authorized')),
                    created_at REAL NOT NULL, sealed BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transcription_jobs (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_key TEXT NOT NULL, signature TEXT NOT NULL,
                    name TEXT NOT NULL, language TEXT NOT NULL, status TEXT NOT NULL, source_bytes INTEGER NOT NULL,
                    created_at REAL NOT NULL, expires_at REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0,
                    total INTEGER, error TEXT, segments TEXT NOT NULL DEFAULT '[]', UNIQUE(owner, request_key)
                );
                CREATE INDEX IF NOT EXISTS transcription_job_work ON transcription_jobs(status, created_at);
                CREATE TABLE IF NOT EXISTS subtitle_versions (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL, version INTEGER NOT NULL,
                    created_at REAL NOT NULL, restored_from TEXT, cues TEXT NOT NULL,
                    UNIQUE(job_id, version)
                );
                CREATE TABLE IF NOT EXISTS subtitle_publications (
                    job_id TEXT NOT NULL, recipient TEXT NOT NULL, version_id TEXT NOT NULL, published_at REAL NOT NULL,
                    PRIMARY KEY(job_id, recipient)
                );
                CREATE TRIGGER IF NOT EXISTS purge_subtitles_with_job AFTER DELETE ON transcription_jobs
                BEGIN
                    DELETE FROM subtitle_publications WHERE job_id=OLD.id;
                    DELETE FROM subtitle_versions WHERE job_id=OLD.id;
                END;
                CREATE TABLE IF NOT EXISTS integration_apps (
                    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                    access TEXT NOT NULL CHECK(access IN ('none','identify','manage','all')),
                    requests_per_minute INTEGER NOT NULL CHECK(requests_per_minute=-1 OR requests_per_minute BETWEEN 1 AND 600),
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS integration_keys (
                    id TEXT PRIMARY KEY, application_id TEXT NOT NULL, hash TEXT UNIQUE,
                    created_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL,
                    FOREIGN KEY(application_id) REFERENCES integration_apps(id)
                );
                CREATE INDEX IF NOT EXISTS integration_key_application ON integration_keys(application_id);
                CREATE TABLE IF NOT EXISTS speaker_key_access (
                    key_id TEXT PRIMARY KEY, access TEXT NOT NULL CHECK(access IN ('identify','manage','all'))
                );
                CREATE TABLE IF NOT EXISTS speaker_profiles (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, label TEXT NOT NULL,
                    created_at REAL NOT NULL, model TEXT NOT NULL, sealed BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS speaker_profiles_owner ON speaker_profiles(owner);
                CREATE TABLE IF NOT EXISTS speaker_profile_grants (
                    profile_id TEXT NOT NULL, key_id TEXT NOT NULL, consent_at REAL NOT NULL,
                    PRIMARY KEY(profile_id, key_id)
                );
                CREATE INDEX IF NOT EXISTS speaker_profile_grants_key ON speaker_profile_grants(key_id);
                CREATE TABLE IF NOT EXISTS voiceprints (
                    owner TEXT PRIMARY KEY, revision TEXT NOT NULL, model TEXT, sealed BLOB
                );
                CREATE TABLE IF NOT EXISTS metrics (
                    kind TEXT, created REAL, latency REAL, ok INTEGER
                );
            """)

            # Extend the SQLite CHECK constraint without changing existing key scopes.
            db.execute("BEGIN IMMEDIATE")
            app_schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='integration_apps'").fetchone()[0]
            if "requests_per_minute=-1" not in app_schema:
                # Keep the final table name so credential and grant references stay valid.
                db.execute("""CREATE TABLE integration_apps_new (
                    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                    access TEXT NOT NULL CHECK(access IN ('none','identify','manage','all')),
                    requests_per_minute INTEGER NOT NULL CHECK(requests_per_minute=-1 OR requests_per_minute BETWEEN 1 AND 600),
                    created_at REAL NOT NULL
                )""")
                db.execute("INSERT INTO integration_apps_new SELECT id,name,access,requests_per_minute,created_at FROM integration_apps")
                db.execute("DROP TABLE integration_apps")
                db.execute("ALTER TABLE integration_apps_new RENAME TO integration_apps")
            schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='speaker_key_access'").fetchone()[0]
            if "'all'" not in schema:
                db.execute("ALTER TABLE speaker_key_access RENAME TO speaker_key_access_before_all")
                db.execute("""CREATE TABLE speaker_key_access (
                    key_id TEXT PRIMARY KEY, access TEXT NOT NULL CHECK(access IN ('identify','manage','all'))
                )""")
                db.execute("INSERT INTO speaker_key_access SELECT key_id, access FROM speaker_key_access_before_all")
                db.execute("DROP TABLE speaker_key_access_before_all")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def voiceprint(self, owner):
        with self.connect() as db:
            return db.execute(
                "SELECT revision,model,sealed FROM voiceprints WHERE owner=?", (owner,),
            ).fetchone()

    def write_voiceprint(self, owner, model, sealed, expected):
        with self.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            if owner != "admin" and not db.execute(
                "SELECT 1 FROM keys WHERE id=? UNION ALL SELECT 1 FROM integration_apps WHERE id=?", (owner, owner),
            ).fetchone():
                return False
            current = db.execute("SELECT revision FROM voiceprints WHERE owner=?", (owner,)).fetchone()
            if (current["revision"] if current else None) != expected:
                return False
            db.execute('''INSERT INTO voiceprints VALUES (?,?,?,?)
                ON CONFLICT(owner) DO UPDATE SET revision=excluded.revision,model=excluded.model,sealed=excluded.sealed''',
                (owner, uuid4().hex, model, sealed))
            return True

    def delete_voiceprint(self, owner):
        with self.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute('''INSERT INTO voiceprints VALUES (?,?,NULL,NULL)
                ON CONFLICT(owner) DO UPDATE SET revision=excluded.revision,model=NULL,sealed=NULL''',
                (owner, uuid4().hex))

    def revoke_key(self, owner):
        with self.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM keys WHERE id=?", (owner,))
            db.execute("DELETE FROM transcription_jobs WHERE owner=?", (owner,))
            db.execute("DELETE FROM voiceprints WHERE owner=?", (owner,))
            db.execute("DELETE FROM speaker_profile_grants WHERE key_id=? OR profile_id IN "
                       "(SELECT id FROM speaker_profiles WHERE owner=?)", (owner, owner))
            db.execute("DELETE FROM speaker_profiles WHERE owner=?", (owner,))
            db.execute("DELETE FROM speaker_key_access WHERE key_id=?", (owner,))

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
        size = db.execute("SELECT COALESCE(sum(source_bytes),0) FROM transcription_jobs").fetchone()[0]
        size += db.execute("SELECT COALESCE(sum(length(sealed)),0) FROM voice_replicas").fetchone()[0]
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
