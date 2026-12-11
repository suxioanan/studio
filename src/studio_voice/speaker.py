"""Local, opt-in speaker embeddings and encrypted one-person verification."""
import asyncio
import hashlib
import logging
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import BoundedSemaphore
from subprocess import TimeoutExpired

import numpy as np

SAMPLE_RATE = 16000
ENROLLMENT_COUNT = 3
MAX_FILE_SECONDS = 20
MAX_REALTIME_SECONDS = 12
VOICEPRINT_UPLOAD_BYTES = 4 * 1024 * 1024
logger = logging.getLogger(__name__)


class VoiceprintError(Exception):
    def __init__(self, status_code, reason, sample_index=None, *, voiced_seconds=None, minimum_seconds=None,
                 sample_issues=None, replacement=None):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason
        self.sample_index = sample_index
        self.voiced_seconds = voiced_seconds
        self.minimum_seconds = minimum_seconds
        self.sample_issues = sample_issues
        self.replacement = replacement


def unit(vector):
    value = np.asarray(vector, dtype=np.float32)
    norm = np.linalg.norm(value)
    if value.ndim != 1 or not value.size or not np.all(np.isfinite(value)) or not np.isfinite(norm) or norm <= 1e-8:
        raise ValueError("声纹特征无效")
    return value / norm


def read_key(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("sealing key must be a private file owned by the service account")
        value = f.read(33)
    if len(value) != 32:
        raise ValueError("sealing key must contain 32 raw bytes")
    return value


class CampPlus:
    def __init__(self, path):
        from sherpa_onnx import SpeakerEmbeddingExtractor, SpeakerEmbeddingExtractorConfig

        with path.open("rb") as model:
            self.fingerprint = hashlib.file_digest(model, "sha256").hexdigest()
        config = SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=1, provider="cpu")
        if not config.validate():
            raise ValueError("invalid speaker model")
        self.extractor = SpeakerEmbeddingExtractor(config)
        if not 16 <= self.extractor.dim <= 4096:
            raise ValueError("invalid speaker model dimension")

    def __call__(self, samples):
        stream = self.extractor.create_stream()
        stream.accept_waveform(SAMPLE_RATE, np.asarray(samples, dtype=np.float32).tolist())
        stream.input_finished()
        if not self.extractor.is_ready(stream):
            raise VoiceprintError(400, "too_short")
        return unit(self.extractor.compute(stream))


