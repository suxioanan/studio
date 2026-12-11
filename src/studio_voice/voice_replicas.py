"""Local, consent-based replica voices, separate from speaker matching."""
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
from threading import Lock
import time
import unicodedata
from uuid import uuid4
import wave

import numpy as np
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .speaker import VoiceprintError

ROUTE = "/api/voice-replicas"
RATE = 24000
MAX_UPLOAD = 8 * 1024 * 1024
MULTIPART_LIMIT = MAX_UPLOAD + 65536
MAX_OUTPUT_TOKENS = 384
MIN_SECONDS = 3
MAX_SECONDS = 15
MAX_VOICES = 8
FILENAME = "studio-synthetic-voice.wav"


# File sizes and SHA-256 verified against repository revision 0d6bb6fe33f92d47a507e23b9148940e8366ab5b.
MODEL_FILES = {
    "config.json": (5522, "ba59b8d2d47746e844f6a96e2232a969d8d89dcc34450fbad94d912bb9ee2e27"),
    "generation_config.json": (245, "f1b90b4513f3b34c62851049e2492d7b4c5940daf1276f89c82b8ef04127f3aa"),
    "merges.txt": (1671839, "599bab54075088774b1733fde865d5bd747cbcc7a547c5bc12610e874e26f5e3"),
    "model.safetensors": (1024490700, "07dcb37b323614af64624af687876edd5c9a8b442da2a7b549d62f9ba2770ec1"),
    "model.safetensors.index.json": (77731, "86f65f69204f3fb9dc5ec22ed94da4865594c901b45d2508c60a5931d12787d4"),
    "preprocessor_config.json": (127, "efdde1022ea9d76928bf7a9cd53139138f5ba2e466e837f08f6105ab1af1c119"),
    "speech_tokenizer/config.json": (2336, "ee65bb901c876664ab8707c487157aa1a6ee57c65969b28fb5ec9dc211e68167"),
    "speech_tokenizer/configuration.json": (76, "6bc26d64eb5024b4d1dab5a52371958b429256d6c9d59787f1f5294a54e0cebd"),
    "speech_tokenizer/model.safetensors": (682293092, "836b7b357f5ea43e889936a3709af68dfe3751881acefe4ecf0dbd30ba571258"),
    "speech_tokenizer/preprocessor_config.json": (234, "fcb3805e597e786d4067706e602f6688524640f8d3396790e2e09b5942fcbdfb"),
    "tokenizer_config.json": (7344, "dc3c31c3bdaedd5016382bb3cbe07323026775ad51f5a4fb564505992ae4a670"),
    "vocab.json": (2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
}


class InMemoryReplicaForm(MultiPartParser):
    # Route-specific: the total stream cap is also below the spool rollover point.
    spool_max_size = MULTIPART_LIMIT + 1


async def read_replica_upload(request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
        raise VoiceprintError(415, "replica_invalid_upload")

    too_large = False

    async def stream():
        nonlocal too_large
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > MULTIPART_LIMIT:
                too_large = True
                # The parser closes all open parts when a multipart exception exits.
                raise MultiPartException("body too large")
            yield chunk

    parser = InMemoryReplicaForm(request.headers, stream(), max_files=1, max_fields=4, max_part_size=8192)
    try:
        form = await parser.parse()
    except MultiPartException:
        raise VoiceprintError(413 if too_large else 400,
                              "replica_upload_too_large" if too_large else "replica_invalid_upload") from None
    except BaseException:
        # A client can disconnect mid-upload; there is no completed FormData to close.
        for pending in parser._files_to_close_on_error:
            pending.close()
        raise
    try:
        expected = {"name", "transcript", "consent_kind", "consent", "file"}
        if not set(form).issubset(expected) or any(len(form.getlist(field)) > 1 for field in expected):
            raise VoiceprintError(400, "replica_invalid_upload")
        consent = form.get("consent")
        kind = form.get("consent_kind")
        if not isinstance(consent, str) or consent.lower() not in {"true", "yes", "on", "1", "t", "y"} or kind not in ("self", "authorized"):
            raise VoiceprintError(400, "replica_consent_required")
        name, transcript, audio = form.get("name"), form.get("transcript"), form.get("file")
        if not isinstance(name, str) or not isinstance(transcript, str) or not isinstance(audio, UploadFile):
            raise VoiceprintError(400, "replica_invalid_upload")
        raw = await audio.read(MAX_UPLOAD + 1)
        if len(raw) > MAX_UPLOAD:
            raise VoiceprintError(413, "replica_upload_too_large")
        if not raw:
            raise VoiceprintError(400, "replica_invalid_audio")
        return name, kind, transcript, raw
    finally:
        await form.close()


def clean(value, maximum):
    value = unicodedata.normalize("NFC", " ".join(value.split()))
    if not value or len(value) > maximum or any(unicodedata.category(c).startswith("C") for c in value):
        raise VoiceprintError(400, "replica_invalid_text")
    return value


def decode_reference(raw):
    if not raw or len(raw) > MAX_UPLOAD:
        raise VoiceprintError(400, "replica_invalid_audio")
    try:
        process = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-i", "pipe:0", "-vn",
             "-t", str(MAX_SECONDS + 1), "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise VoiceprintError(400, "replica_invalid_audio") from None
    if process.returncode or not process.stdout or len(process.stdout) % 2:
        raise VoiceprintError(400, "replica_invalid_audio")
    size = len(process.stdout) // 2
    if not MIN_SECONDS * RATE <= size <= MAX_SECONDS * RATE:
        raise VoiceprintError(400, "replica_reference_duration")
    pcm = np.frombuffer(process.stdout, dtype="<i2").astype(np.float32) / 32768
    tenth = RATE // 10
    peaks = np.sqrt(np.mean(pcm[:size // tenth * tenth].reshape(-1, tenth)**2, axis=1))
    if (peaks > .006).sum() < 15:
        raise VoiceprintError(400, "replica_reference_quiet")
    return process.stdout


def labeled_wav(samples):
    wave_out = io.BytesIO()
    with wave.open(wave_out, "wb") as output:
        output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        output.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    data = wave_out.getvalue()
    comment = b"Studio Voice: synthetic replica voice; not an original recording.\0"
    info = b"INFOICMT" + struct.pack("<I", len(comment)) + comment + b"\0" * (len(comment) % 2)
    full = data + b"LIST" + struct.pack("<I", len(info)) + info
    return full[:4] + struct.pack("<I", len(full) - 8) + full[8:]


class ReplicaEngine:
    def __init__(self, model_path, compatible, manifest=None):
        self.path = Path(model_path)
        self.compatible = compatible
        self.manifest = MODEL_FILES if manifest is None else manifest
        self.model = None
        self._model_signature = None
        self._integrity_lock = Lock()
        self._checked = None
        self._valid = False

    @staticmethod
    def _metadata(info):
        return info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _snapshot(self):
        return tuple(self._metadata((self.path / name).stat(follow_symlinks=False)) for name in self.manifest)

    def verified_snapshot(self):
        if not self.compatible or not self.manifest:
            return None
        with self._integrity_lock:
            try:
                snapshot = self._snapshot()
                if self._checked == snapshot:
                    return snapshot if self._valid else None
                self._checked = snapshot
                self._valid = False
                for (name, (size, expected)), metadata in zip(self.manifest.items(), snapshot):
                    if not stat.S_ISREG(metadata[0]) or metadata[3] != size:
                        return None
                    with os.fdopen(os.open(self.path / name, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
                        if self._metadata(os.fstat(file.fileno())) != metadata or hashlib.file_digest(file, "sha256").hexdigest() != expected:
                            return None
                        if self._metadata(os.fstat(file.fileno())) != metadata:
                            return None
                self._valid = self._snapshot() == snapshot
                return snapshot if self._valid else None
            except OSError:
                self._checked = None
                self._valid = False
                return None

    @property
    def available(self):
        return self.verified_snapshot() is not None

    def synthesize(self, pcm, transcript, content, language):
        snapshot = self.verified_snapshot()
        if snapshot is None:
            raise VoiceprintError(503, "replica_model_unavailable")
        try:
            import mlx.core as mx
            from mlx_audio.tts.utils import load_model
            if self.model is None or self._model_signature != snapshot:
                instance = load_model(str(self.path))
                if (getattr(instance.config, "tts_model_type", "") != "base"
                        or not getattr(instance.speech_tokenizer, "has_encoder", False) or instance.sample_rate != RATE):
                    raise ValueError("unexpected replica config")
                if self.verified_snapshot() != snapshot:
                    raise VoiceprintError(503, "replica_model_unavailable")
                self.model = instance
                self._model_signature = snapshot
            reference = mx.array(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
            parts = []
            size = 0
            for segment in self.model.generate(text=content, ref_audio=reference, ref_text=transcript,
                                               lang_code=language, max_tokens=MAX_OUTPUT_TOKENS, verbose=False):
                if segment.token_count >= MAX_OUTPUT_TOKENS:
                    raise VoiceprintError(422, "replica_output_limit")
                wave_part = np.asarray(segment.audio, dtype=np.float32).reshape(-1)
                size += wave_part.size
                if size > RATE * 35:
                    raise VoiceprintError(422, "replica_output_limit")
                if not np.isfinite(wave_part).all() or segment.sample_rate != RATE:
                    raise ValueError("invalid generated audio")
                parts.append(wave_part)
            if not parts or size < RATE // 4:
                raise ValueError("empty generated audio")
            return labeled_wav(np.concatenate(parts))
        except VoiceprintError:
            raise
        except Exception:
            raise VoiceprintError(503, "replica_generation_failed") from None


class VoiceReplicas:
    def __init__(self, store, engine):
        self.store = store
        self.engine = engine
        self.key_path = store.directory / "voice-replica.key"

    def cipher(self, db, *, create=False):
        if create and not self.key_path.exists():
            if db.execute("SELECT 1 FROM voice_replicas LIMIT 1").fetchone():
                raise VoiceprintError(503, "replica_key_unavailable")
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with os.fdopen(os.open(self.key_path, flags, 0o600), "wb") as file:
                    file.write(os.urandom(32))
                    file.flush()
                    os.fsync(file.fileno())
            except FileExistsError:
                pass
            except OSError:
                raise VoiceprintError(503, "replica_key_unavailable") from None
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            with os.fdopen(os.open(self.key_path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
                details = os.fstat(file.fileno())
                data = file.read(33)
            if not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077 or len(data) != 32:
                raise ValueError("unsafe private key")
            return AESGCM(data)
        except (ImportError, OSError, ValueError):
            raise VoiceprintError(503, "replica_key_unavailable") from None

    @staticmethod
    def aad(identifier):
        return f"studio-voice-replica-v1:{identifier}".encode()

    def status(self):
        with self.store.connect() as db:
            rows = [dict(row) for row in db.execute("SELECT id,name,consent_kind,created_at FROM voice_replicas ORDER BY created_at DESC")]
            retention = db.execute("SELECT value FROM settings WHERE name='save_user_audio'").fetchone()
        return {"available": self.engine.available, "can_store_reference": bool(retention and retention[0]), "voices": rows}

    def enroll(self, name, consent, kind, transcript, raw):
        if not consent or kind not in ("self", "authorized"):
            raise VoiceprintError(400, "replica_consent_required")
        if not self.engine.available:
            raise VoiceprintError(503, "replica_model_unavailable")
        name, transcript = clean(name, 60), clean(transcript, 420)
        pcm = decode_reference(raw)
        identifier, created = uuid4().hex, time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT value FROM settings WHERE name='save_user_audio'").fetchone()[0]:
                raise VoiceprintError(403, "replica_reference_storage_disabled")
            if db.execute("SELECT COUNT(*) FROM voice_replicas").fetchone()[0] >= MAX_VOICES:
                raise VoiceprintError(409, "replica_profile_limit")
            quota = db.execute("SELECT quota_mb FROM storage_policy WHERE id=1").fetchone()[0]
            if quota is not None and self.store.audio_bytes(db) + len(pcm) + len(transcript.encode()) + 64 > quota * 1024 * 1024:
                raise VoiceprintError(409, "replica_storage_quota")
            nonce = os.urandom(12)
            secret = json.dumps(transcript, ensure_ascii=False).encode() + b"\n" + pcm
            sealed = nonce + self.cipher(db, create=True).encrypt(nonce, secret, self.aad(identifier))
            db.execute("INSERT INTO voice_replicas VALUES (?,?,?,?,?)", (identifier, name, kind, created, sealed))
        return {"id": identifier, "name": name, "consent_kind": kind, "created_at": created}

    def delete(self, identifier):
        with self.store.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            if not db.execute("DELETE FROM voice_replicas WHERE id=?", (identifier,)).rowcount:
                raise VoiceprintError(404, "replica_not_found")

    def render(self, identifier, text, language):
        text = clean(text, 120)
        if not self.engine.available:
            raise VoiceprintError(503, "replica_model_unavailable")
        with self.store.connect() as db:
            row = db.execute("SELECT sealed FROM voice_replicas WHERE id=?", (identifier,)).fetchone()
            if not row:
                raise VoiceprintError(404, "replica_not_found")
            sealed = row["sealed"]
            try:
                raw = self.cipher(db).decrypt(sealed[:12], sealed[12:], self.aad(identifier))
                label, pcm = raw.split(b"\n", 1)
                transcript = json.loads(label)
            except VoiceprintError:
                raise
            except Exception:
                raise VoiceprintError(503, "replica_key_unavailable") from None
        generated = self.engine.synthesize(pcm, transcript, text, language)
        with self.store.connect() as db:
            current = db.execute("SELECT sealed FROM voice_replicas WHERE id=?", (identifier,)).fetchone()
            if not current or current["sealed"] != sealed:
                raise VoiceprintError(409, "replica_revoked_during_generation")
        return generated
