import asyncio
import hmac
import logging
import os
import secrets
import time
from threading import Event, Lock
from subprocess import TimeoutExpired
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WorkerTimeout
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr

from .backends import installed_voices
from .runtime import Runtime
from .sample import read_smoke_sample
from .engines import ASR, TTS, Engines
from .store import DEFAULT_REPLY_VOICE, Store, digest
from .realtime import llm_config, realtime

ROOT = Path(__file__).resolve().parents[2]
COOKIE = "studio_session"
HTTPS_COOKIE = "__Host-studio_session"
MAX_UPLOAD = 100 * 1024 * 1024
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
    cleanup_task = asyncio.create_task(cleanup())
    try:
        yield
    finally:
        cleanup_task.cancel()
        await asyncio.gather(cleanup_task, return_exceptions=True)
        await task
        app.state.pool.shutdown()
        if app.state.confirmation_pool:
            app.state.confirmation_pool.shutdown()


app = FastAPI(title="Studio Voice", version="1.1.0", lifespan=lifespan, docs_url=None, openapi_url=None)
limits = defaultdict(deque)
limit_lock = Lock()


def limit(key, maximum):
    with limit_lock:
        check_limit(key, maximum)


def check_limit(key, maximum):
    now = time.monotonic()
    if len(limits) >= 4096:
        for existing, values in list(limits.items()):
            if not values or now - values[-1] > 60:
                del limits[existing]
        if len(limits) >= 4096 and key not in limits:
            raise HTTPException(429, "请求过多")
    history = limits[key]
    while history and now - history[0] > 60:
        history.popleft()
    if len(history) >= maximum:
        raise HTTPException(429, "请求过多")
    history.append(now)


@app.exception_handler(HTTPException)
async def http_error(request, error):
    return JSONResponse({"error": {"message": error.detail, "code": error.status_code}}, status_code=error.status_code)


@app.middleware("http")
async def protect(request, call_next):
    size = request.headers.get("content-length")
    if request.url.path.startswith("/v1/audio/") and request.method == "POST":
        if size is None or not size.isdecimal():
            return JSONResponse({"error": {"message": "需要有效的 Content-Length"}}, 411)
        maximum = MAX_UPLOAD + 65536 if request.url.path != "/v1/audio/speech" else 32768
        if int(size) > maximum:
            return JSONResponse({"error": {"message": "请求体过大"}}, 413)
    if request.method not in {"GET", "HEAD", "OPTIONS"} and (
        request.cookies.get(session_cookie(request)) or request.url.path.startswith("/api/auth/")
    ):
        origin = request.headers.get("origin")
        expected = os.environ.get("STUDIO_ORIGIN", f"{request.url.scheme}://{request.headers.get('host')}")
        if origin != expected:
            return JSONResponse({"error": {"message": "来源校验失败"}}, 403)
    return await call_next(request)


def store(request):
    return request.app.state.store


def admin(request: Request):
    token = request.cookies.get(session_cookie(request))
    if token:
        with store(request).connect() as db:
            if db.execute("SELECT 1 FROM sessions WHERE hash=? AND expires>?", (digest(token), time.time())).fetchone():
                return "admin"
    raise HTTPException(401, "请登录")


def actor(request: Request):
    authorization = request.headers.get("authorization")
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer" and token:
            with store(request).connect() as db:
                row = db.execute("SELECT id FROM keys WHERE hash=?", (digest(token),)).fetchone()
                if row:
                    limit(row["id"], 60)
                    return row["id"]
        raise HTTPException(401, "API Key 无效")
    owner = admin(request)
    limit(owner, 60)
    return owner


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


async def upload(file):
    try:
        raw = await file.read(MAX_UPLOAD + 1)
    finally:
        await file.close()
    if len(raw) > MAX_UPLOAD:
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
    return get_settings(request)


class KeyName(BaseModel):
    name: str = Field(min_length=1, max_length=80)


@app.get("/api/keys", dependencies=[Depends(admin)])
def list_keys(request: Request):
    with store(request).connect() as db:
        return [dict(row) for row in db.execute("SELECT id,name FROM keys ORDER BY rowid DESC")]


@app.post("/api/keys", dependencies=[Depends(admin)])
def create_key(request: Request, payload: KeyName):
    identifier = uuid4().hex
    key = secrets.token_urlsafe(32)
    with store(request).connect() as db:
        db.execute("INSERT INTO keys VALUES (?,?,?)", (identifier, payload.name, digest(key)))
    return {"id": identifier, "key": key}


@app.delete("/api/keys/{identifier}", dependencies=[Depends(admin)])
def revoke_key(request: Request, identifier: str):
    with store(request).connect() as db:
        db.execute("DELETE FROM keys WHERE id=?", (identifier,))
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
