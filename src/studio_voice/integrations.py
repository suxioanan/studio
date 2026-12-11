"""Per-application bearer identities and bounded-overlap key rotation."""
import secrets
import time
import unicodedata
from uuid import uuid4

from fastapi import HTTPException

from .store import digest


def authenticate(db, hashed, now):
    managed = db.execute("""SELECT a.id AS owner, a.access, a.requests_per_minute, k.expires_at
        FROM integration_keys k JOIN integration_apps a ON a.id=k.application_id
        WHERE k.hash=? AND k.revoked_at IS NULL AND (k.expires_at=-1 OR k.expires_at>?)""", (hashed, now)).fetchone()
    if managed:
        return dict(managed)
    row = db.execute("""SELECT k.id AS owner, COALESCE(a.access,'none') AS access
        FROM keys k LEFT JOIN speaker_key_access a ON a.key_id=k.id WHERE k.hash=?""", (hashed,)).fetchone()
    return dict(row) if row else None


def app_access(db, owner):
    return db.execute("SELECT access FROM integration_apps WHERE id=?", (owner,)).fetchone()


class Integrations:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _app(db, app_id):
        row = db.execute("SELECT * FROM integration_apps WHERE id=?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "未找到第三方应用")
        return row

    @staticmethod
    def _issue(db, app_id, now, days):
        token = secrets.token_urlsafe(32)
        identifier = uuid4().hex
        deadline = -1 if days == -1 else now + days * 86400
        db.execute("INSERT INTO integration_keys(id,application_id,hash,created_at,expires_at) VALUES (?,?,?,?,?)",
                   (identifier, app_id, digest(token), now, deadline))
        return {"application_id": app_id, "id": identifier, "key": token, "expires_at": deadline}

    def list(self):
        with self.store.connect() as db:
            apps = [dict(row) for row in db.execute("SELECT * FROM integration_apps ORDER BY created_at DESC,id")]
            credentials = {}
            for row in db.execute("""SELECT id,application_id,created_at,expires_at,revoked_at
                    FROM integration_keys ORDER BY created_at DESC,id"""):
                credentials.setdefault(row["application_id"], []).append(dict(row))
        return [{**app, "keys": credentials.get(app["id"], [])} for app in apps]

    def create(self, name, access, requests_per_minute, days):
        name = unicodedata.normalize("NFC", name.strip())
        if not name or any(unicodedata.category(c).startswith("C") for c in name):
            raise HTTPException(400, "请输入有效的应用名称")
        app_id = "app_" + uuid4().hex
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM integration_apps WHERE name=?", (name,)).fetchone():
                raise HTTPException(409, "应用名称已存在")
            db.execute("INSERT INTO integration_apps VALUES (?,?,?,?,?)", (app_id, name, access, requests_per_minute, now))
            return self._issue(db, app_id, now, days)

    def set_limit(self, app_id, maximum):
        with self.store.connect() as db:
            if not db.execute("UPDATE integration_apps SET requests_per_minute=? WHERE id=?", (maximum, app_id)).rowcount:
                raise HTTPException(404, "未找到第三方应用")

    def rotate(self, app_id, days, grace_minutes):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._app(db, app_id)
            now = time.time()
            active = db.execute("""SELECT id,expires_at FROM integration_keys
                WHERE application_id=? AND revoked_at IS NULL AND (expires_at=-1 OR expires_at>?)""", (app_id, now)).fetchall()
            if len(active) >= 2:
                raise HTTPException(409, "当前已有两把有效密钥，请在旧密钥到期或确认撤销后再轮换")
            old_deadline = None
            if active:
                latest_allowed = now + grace_minutes * 60
                previous = active[0]["expires_at"]
                old_deadline = latest_allowed if previous == -1 else min(previous, latest_allowed)
                db.execute("UPDATE integration_keys SET expires_at=? WHERE id=?", (old_deadline, active[0]["id"]))
            return {**self._issue(db, app_id, now, days), "previous_expires_at": old_deadline}

    def revoke(self, app_id, key_id):
        with self.store.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            if not db.execute("""UPDATE integration_keys SET revoked_at=COALESCE(revoked_at,?),hash=NULL
                    WHERE application_id=? AND id=?""", (time.time(), app_id, key_id)).rowcount:
                raise HTTPException(404, "未找到该应用的密钥")
