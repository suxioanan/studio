import asyncio
from base64 import b64encode
import hmac
import ipaddress
import logging
import os
import re
import unicodedata
import secrets
import time
from threading import Event, Lock
from subprocess import TimeoutExpired
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WorkerTimeout
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4
from urllib.parse import unquote

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr

from .backends import installed_voices
from .runtime import Runtime
from .sample import read_smoke_sample
from .engines import ASR, TTS, Engines
from .store import DEFAULT_REPLY_VOICE, Store, digest
from .realtime import llm_config, realtime
from .speaker import SpeakerService, VoiceprintError, VOICEPRINT_UPLOAD_BYTES
from .speaker_profiles import MAX_GRANTS, PROFILE_ROUTE, SpeakerProfiles
from .speaker_api_metrics import IdentifyAPIMetrics
from .integrations import Integrations, authenticate
from .voice_commands import (MAX_COMMAND_BYTES, ROUTE as COMMAND_ROUTE, local_clock_answer,
                             transcribe as transcribe_voice_command)
from .voice_weather import lookup_weather
from .subtitle_versions import ADMIN_ROUTE as SUBTITLE_ROUTE, MAX_BODY as SUBTITLE_MAX_BODY, Draft, Publication, Subtitles, VersionBase
from .voice_replicas import (FILENAME as REPLICA_FILENAME, ROUTE as REPLICA_ROUTE,
                             MULTIPART_LIMIT as REPLICA_MULTIPART_LIMIT, ReplicaEngine, VoiceReplicas, read_replica_upload)
from .transcription_jobs import Queue as TranscriptionQueue, ROUTE as JOB_ROUTE, MAX_BYTES as JOB_MAX_BYTES, work as work_transcription_jobs, subtitle_file

ROOT = Path(__file__).resolve().parents[2]
COOKIE = "studio_session"
HTTPS_COOKIE = "__Host-studio_session"
MAX_UPLOAD = 100 * 1024 * 1024
SPEAKER_IDENTIFY_ROUTE = PROFILE_ROUTE + "/identify"
ACTOR_RATE_LIMIT_REQUESTS = 60
RATE_LIMIT_WINDOW_SECONDS = 60
passwords = PasswordHasher()
logger = logging.getLogger(__name__)


def session_cookie(connection):
    return HTTPS_COOKIE if connection.url.scheme in {"https", "wss"} else COOKIE


def warm_engines(engines):
    audio = engines.synthesize("你好。", "zf_xiaobei", "z", 1.1)
    fixture = read_smoke_sample(ROOT / "data/samples/zh-smoke.wav")
    engines.transcribe(fixture or audio, "zh", 0)


def load_engines():
    engines = Engines(ROOT / "models")
    warm_engines(engines)
    return engines


@asynccontextmanager
async def lifespan(app):
    os.umask(0o077)
    app.state.runtime = Runtime.detect()
    app.state.runtime.check_cuda()
    store = Store(Path(os.environ.get("STUDIO_DATA", ROOT / "data")).resolve())
    app.state.store = store
    app.state.transcription_jobs = TranscriptionQueue(store)
    replica_path = ROOT / "models/tts/qwen3-tts-0.6b-base-4bit"
    app.state.voice_replicas = VoiceReplicas(store, ReplicaEngine(
        replica_path, app.state.runtime.platform == "mac" and app.state.runtime.gpu_enabled,
    ))
    app.state.replica_lock = asyncio.Lock()
    app.state.speaker = SpeakerService(store)
    app.state.profiles = SpeakerProfiles(app.state.speaker)
    app.state.diarization_lock = asyncio.Lock()
    app.state.pending = 0
    app.state.pending_lock = Lock()
    app.state.pool = ThreadPoolExecutor(max_workers=1)
    app.state.confirmation_pool = (
        ThreadPoolExecutor(max_workers=1) if app.state.runtime.platform == "linux" else None
    )
    app.state.engines = None
    app.state.model_transition = True
    loop = asyncio.get_running_loop()

    async def initialize():
        try:
            app.state.engines = await loop.run_in_executor(app.state.pool, load_engines)
        except Exception:
            logger.exception("Model initialization failed")
        finally:
            app.state.model_transition = False

    async def cleanup():
        while True:
            try:
                await asyncio.to_thread(store.prune)
            except Exception:
                logger.exception("History cleanup failed")
            await asyncio.sleep(3600)

    task = asyncio.create_task(initialize())
    speaker_task = asyncio.create_task(app.state.speaker.run(
        app.state.speaker.configure, ROOT / "models/vad/silero-vad.onnx",
    ))
    cleanup_task = asyncio.create_task(cleanup())
    job_worker = asyncio.create_task(work_transcription_jobs(app, app.state.transcription_jobs, infer))
    try:
        yield
    finally:
        cleanup_task.cancel()
        job_worker.cancel()
        await asyncio.gather(cleanup_task, job_worker, return_exceptions=True)
        await task
        await speaker_task
        app.state.speaker.close()
        app.state.pool.shutdown()
        if app.state.confirmation_pool:
            app.state.confirmation_pool.shutdown()


app = FastAPI(title="Studio Voice", version="1.1.0", lifespan=lifespan, docs_url=None, openapi_url=None)
app.state.speaker_identify_metrics = IdentifyAPIMetrics()
limits = defaultdict(deque)
limit_lock = Lock()


def limit(key, maximum):
    with limit_lock:
        check_limit(key, maximum)


def check_limit(key, maximum):
    now = time.monotonic()
    if len(limits) >= 4096:
        for existing, values in list(limits.items()):
            if not values or now - values[-1] > RATE_LIMIT_WINDOW_SECONDS:
                del limits[existing]
        if len(limits) >= 4096 and key not in limits:
            raise HTTPException(429, "请求过多")
    history = limits[key]
    while history and now - history[0] > RATE_LIMIT_WINDOW_SECONDS:
        history.popleft()
    if len(history) >= maximum:
        raise HTTPException(429, "请求过多")
    history.append(now)


@app.exception_handler(HTTPException)
async def http_error(request, error):
    return JSONResponse({"error": {"message": error.detail, "code": error.status_code}}, status_code=error.status_code)