class SpeakerService:
    def __init__(self, store, *, embed=None, detect=None, decode=None, cipher=None,
                 model_id="", threshold=.75):
        self.store = store
        self.embed = embed
        self.detect = detect
        self.decode = decode
        self.cipher = cipher
        self.model_id = model_id
        self.threshold = threshold
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio-speaker")
        self.slots = BoundedSemaphore(3)
        self.plan_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio-diarization")
        self.plan_slot = BoundedSemaphore(1)
        self.diarizer_embed = embed
        self.diarizer_detect = detect

    @property
    def engine_available(self):
        return self.embed is not None and self.detect is not None and self.decode is not None

    def configure(self, vad_path):
        path = os.environ.get("STUDIO_SPEAKER_MODEL")
        if not path:
            return
        try:
            from .engines import Engines, detect_pcm_regions
            import onnxruntime as ort

            threshold = float(os.environ.get("STUDIO_SPEAKER_THRESHOLD", ".75"))
            if not np.isfinite(threshold) or not .5 <= threshold <= .98:
                raise ValueError("speaker threshold outside configured range")
            embed = CampPlus(Path(path))
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            vad = ort.InferenceSession(str(vad_path), sess_options=opts, providers=["CPUExecutionProvider"])
            self.threshold = threshold
            self.model_id = embed.fingerprint
            self.detect = lambda samples: detect_pcm_regions(vad, samples)
            self.decode = Engines.decode
            self.embed = embed
            # File analysis uses separate model sessions so it cannot stall live speaker checks.
            self.diarizer_embed = CampPlus(Path(path))
            diarizer_vad = ort.InferenceSession(str(vad_path), sess_options=opts, providers=["CPUExecutionProvider"])
            self.diarizer_detect = lambda samples: detect_pcm_regions(diarizer_vad, samples)
        except Exception:
            logger.warning("Speaker engine unavailable; check local model, Silero VAD and speaker dependencies")
            if not self.engine_available:
                return
        if key_path := os.environ.get("STUDIO_SPEAKER_KEY_FILE"):
            try:
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                self.cipher = AESGCM(read_key(key_path))
            except Exception:
                logger.warning("Voiceprints disabled; check the private 32-byte encryption key and dependencies")
        logger.info("Local speaker engine loaded: verification=%s, diarization=%s",
                    self.available, self.diarizer_embed is not None and self.diarizer_detect is not None)

    async def run(self, operation, *args):
        return await self._run(self.pool, self.slots, operation, *args)

    async def run_plan(self, operation, *args):
        return await self._run(self.plan_pool, self.plan_slot, operation, *args)

    async def _run(self, pool, slots, operation, *args):
        if not slots.acquire(blocking=False):
            raise VoiceprintError(429, "busy")

        def wrapped():
            try:
                return operation(*args)
            finally:
                slots.release()

        try:
            future = asyncio.get_running_loop().run_in_executor(pool, wrapped)
        except Exception:
            slots.release()
            raise
        # Cancellation of the HTTP/WS waiter must not free capacity before the real work ends.
        future.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        return await asyncio.shield(future)

    def close(self):
        self.pool.shutdown()
        self.plan_pool.shutdown()

    @property
    def available(self):
        return self.engine_available and self.cipher is not None

    def status(self, owner):
        row = self.store.voiceprint(owner)
        return {
            "available": self.available,
            "enrolled": bool(row and row["sealed"] is not None),
        }

    @staticmethod
    def _aad(owner, model):
        return f"studio-voiceprint-v1:{owner}:{model}".encode()

    def _voice(self, samples, seconds):
        samples = np.asarray(samples, dtype=np.float32)
        if (samples.ndim != 1 or not samples.size or not np.all(np.isfinite(samples))
                or samples.size > MAX_FILE_SECONDS * SAMPLE_RATE):
            raise VoiceprintError(400, "invalid_audio")
        regions = self.detect(samples)
        voiced = []
        end_before = 0
        for region in regions:
            start = max(end_before, int(round(region["start"] * SAMPLE_RATE)))
            end = min(samples.size, int(round(region["end"] * SAMPLE_RATE)))
            if end > start:
                voiced.append(samples[start:end])
                end_before = end
        voiced_seconds = sum(chunk.size for chunk in voiced) / SAMPLE_RATE
        if voiced_seconds < seconds:
            raise VoiceprintError(400, "too_short", voiced_seconds=voiced_seconds, minimum_seconds=seconds)
        speech = np.concatenate(voiced)
        if np.sqrt(np.mean(speech ** 2)) < 0.004:
            raise VoiceprintError(400, "too_short", voiced_seconds=0.0, minimum_seconds=seconds)
        return speech

    def _decode(self, raw):
        from .engines import AudioDurationError

        try:
            return self.decode(raw, max_seconds=MAX_FILE_SECONDS)
        except AudioDurationError:
            raise VoiceprintError(400, "too_long") from None
        except (ValueError, AssertionError, TimeoutError, TimeoutExpired):
            raise VoiceprintError(400, "invalid_audio") from None

    def enroll(self, owner, clips):
        if not self.available:
            raise VoiceprintError(503, "unavailable")
        if len(clips) != ENROLLMENT_COUNT:
            raise VoiceprintError(400, "sample_count")
        before = self.store.voiceprint(owner)
        expected = before["revision"] if before else None
        template = self.build_template(clips)
        nonce = os.urandom(12)
        sealed = nonce + self.cipher.encrypt(nonce, template, self._aad(owner, self.model_id))
        if not self.store.write_voiceprint(owner, self.model_id, sealed, expected):
            raise VoiceprintError(409, "changed")
        return self.status(owner)

    @staticmethod
    def _sample_issue(index, error):
        issue = {"sample_index": index, "reason": error.reason}
        if error.voiced_seconds is not None and error.minimum_seconds is not None:
            issue.update(voiced_seconds=round(error.voiced_seconds, 2), minimum_seconds=error.minimum_seconds)
        return issue

    def _template_and_fingerprints(self, clips):
        if not self.available:
            raise VoiceprintError(503, "unavailable")
        if len(clips) != ENROLLMENT_COUNT:
            raise VoiceprintError(400, "sample_count")
        seen = set()
        vectors = []
        errors = []
        for index, clip in enumerate(clips, 1):
            try:
                piece = self._voice(self._decode(clip), 2.0)
                fingerprint = hashlib.sha256(piece.tobytes()).digest()
                if fingerprint in seen:
                    raise VoiceprintError(400, "duplicate_samples")
                seen.add(fingerprint)
                vectors.append(unit(self.embed(piece)))
            except VoiceprintError as error:
                errors.append((index, error))
            except ValueError:
                errors.append((index, VoiceprintError(400, "invalid_audio")))
        if errors:
            first, error = errors[0]
            raise VoiceprintError(error.status_code, error.reason, first,
                                  sample_issues=[self._sample_issue(index, item) for index, item in errors])
        if len({vector.shape for vector in vectors}) != 1:
            raise VoiceprintError(503, "unavailable")
        pairs = [(i, j) for i, a in enumerate(vectors) for j, b in enumerate(vectors[:i]) if float(a @ b) >= .55]
        if len(pairs) != 3:
            # Only call out one recording if the other two agree and both comparisons
            # against it fail. Otherwise a particular recording cannot be blamed.
            if len(pairs) == 1:
                outlier = next(i + 1 for i in range(ENROLLMENT_COUNT) if i not in pairs[0])
                error = VoiceprintError(400, "inconsistent_samples")
                raise VoiceprintError(400, error.reason, outlier,
                                      sample_issues=[self._sample_issue(outlier, error)])
            raise VoiceprintError(400, "inconsistent_samples")
        return unit(np.stack(vectors).mean(0)), seen

    def build_template(self, clips):
        template, _ = self._template_and_fingerprints(clips)
        return template.astype("<f4").tobytes()

    def replacement_embeddings(self, clips, probe):
        template, seen = self._template_and_fingerprints(clips)
        index = ENROLLMENT_COUNT + 1
        try:
            speech = self._voice(self._decode(probe), 2.0)
            if hashlib.sha256(speech.tobytes()).digest() in seen:
                raise VoiceprintError(400, "duplicate_probe")
            test = unit(self.embed(speech))
            if test.shape != template.shape:
                raise VoiceprintError(400, "invalid_audio")
        except VoiceprintError as error:
            raise VoiceprintError(error.status_code, error.reason, index,
                                  sample_issues=[self._sample_issue(index, error)]) from None
        except ValueError:
            error = VoiceprintError(400, "invalid_audio")
            raise VoiceprintError(400, error.reason, index,
                                  sample_issues=[self._sample_issue(index, error)]) from None
        return template, test

    def file_embedding(self, raw):
        return unit(self.embed(self._voice(self._decode(raw), 1.2)))

    def verify(self, owner, raw):
        return self._verify(owner, lambda: self._decode(raw))

    def verify_pcm(self, owner, raw):
        if len(raw) % 2:
            raise VoiceprintError(400, "invalid_audio")
        if len(raw) > MAX_REALTIME_SECONDS * SAMPLE_RATE * 2:
            raise VoiceprintError(400, "invalid_audio")
        return self._verify(owner, lambda: np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768)

    def _verify(self, owner, read):
        if not self.available:
            raise VoiceprintError(503, "unavailable")
        row = self.store.voiceprint(owner)
        if not row or row["sealed"] is None:
            raise VoiceprintError(409, "not_enrolled")
        if row["model"] != self.model_id:
            raise VoiceprintError(409, "not_enrolled")
        sealed = row["sealed"]
        try:
            data = self.cipher.decrypt(sealed[:12], sealed[12:], self._aad(owner, row["model"]))
            template = unit(np.frombuffer(data, dtype="<f4"))
        except Exception:
            raise VoiceprintError(503, "unavailable") from None

        try:
            sample = unit(self.embed(self._voice(read(), 1.2)))
        except VoiceprintError as error:
            if error.reason == "too_short":
                return {"status": "too_short"}
            raise
        current = self.store.voiceprint(owner)
        if not current or current["revision"] != row["revision"]:
            raise VoiceprintError(409, "not_enrolled")
        if sample.shape != template.shape:
            raise VoiceprintError(503, "unavailable")
        return {"status": "match" if float(sample @ template) >= self.threshold else "no_match"}

    def delete(self, owner):
        self.store.delete_voiceprint(owner)
        return self.status(owner)