@app.exception_handler(VoiceprintError)
async def speaker_error(request, error):
    payload = {"message": error.reason, "code": error.status_code}
    if error.sample_index is not None:
        payload["sample_index"] = error.sample_index
    if error.sample_issues:
        payload["sample_issues"] = error.sample_issues
    if error.replacement is not None and request.url.path.startswith("/api/speaker-profiles/") and request.url.path.endswith("/template"):
        payload["replacement"] = error.replacement
    return JSONResponse({"error": payload}, status_code=error.status_code)


@app.middleware("http")
async def protect(request, call_next):
    size = request.headers.get("content-length")
    template_update = (request.method == "PUT" and request.url.path.startswith("/api/speaker-profiles/")
                       and request.url.path.endswith("/template"))
    replica_upload = request.url.path.startswith(REPLICA_ROUTE) and request.method == "POST"
    if replica_upload:
        cap = REPLICA_MULTIPART_LIMIT if request.url.path == REPLICA_ROUTE else 16384
        if size is None or not size.isdecimal():
            return JSONResponse({"error": {"message": "需要有效的 Content-Length"}}, 411)
        if int(size) > cap:
            return JSONResponse({"error": {"message": "请求体过大"}}, 413)
    if request.url.path.startswith(SUBTITLE_ROUTE + "/") and request.method in ("POST", "PUT"):
        if size is None or not size.isdecimal():
            return JSONResponse({"error": {"message": "需要有效的 Content-Length"}}, 411)
        if int(size) > SUBTITLE_MAX_BODY:
            return JSONResponse({"error": {"message": "subtitle_text_limit"}}, 413)
    job_action = request.url.path.startswith(JOB_ROUTE + "/") and request.url.path.endswith(("/retry", "/cancel"))
    if template_update or (request.url.path.startswith("/v1/audio/") and request.method == "POST" and not job_action):
        if size is None or not size.isdecimal():
            return JSONResponse({"error": {"message": "需要有效的 Content-Length"}}, 411)
        maximum = MAX_UPLOAD + 65536 if request.url.path != "/v1/audio/speech" else 32768
        if request.url.path == JOB_ROUTE:
            maximum = JOB_MAX_BYTES + 65536
        elif request.url.path.startswith("/v1/audio/voiceprint/"):
            maximum = VOICEPRINT_UPLOAD_BYTES * (3 if request.url.path.endswith("/enroll") else 1) + 65536
        elif request.url.path == PROFILE_ROUTE:
            maximum = 3 * VOICEPRINT_UPLOAD_BYTES + 65536
        elif template_update:
            maximum = 4 * VOICEPRINT_UPLOAD_BYTES + 65536
        elif request.url.path == SPEAKER_IDENTIFY_ROUTE:
            maximum = VOICEPRINT_UPLOAD_BYTES + 65536
        elif request.url.path == "/v1/audio/diarizations":
            maximum = 24 * 1024 * 1024 + 65536
        if int(size) > maximum:
            return JSONResponse({"error": {"message": "请求体过大"}}, 413)
    if request.method not in {"GET", "HEAD", "OPTIONS"} and (
        request.cookies.get(session_cookie(request)) or request.url.path.startswith("/api/auth/")
    ):
        origin = request.headers.get("origin")
        expected = os.environ.get("STUDIO_ORIGIN", f"{request.url.scheme}://{request.headers.get('host')}")
        if origin != expected:
            return JSONResponse({"error": {"message": "来源校验失败"}}, 403)
    response = await call_next(request)
    if (request.url.path.startswith("/v1/audio/voiceprint") or
            request.url.path == "/v1/audio/diarizations" or request.url.path.startswith(PROFILE_ROUTE) or
            request.url.path.startswith("/api/speaker-profiles/") or
            request.url.path.startswith("/api/integrations") or request.url.path.startswith("/api/keys") or
            request.url.path.startswith(JOB_ROUTE) or request.url.path.startswith(REPLICA_ROUTE) or
            request.url.path.startswith(SUBTITLE_ROUTE + "/") or request.url.path.startswith(COMMAND_ROUTE + "/")):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def count_speaker_identify_api(request, call_next):
    # Restrict telemetry to Bearer attempts on this one route, including failures
    # before its handler. Only record status, never the request/response body.
    if (request.method != "POST" or request.url.path != SPEAKER_IDENTIFY_ROUTE or
            request.headers.get("authorization", "").partition(" ")[0].lower() != "bearer"):
        return await call_next(request)
    metrics = request.app.state.speaker_identify_metrics
    try:
        response = await call_next(request)
    except Exception:
        metrics.record(500)
        raise
    metrics.record(response.status_code)
    return response


def store(request):
    return request.app.state.store


def admin(request: Request):
    token = request.cookies.get(session_cookie(request))
    if token:
        with store(request).connect() as db:
            if db.execute("SELECT 1 FROM sessions WHERE hash=? AND expires>?", (digest(token), time.time())).fetchone():
                return "admin"
    raise HTTPException(401, "请登录")


def require_loopback_console(request, error):
    def is_loopback(address):
        try:
            return ipaddress.ip_address(address).is_loopback
        except (ValueError, TypeError):
            return False

    if request.headers.get("authorization") is not None:
        raise HTTPException(401, error)
    if request.client is None or not is_loopback(request.client.host) or not (
        request.url.hostname == "localhost" or is_loopback(request.url.hostname)
    ):
        raise HTTPException(403, error)
    admin(request)


def local_replica_admin(request: Request):
    require_loopback_console(request, "replica_local_console_only")
    limit("local-voice-replica", 20)


def local_voice_command_admin(request: Request):
    require_loopback_console(request, "voice_command_local_only")
    limit("local-voice-command", 15)


def bearer_identity(request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and 1 <= len(token) <= 256:
        with store(request).connect() as db:
            return authenticate(db, digest(token), time.time())
    return None


def actor(request: Request):
    if request.headers.get("authorization"):
        row = bearer_identity(request)
        if row is None:
            raise HTTPException(401, "API Key 无效或已过期")
        path = request.url.path
        if row["access"] not in ("none", "all") and not (
            path == PROFILE_ROUTE or path.startswith(PROFILE_ROUTE + "/")
        ):
            raise HTTPException(403, "speaker_scope_required")
        quota = row.get("requests_per_minute", ACTOR_RATE_LIMIT_REQUESTS)
        if quota != -1:
            limit(row["owner"], quota)
        return row["owner"]
    owner = admin(request)
    limit(owner, ACTOR_RATE_LIMIT_REQUESTS)
    return owner


@app.get("/api/speaker-identify/metrics", dependencies=[Depends(admin)])
def speaker_identify_metrics(request: Request):
    return JSONResponse({
        **request.app.state.speaker_identify_metrics.snapshot(),
        "rate_limit": {
            "requests": ACTOR_RATE_LIMIT_REQUESTS,
            "window_seconds": RATE_LIMIT_WINDOW_SECONDS,
            "shared_with_key": True,
        },
    }, headers={"Cache-Control": "no-store"})


class Credentials(BaseModel):
    password: SecretStr = Field(min_length=12, max_length=128)
    setup_token: SecretStr | None = None


@app.get("/api/auth/status")
def auth_status(request: Request):
    with store(request).connect() as db:
        initialized = bool(db.execute("SELECT 1 FROM admin").fetchone())
    return {"initialized": initialized}


@app.post("/api/auth/setup")
def setup(request: Request, payload: Credentials):
    limit("login:" + request.client.host, 5)
    expected = os.environ.get("STUDIO_SETUP_TOKEN", "")
    supplied = payload.setup_token.get_secret_value() if payload.setup_token else ""
    if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
        raise HTTPException(403, "初始化令牌无效")
    with store(request).connect() as db:
        row = db.execute("INSERT OR IGNORE INTO admin VALUES (1,?)",
                         (passwords.hash(payload.password.get_secret_value()),))
        if not row.rowcount:
            raise HTTPException(409, "管理员已经初始化")
    return {"initialized": True}


@app.post("/api/auth/login")
def login(request: Request, payload: Credentials, response: Response):
    limit("login:" + request.client.host, 5)
    with store(request).connect() as db:
        row = db.execute("SELECT hash FROM admin").fetchone()
        try:
            if not row or not passwords.verify(row["hash"], payload.password.get_secret_value()):
                raise HTTPException(401, "登录失败")
        except VerifyMismatchError:
            raise HTTPException(401, "登录失败") from None
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
        db.execute("INSERT INTO sessions VALUES (?,?)", (digest(token), time.time() + 28800))
    cookie = session_cookie(request)
    response.set_cookie(cookie, token, max_age=28800, httponly=True, samesite="strict",
                        secure=cookie == HTTPS_COOKIE)
    return {"authenticated": True}


@app.post("/api/auth/logout", dependencies=[Depends(admin)])
def logout(request: Request, response: Response):
    with store(request).connect() as db:
        db.execute("DELETE FROM sessions WHERE hash=?", (digest(request.cookies[session_cookie(request)]),))
    cookie = session_cookie(request)
    response.delete_cookie(cookie, secure=cookie == HTTPS_COOKIE, httponly=True, samesite="strict")
    return {"authenticated": False}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready(request: Request):
    if request.app.state.engines is None or request.app.state.model_transition:
        raise HTTPException(503, "模型未就绪")
    return {"status": "ready"}


@app.get("/v1/models", dependencies=[Depends(actor)])
def models(request: Request):
    ready(request)
    return {"object": "list", "data": [{"id": model, "object": "model"} for model in (ASR, TTS, "silero-vad")]}


@app.get("/v1/voices", dependencies=[Depends(actor)])
def voices(request: Request):
    ready(request)
    return {"voices": request.app.state.engines.voices}


async def upload(file, cap=MAX_UPLOAD):
    try:
        raw = await file.read(cap + 1)
    finally:
        await file.close()
    if len(raw) > cap:
        raise HTTPException(413, "音频文件过大")
    if not raw:
        raise HTTPException(400, "空音频文件")
    return raw


async def infer(request, kind, operation, *, confirmation=False):
    ready(request)
    state = request.app.state
    with state.pending_lock:
        if state.pending >= 4:
            raise HTTPException(429, "推理队列已满")
        state.pending += 1

    def run():
        start = time.perf_counter()
        ok = 0
        try:
            result = operation(state.engines)
            ok = 1
            return result
        finally:
            try:
                with state.store.connect() as db:
                    db.execute("INSERT INTO metrics VALUES (?,?,?,?)",
                               (kind, time.time(), time.perf_counter() - start, ok))
            finally:
                with state.pending_lock:
                    state.pending -= 1

    pool = state.confirmation_pool if confirmation and state.confirmation_pool else state.pool
    future = asyncio.get_running_loop().run_in_executor(pool, run)
    def release(completed):
        if not completed.cancelled():
            completed.exception()
    future.add_done_callback(release)
    try:
        return await asyncio.shield(future)
    except (ValueError, AssertionError, TimeoutError, TimeoutExpired) as error:
        raise HTTPException(400, str(error) or "参数无效") from None


@app.post(COMMAND_ROUTE + "/transcribe", dependencies=[Depends(local_voice_command_admin)])
async def recognize_voice_command(request: Request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/octet-stream":
        raise VoiceprintError(415, "voice_command_invalid_audio")
    size = request.headers.get("content-length")
    if size and size.isdecimal() and int(size) > MAX_COMMAND_BYTES:
        raise VoiceprintError(413, "voice_command_too_large")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_COMMAND_BYTES:
            raise VoiceprintError(413, "voice_command_too_large")
        raw.extend(chunk)
    if not raw:
        raise VoiceprintError(400, "voice_command_invalid_audio")
    result = await infer(request, "voice_command", lambda engines: transcribe_voice_command(engines, bytes(raw)))
    command = result["command"]
    answer = local_clock_answer(command["action"]) if command else None
    if command and command["action"] == "weather":
        city_header = request.headers.get("x-studio-weather-city", "")
        answer, source = await lookup_weather(command,
            default_city=unquote(city_header) if len(city_header) <= 384 else None,
            demo=request.headers.get("x-studio-weather-demo") == "1")
        if source:
            result["weather_source"] = source
    if answer is not None:
        result["answer"] = answer
        try:
            audio = await infer(request, "voice_command_announce",
                                lambda engines: engines.synthesize(answer, "zf_xiaobei", "z", 1.0))
            # Short, server-generated WAV only; never use the persistence-facing speech route.
            if 44 < len(audio) <= 1024 * 1024 and audio[:4] == b"RIFF" and audio[8:12] == b"WAVE":
                result["announcement_wav"] = b64encode(audio).decode("ascii")
        except Exception as failure:
            # A busy or unavailable synthesizer must not hide the read-only answer.
            logger.warning("Voice command announcement unavailable: %s", type(failure).__name__)
    return result


@app.get(REPLICA_ROUTE, dependencies=[Depends(local_replica_admin)])
def voice_replica_status(request: Request):
    return request.app.state.voice_replicas.status()


@app.post(REPLICA_ROUTE, status_code=201, dependencies=[Depends(local_replica_admin)])
async def create_voice_replica(request: Request):
    name, kind, transcript, raw = await read_replica_upload(request)
    return await asyncio.to_thread(request.app.state.voice_replicas.enroll, name, True, kind, transcript, raw)


@app.delete(REPLICA_ROUTE + "/{identifier}", status_code=204, dependencies=[Depends(local_replica_admin)])
def delete_voice_replica(request: Request, identifier: str):
    request.app.state.voice_replicas.delete(identifier)
    return Response(status_code=204)


class ReplicaSpeech(BaseModel):
    text: str = Field(min_length=1, max_length=120)
    language: Literal["chinese", "english", "japanese", "auto"] = "chinese"


@app.post(REPLICA_ROUTE + "/{identifier}/speech", dependencies=[Depends(local_replica_admin)])
async def synthesize_voice_replica(request: Request, identifier: str, payload: ReplicaSpeech):
    if request.app.state.replica_lock.locked():
        raise VoiceprintError(429, "replica_busy")
    async with request.app.state.replica_lock:
        data = await infer(request, "voice_replica",
                           lambda _: request.app.state.voice_replicas.render(identifier, payload.text, payload.language))
        return Response(data, media_type="audio/wav", headers={
            "Content-Disposition": f'inline; filename="{REPLICA_FILENAME}"',
            "X-Studio-Synthetic": "voice-replica",
        })


@app.post(JOB_ROUTE, status_code=202)
async def submit_transcription_job(request: Request, owner: str = Depends(actor), file: UploadFile = File(),
                                   language: Literal["zh", "en", "ja"] = Form("zh"),
                                   request_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=80)):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", request_key):
        raise HTTPException(400, "invalid_job_key")
    name = (file.filename or "audio").replace(chr(92), "/").rsplit("/",1)[-1]
    name = "".join(ch for ch in name if not unicodedata.category(ch).startswith("C")).strip()[:100] or "audio"
    raw = await upload(file, JOB_MAX_BYTES)
    return await asyncio.to_thread(request.app.state.transcription_jobs.submit, owner, raw, language, name, request_key)


@app.get(JOB_ROUTE)
def list_transcription_jobs(request: Request, owner: str = Depends(actor)):
    return {"jobs": request.app.state.transcription_jobs.list(owner)}


@app.get(JOB_ROUTE + "/{identifier}")
def get_transcription_job(request: Request, identifier: str, owner: str = Depends(actor)):
    return request.app.state.transcription_jobs.get(owner, identifier)


@app.get(JOB_ROUTE + "/{identifier}/result")
def transcription_job_result(request: Request, identifier: str, owner: str = Depends(actor),
                             format: Literal["json", "srt", "vtt"] = "json"):
    result = request.app.state.transcription_jobs.get(owner, identifier, result=True)
    if format == "json":
        return result
    return Response(subtitle_file(result["cues"], format),
                    media_type="text/vtt" if format == "vtt" else "application/x-subrip; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="studio-transcription.{format}"'})


@app.get(SUBTITLE_ROUTE + "/{job}/subtitle-versions", dependencies=[Depends(admin)])
def subtitle_versions(request: Request, job: str):
    return Subtitles(store(request)).list(job)


@app.post(SUBTITLE_ROUTE + "/{job}/subtitle-versions", status_code=201, dependencies=[Depends(admin)])
def save_subtitle_version(request: Request, job: str, payload: Draft):
    return Subtitles(store(request)).save(job, payload.base_version, cues=payload.cues)


@app.get(SUBTITLE_ROUTE + "/{job}/subtitle-versions/{version}", dependencies=[Depends(admin)])
def get_subtitle_version(request: Request, job: str, version: str):
    return Subtitles(store(request)).get(job, version)


@app.post(SUBTITLE_ROUTE + "/{job}/subtitle-versions/{version}/restore", status_code=201, dependencies=[Depends(admin)])
def restore_subtitle_version(request: Request, job: str, version: str, payload: VersionBase):
    return Subtitles(store(request)).save(job, payload.base_version, restored_from=version)


@app.put(SUBTITLE_ROUTE + "/{job}/subtitle-publications/{recipient}", dependencies=[Depends(admin)])
def publish_subtitle_version(request: Request, job: str, recipient: str, payload: Publication):
    return Subtitles(store(request)).publish(job, recipient, payload.version_id)


@app.delete(SUBTITLE_ROUTE + "/{job}/subtitle-publications/{recipient}", status_code=204, dependencies=[Depends(admin)])
def revoke_subtitle_publication(request: Request, job: str, recipient: str):
    Subtitles(store(request)).revoke(job, recipient)
    return Response(status_code=204)


@app.get(JOB_ROUTE + "/{job}/published-subtitle")
def published_subtitle(request: Request, job: str, owner: str = Depends(actor),
                       format: Literal["json", "srt", "vtt"] = "json"):
    result = Subtitles(store(request)).shared(job, owner)
    if format == "json":
        return result
    return Response(subtitle_file(result["cues"], format),
                    media_type="text/vtt" if format == "vtt" else "application/x-subrip; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="published-subtitle.{format}"'})


@app.post(JOB_ROUTE + "/{identifier}/cancel")
def cancel_transcription_job(request: Request, identifier: str, owner: str = Depends(actor)):
    return request.app.state.transcription_jobs.action(owner, identifier, retry=False)


@app.post(JOB_ROUTE + "/{identifier}/retry", status_code=202)
def retry_transcription_job(request: Request, identifier: str, owner: str = Depends(actor)):
    return request.app.state.transcription_jobs.action(owner, identifier, retry=True)


@app.post("/v1/audio/transcriptions")
async def transcriptions(request: Request, owner: str = Depends(actor), file: UploadFile = File(),
                         model: str = Form(ASR), language: str = Form("zh"),
                         response_format: str = Form("json"), temperature: float = Form(0, ge=0, le=1),
                         stream: bool = Form(False)):
    if model != ASR or response_format not in {"json", "text"} or stream or len(language) != 2:
        raise HTTPException(400, "不支持该模型、语言、格式或流式模式")
    raw = await upload(file)

    def run(engines):
        text = engines.transcribe(raw, language, temperature)
        store(request).save(owner, "asr", text, raw)
        return text

    text = await infer(request, "asr", run)
    return {"text": text} if response_format == "json" else Response(text, media_type="text/plain")


@app.get("/v1/audio/voiceprint")
def voiceprint_status(request: Request, owner: str = Depends(actor)):
    return request.app.state.speaker.status(owner)


@app.post("/v1/audio/voiceprint/enroll")
async def voiceprint_enroll(request: Request, owner: str = Depends(actor),
                            samples: list[UploadFile] = File(), consent: bool = Form(False)):
    if not consent:
        raise HTTPException(400, "consent_required")
    if len(samples) != 3:
        raise HTTPException(400, "sample_count")
    speaker = request.app.state.speaker
    if not speaker.available:
        raise HTTPException(503, "unavailable")
    clips = [await upload(item, VOICEPRINT_UPLOAD_BYTES) for item in samples]
    try:
        return await speaker.run(speaker.enroll, owner, clips)
    except VoiceprintError as error:
        if error.sample_index is not None:
            return JSONResponse({"error": {"message": error.reason, "code": error.status_code,
                                            "sample_index": error.sample_index}}, status_code=error.status_code)
        raise HTTPException(error.status_code, error.reason) from None
    except ValueError:
        raise HTTPException(400, "invalid_audio") from None


@app.post("/v1/audio/voiceprint/verify")
async def voiceprint_verify(request: Request, owner: str = Depends(actor), file: UploadFile = File()):
    speaker = request.app.state.speaker
    if not speaker.available:
        raise HTTPException(503, "unavailable")
    raw = await upload(file, VOICEPRINT_UPLOAD_BYTES)
    try:
        return await speaker.run(speaker.verify, owner, raw)
    except VoiceprintError as error:
        raise HTTPException(error.status_code, error.reason) from None
    except ValueError:
        raise HTTPException(400, "invalid_audio") from None


@app.delete("/v1/audio/voiceprint")
def voiceprint_delete(request: Request, owner: str = Depends(actor)):
    return request.app.state.speaker.delete(owner)


@app.get(PROFILE_ROUTE)
def list_speaker_profiles(request: Request, owner: str = Depends(actor)):
    return request.app.state.profiles.list(owner)


@app.post(PROFILE_ROUTE, status_code=201)
async def enroll_speaker_profile(request: Request, owner: str = Depends(actor),
                                 username: str | None = Form(None, max_length=80),
                                 label: str | None = Form(None, max_length=80),
                                 consent: bool = Form(False), samples: list[UploadFile] = File()):
    profiles = request.app.state.profiles
    profiles.check_enrollment(owner)
    if not consent:
        raise VoiceprintError(400, "consent_required")
    form = await request.form()
    if "username" in form and "label" in form:
        raise VoiceprintError(400, "conflicting_speaker_username")
    registered_name = username if "username" in form else label
    if not registered_name or len(form.getlist("username")) > 1 or len(form.getlist("label")) > 1:
        raise VoiceprintError(400, "invalid_speaker_username")
    if len(samples) != 3:
        raise VoiceprintError(400, "sample_count")
    clips = await read_speaker_clips(samples)
    return await profiles.speaker.run(profiles.enroll, owner, registered_name, consent, clips)


async def read_speaker_clips(samples):
    clips = []
    for index, sample in enumerate(samples, 1):
        try:
            clips.append(await upload(sample, VOICEPRINT_UPLOAD_BYTES))
        except HTTPException as error:
            reason = "sample_too_large" if error.status_code == 413 else "invalid_audio"
            raise VoiceprintError(error.status_code, reason, index,
                                  sample_issues=[{"sample_index": index, "reason": reason}]) from None
    return clips


@app.delete(PROFILE_ROUTE + "/{identifier}", status_code=204)
def delete_speaker_profile(request: Request, identifier: str, owner: str = Depends(actor)):
    request.app.state.profiles.delete(owner, identifier)
    return Response(status_code=204)


@app.post(SPEAKER_IDENTIFY_ROUTE)
async def identify_speaker_profile(request: Request, owner: str = Depends(actor),
                                   file: UploadFile = File(), speaker_id: str | None = Form(None, max_length=32),
                                   username: str | None = Form(None, max_length=80),
                                   diagnostics: bool = Form(False)):
    profiles = request.app.state.profiles
    profiles.check_identify(owner)
    form = await request.form()
    if "username" in form and "speaker_id" in form:
        raise VoiceprintError(400, "conflicting_speaker_target")
    # Empty optional form values are parsed as None; do not widen a targeted request.
    if "username" in form and (not username or len(form.getlist("username")) != 1):
        raise VoiceprintError(400, "invalid_speaker_username")
    if "speaker_id" in form and (not speaker_id or len(form.getlist("speaker_id")) != 1):
        raise VoiceprintError(400, "invalid_speaker_id")
    raw = await upload(file, VOICEPRINT_UPLOAD_BYTES)
    return await profiles.speaker.run(profiles.identify, owner, raw, speaker_id, username, diagnostics)


@app.put("/api/speaker-profiles/{identifier}/template", status_code=204, dependencies=[Depends(admin)])
async def replace_speaker_template(request: Request, identifier: str, samples: list[UploadFile] = File(),
                                   probe: UploadFile = File(), consent: bool = Form(False),
                                   sharing_consent: bool = Form(False), diagnostics: bool = Form(False),
                                   key_ids: list[str] = Form(default=[], max_length=MAX_GRANTS)):
    if diagnostics and request.headers.get("authorization") is not None:
        raise VoiceprintError(403, "speaker_diagnostics_not_allowed")
    if not consent:
        raise VoiceprintError(400, "consent_required")
    if len(samples) != 3:
        raise VoiceprintError(400, "sample_count")
    clips = await read_speaker_clips([*samples, probe])
    profiles = request.app.state.profiles
    report = await profiles.speaker.run(profiles.replace, identifier, clips[:3], clips[3], consent,
                                         sharing_consent, key_ids, diagnostics)
    return JSONResponse({"replacement": report}) if diagnostics else Response(status_code=204)


class SpeakerGrants(BaseModel):
    key_ids: list[str] = Field(max_length=MAX_GRANTS)
    consent: bool = False


@app.put("/api/speaker-profiles/{identifier}/grants", dependencies=[Depends(admin)])
def update_speaker_grants(request: Request, identifier: str, payload: SpeakerGrants):
    return request.app.state.profiles.grants(identifier, payload.key_ids, payload.consent)


@app.post("/v1/audio/diarizations")
async def diarizations(request: Request, owner: str = Depends(actor), file: UploadFile = File(),
                       speaker_count: int | None = Form(None, ge=1, le=6), language: str = Form("zh")):
    from .diarization import diarize

    if language not in {"zh", "en", "ja"}:
        raise HTTPException(400, "unsupported_language")
    ready(request)
    state = request.app.state
    speaker = state.speaker
    if not speaker.engine_available or speaker.diarizer_embed is None or speaker.diarizer_detect is None:
        raise HTTPException(503, "unavailable")
    if state.diarization_lock.locked():
        raise HTTPException(429, "busy")
    async with state.diarization_lock:
        raw = await upload(file, 24 * 1024 * 1024)

        def plan():
            samples = speaker.decode(raw)
            segments = diarize(samples, detect=speaker.diarizer_detect, embed=speaker.diarizer_embed,
                               transcribe=None, speaker_count=speaker_count)
            return samples, segments

        try:
            samples, segments = await speaker.run_plan(plan)
        except VoiceprintError as error:
            raise HTTPException(error.status_code, error.reason) from None
        except (ValueError, AssertionError, TimeoutError, TimeoutExpired):
            raise HTTPException(400, "invalid_audio") from None

        result = []
        for segment in segments:
            start, end = (round(segment[key] * 16000) for key in ("start", "end"))
            start, end = max(0, start), min(samples.size, end)
            if start >= end:
                continue
            text = await infer(request, "diarization_asr",
                               lambda engines: engines.transcribe_samples(samples[start:end], language, 0))
            if text.strip():
                result.append({**segment, "text": text})
        return {"segments": result}


class Speech(BaseModel):
    input: str = Field(min_length=1, max_length=2000)
    model: str = TTS
    voice: str = "zf_xiaobei"
    lang_code: str = "z"
    speed: float = Field(1.1, ge=0.5, le=2)
    response_format: str = "wav"
    stream: bool = False


async def stream_speech(request, payload, owner):
    ready(request)
    engines = request.app.state.engines
    if payload.voice not in engines.voices:
        raise HTTPException(400, "未知音色")
    if payload.response_format != "pcm":
        raise HTTPException(400, "流式输出需使用 PCM 格式")
    queue = asyncio.Queue(maxsize=2)
    disconnected = Event()
    loop = asyncio.get_running_loop()
    end = object()

    def send(value):
        future = asyncio.run_coroutine_threadsafe(queue.put(value), loop)
        while not disconnected.is_set():
            try:
                future.result(timeout=0.1)
                return True
            except WorkerTimeout:
                continue
        future.cancel()
        return False

    def produce(engine):
        frames = []
        try:
            for frame in engine.speech_frames(payload.input, payload.voice, payload.lang_code, payload.speed):
                if not send(frame):
                    return
                frames.append(frame)
            store(request).save(owner, "tts", payload.input, engine.wav(frames))
        except Exception as error:
            send(error)
            raise
        finally:
            send(end)

    async def run():
        try:
            await infer(request, "tts", produce)
        except Exception as error:
            await queue.put(error)

    worker = asyncio.create_task(run())
    try:
        first = await queue.get()
        if isinstance(first, HTTPException):
            raise first
        if isinstance(first, Exception) or first is end:
            raise HTTPException(400, "无法生成语音")
    except BaseException:
        disconnected.set()
        worker.cancel()
        raise

    async def body():
        try:
            yield first
            while True:
                frame = await queue.get()
                if frame is end:
                    return
                if isinstance(frame, Exception):
                    raise RuntimeError("语音流中断") from frame
                yield frame
        finally:
            disconnected.set()
            worker.cancel()

    return StreamingResponse(body(), media_type="application/octet-stream",
                             headers={"X-Audio-Format": "pcm_s16le", "X-Audio-Rate": "24000",
                                      "X-Audio-Channels": "1"})


@app.post("/v1/audio/speech")
async def speech(request: Request, payload: Speech, owner: str = Depends(actor)):
    if payload.model != TTS or payload.response_format not in {"wav", "pcm"} or payload.lang_code not in {"z", "a", "b", "j"}:
        raise HTTPException(400, "不支持该模型、格式或语言")
    if payload.stream:
        return await stream_speech(request, payload, owner)

    def run(engines):
        audio = engines.synthesize(payload.input, payload.voice, payload.lang_code, payload.speed)
        store(request).save(owner, "tts", payload.input, audio)
        return audio

    audio = await infer(request, "tts", run)
    if payload.response_format == "pcm":
        return Response(audio[44:], media_type="application/octet-stream",
                        headers={"X-Audio-Format": "pcm_s16le", "X-Audio-Rate": "24000", "X-Audio-Channels": "1"})
    return Response(audio, media_type="audio/wav")


@app.post("/v1/audio/vad", dependencies=[Depends(actor)])
async def vad(request: Request, file: UploadFile = File()):
    raw = await upload(file)
    return {"segments": await infer(request, "vad", lambda engines: engines.detect(raw))}


class StoragePolicy(BaseModel):
    retention_days: int | None = Field(None, ge=1, le=36500)
    quota_mb: int | None = Field(None, ge=1, le=1048576)


@app.get("/api/storage/policy", dependencies=[Depends(admin)])
def get_storage_policy(request: Request):
    return store(request).policy()


@app.put("/api/storage/policy", dependencies=[Depends(admin)])
def update_storage_policy(request: Request, policy: StoragePolicy):
    storage = store(request)
    storage.set_policy(policy.retention_days, policy.quota_mb)
    removed = storage.prune()
    return {**storage.policy(), "expired_removed": removed}


class Settings(BaseModel):
    save_user_audio: bool | None = None
    save_conversation: bool | None = None


@app.get("/api/settings", dependencies=[Depends(admin)])
def get_settings(request: Request):
    with store(request).connect() as db:
        return {name: bool(value) for name, value in db.execute("SELECT name,value FROM settings")}


@app.patch("/api/settings", dependencies=[Depends(admin)])
def update_settings(request: Request, settings: Settings):
    with store(request).connect() as db:
        db.executemany("UPDATE settings SET value=? WHERE name=?",
                       [(int(value), name) for name, value in settings.model_dump(exclude_none=True).items()])
    if settings.save_user_audio is False or settings.save_conversation is False:
        queue = getattr(request.app.state, "transcription_jobs", None)
        if queue:
            queue.sweep()
    return get_settings(request)


class IntegrationLimit(BaseModel):
    requests_per_minute: Literal[-1] | Annotated[int, Field(strict=True, ge=1, le=600)]


class IntegrationCreate(IntegrationLimit):
    name: str = Field(min_length=1, max_length=80)
    speaker_access: Literal["none", "identify", "manage", "all"] = "identify"
    expires_in_days: Literal[-1] | Annotated[int, Field(strict=True, ge=1, le=365)] = 90


class IntegrationRotation(BaseModel):
    expires_in_days: Literal[-1] | Annotated[int, Field(strict=True, ge=1, le=365)] = 90
    grace_minutes: Literal[0, 15, 60, 1440] = 60


@app.get("/api/integrations", dependencies=[Depends(admin)])
def list_integrations(request: Request):
    return Integrations(store(request)).list()


@app.post("/api/integrations", status_code=201, dependencies=[Depends(admin)])
def create_integration(request: Request, payload: IntegrationCreate):
    return Integrations(store(request)).create(payload.name, payload.speaker_access,
                                                payload.requests_per_minute, payload.expires_in_days)


@app.patch("/api/integrations/{app_id}", status_code=204, dependencies=[Depends(admin)])
def update_integration(request: Request, app_id: str, payload: IntegrationLimit):
    Integrations(store(request)).set_limit(app_id, payload.requests_per_minute)
    return Response(status_code=204)


@app.post("/api/integrations/{app_id}/rotate", status_code=201, dependencies=[Depends(admin)])
def rotate_integration(request: Request, app_id: str, payload: IntegrationRotation):
    return Integrations(store(request)).rotate(app_id, payload.expires_in_days, payload.grace_minutes)


@app.delete("/api/integrations/{app_id}/keys/{key_id}", status_code=204, dependencies=[Depends(admin)])
def revoke_integration_key(request: Request, app_id: str, key_id: str):
    Integrations(store(request)).revoke(app_id, key_id)
    return Response(status_code=204)


class KeyName(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    speaker_access: Literal["none", "identify", "manage", "all"] = "none"


@app.get("/api/keys", dependencies=[Depends(admin)])
def list_keys(request: Request):
    with store(request).connect() as db:
        return [dict(row) for row in db.execute("""SELECT k.id,k.name,
            COALESCE(a.access,'none') AS speaker_access FROM keys k
            LEFT JOIN speaker_key_access a ON a.key_id=k.id ORDER BY k.rowid DESC""")]


@app.get("/api/speaker-grant-targets", dependencies=[Depends(admin)])
def speaker_grant_targets(request: Request):
    ordinary = list_keys(request)
    with store(request).connect() as db:
        apps = [dict(row) for row in db.execute("""SELECT id,name,access AS speaker_access,
            'application' AS target_type FROM integration_apps WHERE access<>'none' ORDER BY name""")]
    return JSONResponse([*apps, *ordinary], headers={"Cache-Control": "no-store"})


@app.post("/api/keys", dependencies=[Depends(admin)])
def create_key(request: Request, payload: KeyName):
    identifier = uuid4().hex
    key = secrets.token_urlsafe(32)
    with store(request).connect() as db:
        db.execute("INSERT INTO keys VALUES (?,?,?)", (identifier, payload.name, digest(key)))
        if payload.speaker_access != "none":
            db.execute("INSERT INTO speaker_key_access VALUES (?,?)", (identifier, payload.speaker_access))
    return {"id": identifier, "key": key, "speaker_access": payload.speaker_access}


@app.delete("/api/keys/{identifier}", dependencies=[Depends(admin)])
def revoke_key(request: Request, identifier: str):
    if identifier.startswith("app_"):
        raise HTTPException(404, "未找到普通 API Key")
    store(request).revoke_key(identifier)
    queue = getattr(request.app.state, "transcription_jobs", None)
    if queue:
        queue.sweep()
    return Response(status_code=204)


def ownership(owner):
    return ("1=1", ()) if owner == "admin" else ("owner=?", (owner,))


@app.get("/api/history")
def history(request: Request, owner: str = Depends(actor), offset: int = 0, kind: str | None = None):
    scope, arguments = ownership(owner)
    with store(request).connect() as db:
        return [dict(row) for row in db.execute(
            f"""SELECT id,kind,created,text,path IS NOT NULL AS has_audio FROM history
                WHERE {scope} AND (? IS NULL OR kind=?)
                ORDER BY created DESC LIMIT 50 OFFSET ?""",
            (*arguments, kind, kind, max(0, offset)),
        )]


@app.get("/api/recordings/{identifier}")
def recording(request: Request, identifier: str, owner: str = Depends(actor)):
    scope, arguments = ownership(owner)
    with store(request).connect() as db:
        row = db.execute(f"SELECT path,kind FROM history WHERE {scope} AND id=?",
                         (*arguments, identifier)).fetchone()
    if not row or not row["path"]:
        raise HTTPException(404, "音频不存在")
    return FileResponse(row["path"], media_type="audio/wav" if row["kind"] == "tts" else "application/octet-stream")


@app.delete("/api/history/{identifier}")
def delete_history(request: Request, identifier: str, owner: str = Depends(actor)):
    scope, arguments = ownership(owner)
    with store(request).connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"SELECT path FROM history WHERE {scope} AND id=?", (*arguments, identifier)).fetchone()
        if not row:
            raise HTTPException(404, "记录不存在")
        if row["path"]:
            db.execute("INSERT OR IGNORE INTO pending_file_deletions VALUES (?)", (row["path"],))
        db.execute("DELETE FROM history WHERE id=?", (identifier,))
    store(request).flush_deleted_audio()
    return Response(status_code=204)


@app.get("/api/system/status", dependencies=[Depends(admin)])
def status(request: Request):
    state = request.app.state
    return {"ready": state.engines is not None and not state.model_transition,
            "loading": state.model_transition, "pending": state.pending, "realtime_connections": getattr(state, "realtime_connections", 0), "device": state.runtime.device,
            "models": [ASR, TTS, "silero-vad"] if state.engines else []}


@app.post("/api/models/{action}", dependencies=[Depends(admin)])
async def manage_models(request: Request, action: str):
    if action not in {"load", "unload", "warmup"}:
        raise HTTPException(404, "未知模型操作")
    state = request.app.state
    if state.pending or state.model_transition or getattr(state, "realtime_connections", 0):
        raise HTTPException(409, "模型正在处理任务")
    if action == "warmup" and state.engines is None:
        raise HTTPException(503, "模型未加载")
    if action == "load" and state.engines is not None:
        return status(request)
    state.model_transition = True
    loop = asyncio.get_running_loop()

    def operation():
        if action == "unload":
            state.engines = None
        elif action == "load":
            state.engines = load_engines()
        else:
            warm_engines(state.engines)

    future = loop.run_in_executor(state.pool, operation)

    def finished(completed):
        state.model_transition = False
        if not completed.cancelled() and completed.exception():
            logger.error("Model operation failed", exc_info=completed.exception())

    future.add_done_callback(finished)
    await asyncio.shield(future)
    return status(request)


@app.get("/api/metrics", dependencies=[Depends(admin)])
def metrics(request: Request):
    with store(request).connect() as db:
        rows = db.execute("SELECT kind,latency,ok FROM metrics ORDER BY rowid DESC LIMIT 1000").fetchall()
    result = {}
    for kind in ("asr", "tts", "vad"):
        selected = [row for row in rows if row["kind"] == kind]
        if selected:
            durations = sorted(row["latency"] for row in selected if row["ok"])
            def percentile(fraction):
                return round(durations[round(fraction * (len(durations) - 1))] * 1000) if durations else None
            result[kind] = {"requests": len(selected), "errors": sum(not row["ok"] for row in selected),
                            "p50_ms": percentile(0.5), "p95_ms": percentile(0.95)}
    return result


@app.get("/openapi.json", dependencies=[Depends(admin)])
def openapi():
    return app.openapi()


@app.get("/docs", dependencies=[Depends(admin)])
def docs():
    from fastapi.openapi.docs import get_swagger_ui_html
    return get_swagger_ui_html(openapi_url="/openapi.json", title="Studio Voice API")


DIST = ROOT / "web/dist"
if DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/", include_in_schema=False)
def console():
    if not (DIST / "index.html").is_file():
        raise HTTPException(503, "控制台尚未构建")
    return FileResponse(DIST / "index.html", headers={"Cache-Control": "no-cache"})



class ReplyVoice(BaseModel):
    voice: str = Field(min_length=1, max_length=64)


def chinese_voices():
    return [voice for voice in installed_voices(ROOT / "models", Runtime.detect())
            if voice.startswith(("zf_", "zm_"))]


def validate_reply_voice(voice):
    if voice not in chinese_voices():
        raise HTTPException(400, "请选择已安装的中文音色")
    return voice


@app.get("/api/realtime/voice", dependencies=[Depends(admin)])
def get_reply_voice(request: Request):
    return {"voice": store(request).get_reply_voice(),
            "voices": chinese_voices(), "default_voice": DEFAULT_REPLY_VOICE}


@app.put("/api/realtime/voice", dependencies=[Depends(admin)])
def update_reply_voice(request: Request, payload: ReplyVoice):
    voice = validate_reply_voice(payload.voice)
    store(request).set_reply_voice(voice)
    return {"voice": voice}


@app.post("/api/realtime/voice/preview", dependencies=[Depends(admin)])
async def preview_reply_voice(request: Request, payload: ReplyVoice):
    voice = validate_reply_voice(payload.voice)
    limit("voice-preview:" + request.client.host, 15)
    audio = await infer(request, "tts", lambda engines: engines.synthesize(
        "你好，我是你的语音助手。很高兴为你服务。", voice, "z", 1.1,
    ))
    return Response(audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.get("/api/realtime/status", dependencies=[Depends(admin)])
def realtime_status():
    config = llm_config()
    return {"enabled": bool(config["base_url"] and config["model"]), "model": config["model"]}


@app.websocket("/v1/audio/transcriptions/realtime")
async def realtime_transcriptions(socket: WebSocket):
    await realtime(socket, dialog=False)


@app.websocket("/v1/realtime")
async def realtime_dialog(socket: WebSocket):
    await realtime(socket, dialog=True)
