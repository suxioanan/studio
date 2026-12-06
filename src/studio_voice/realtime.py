import asyncio
import io
import json
import os
import re
import time
import wave

import numpy as np
from fastapi import HTTPException, WebSocket

FRAME_BYTES = 1024
SAMPLE_RATE = 16000
MAX_FRAMES = 375


def llm_config():
    return {name: os.getenv("LLM_" + name.upper(), "") for name in ("base_url", "api_key", "model")}


def wav_input(raw):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(raw)
    return buffer.getvalue()


class Segmenter:
    def __init__(self, engine):
        self.engine = engine
        self.state = np.zeros((2, 1, 128), np.float32)
        self.context = np.zeros(64, np.float32)
        self.preroll = []
        self.active = []
        self.silence = self.voiced = 0
        self.last_voiced_at = None

    def feed(self, raw):
        frame = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
        score, self.state = self.engine.run(None, {
            "input": np.concatenate((self.context, frame))[None, :],
            "state": self.state, "sr": np.array(SAMPLE_RATE, np.int64),
        })
        self.context = frame[-64:]
        voiced = score.item() >= 0.5
        if voiced:
            self.last_voiced_at = time.perf_counter()
        if not self.active:
            self.preroll = (self.preroll + [raw])[-8:]
            self.voiced = self.voiced + 1 if voiced else 0
            if self.voiced >= 5:
                self.active, self.preroll = self.preroll, []
                return "start", None
            return None, None
        self.active.append(raw)
        self.silence = 0 if voiced else self.silence + 1
        if self.silence >= 10 or len(self.active) >= MAX_FRAMES:
            return "end", self.flush()
        if len(self.active) % 32 == 0:
            return "partial", b"".join(self.active)
        return None, None

    def flush(self):
        raw = b"".join(self.active)
        self.active.clear()
        self.silence = self.voiced = 0
        return raw


SENTENCE_END = re.compile(r"[。！？；!?\n]|\.(?=\s)")
COMMA = re.compile(r"[，、,；;：:]")
INCOMPLETE_START = re.compile(r"^(?:如果|因为|当|虽然|假如|只要|除非|例如|比如|if\b|because\b|although\b|when\b)", re.I)
INCOMPLETE_END = re.compile(r"(?:或者|但是|而且|以及|比如|以及其他|and\b|or\b|but\b|the\b)$", re.I)
PROTECTED = re.compile(r"https?://[^\s，。！？；]+|\d+(?:[.,:/-]\d+)+|[\w.+-]+@[\w.-]+|\b(?:Mr|Mrs|Ms|Dr|Prof|vs|etc)\.", re.I)
OPENERS = "（(【[《<「『“"
CLOSERS = "）)】]》>」』”"


def phrase_boundary(text, first):
    protected = [(match.start(), match.end()) for match in PROTECTED.finditer(text)]
    def safe(index):
        head = text[:index]
        return (not any(start <= index < stop for start, stop in protected)
                and all(head.count(left) <= head.count(right) for left, right in zip(OPENERS, CLOSERS)))

    boundaries = [(match.end(), "sentence") for match in SENTENCE_END.finditer(text) if safe(match.start())]
    for match in COMMA.finditer(text):
        head = text[:match.start()].strip()
        tail = text[match.end():]
        if (8 <= len(head) <= 55 and safe(match.start()) and not INCOMPLETE_START.search(head)
                and not INCOMPLETE_END.search(head)
                and not (match.group() in ",:" and head[-1:].isdigit() and (not tail or tail[:1].isdigit()))):
            if first or len(text) >= 48:
                boundaries.append((match.end(), "clause"))
    if boundaries:
        return min(boundaries)[0]
    if len(text) >= 72:
        spaces = [match.start() for match in re.finditer(r"\s+", text[:68])
                  if match.start() >= 18 and safe(match.start())]
        if spaces:
            return spaces[-1]
    return None


async def reply_phrases(client, model, messages, mark):
    mark("llm_request")
    stream = await client.chat.completions.create(model=model, messages=messages, stream=True, max_tokens=512)
    pending = ""
    first = True
    async with stream:
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content or ""
            if delta:
                mark("llm_first_text")
            pending += delta
            while boundary := phrase_boundary(pending, first):
                phrase, pending = pending[:boundary], pending[boundary:]
                if phrase.strip():
                    mark("first_phrase")
                    yield phrase
                    first = False
    if pending.strip():
        mark("first_phrase")
        yield pending


async def realtime(socket: WebSocket, *, dialog: bool):
    from .main import actor, infer, ready, store

    origin = socket.headers.get("origin")
    scheme = "https" if socket.url.scheme == "wss" else "http"
    expected = os.environ.get("STUDIO_ORIGIN", f"{scheme}://{socket.headers.get('host')}")
    if (origin and origin != expected) or (socket.cookies and not origin):
        await socket.close(code=1008)
        return
    try:
        owner = actor(socket)
        ready(socket)
    except HTTPException:
        await socket.close(code=1008)
        return
    state = socket.app.state
    if getattr(state, "realtime_connections", 0) >= 4:
        await socket.close(code=1013)
        return
    state.realtime_connections = getattr(state, "realtime_connections", 0) + 1
    segmenter = Segmenter(state.engines.vad)
    messages = []
    config = llm_config()
    llm_enabled = bool(dialog and config["base_url"] and config["model"])
    generation = 0
    task = None
    partial = None
    send_lock = asyncio.Lock()

    async def emit(event, **fields):
        async with send_lock:
            await socket.send_json({"type": event, **fields})

    async def recognize(raw, final, mark):
        if final:
            wav = wav_input(raw)
            def transcribe(engines):
                mark("asr_start")
                text = engines.transcribe(wav, "zh", 0)
                mark("asr_text")
                store(socket).save(owner, "asr", text, wav)
                return text
            mark("asr_queued")
            return await infer(socket, "asr", transcribe)
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
        return await infer(socket, "asr", lambda engines: engines.asr.generate(
            samples, language="zh", temperature=0, verbose=False).text)

    async def process(raw, turn, final, endpoint=None, last_voice=None, endpoint_type=None):
        timings = {}

        def mark(name):
            timings.setdefault(name, time.perf_counter())

        async def publish_timings():
            if endpoint is not None and turn == generation:
                measures = {key: round((value - endpoint) * 1000, 1) for key, value in timings.items()}
                if last_voice is not None:
                    measures["vad_tail_ms"] = round((endpoint - last_voice) * 1000, 1)
                await emit("metrics.turn", turn=turn, endpoint=endpoint_type, timings_ms=measures)

        try:
            text = await recognize(raw, final, mark)
            if turn != generation:
                return
            await emit("transcript.final" if final else "transcript.partial", text=text, turn=turn)
            if not (final and llm_enabled and text.strip()):
                if final:
                    await publish_timings()
                return
            from openai import AsyncOpenAI
            voice = store(socket).get_reply_voice()
            if voice not in state.engines.voices:
                from .store import DEFAULT_REPLY_VOICE
                voice = DEFAULT_REPLY_VOICE
            conversation = [*messages[-18:], {"role": "user", "content": text}]
            reply = []
            phrases = asyncio.Queue(maxsize=3)
            async with AsyncOpenAI(base_url=config["base_url"], api_key=config["api_key"] or "local",
                                   timeout=30, max_retries=0) as client:
                async def read_reply():
                    async for phrase in reply_phrases(client, config["model"], conversation, mark):
                        await phrases.put(phrase)
                    await phrases.put(None)

                reader = asyncio.create_task(read_reply())
                try:
                    while True:
                        take = asyncio.create_task(phrases.get())
                        try:
                            done, _ = await asyncio.wait((take, reader), return_when=asyncio.FIRST_COMPLETED)
                            if reader in done:
                                reader.result()
                            phrase = await take
                        finally:
                            if not take.done():
                                take.cancel()
                        if phrase is None or turn != generation:
                            break
                        reply.append(phrase)
                        await emit("reply.delta", text=phrase, turn=turn, voice=voice)

                        def synth(engines):
                            mark("tts_start")
                            audio = engines.synthesize(phrase.strip(), voice, "z", 1.1)
                            mark("tts_audio")
                            store(socket).save(owner, "tts", phrase, audio)
                            return audio

                        mark("tts_queued")
                        audio = await infer(socket, "tts", synth)
                        async with send_lock:
                            if turn != generation:
                                return
                            await socket.send_bytes(audio[44:])
                            mark("pcm_sent")
                        if len(reply) == 1:
                            await publish_timings()
                finally:
                    if not reader.done():
                        reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
            if turn == generation:
                messages[:] = [*conversation, {"role": "assistant", "content": "".join(reply)}]
                await emit("reply.done", turn=turn)
        except asyncio.CancelledError:
            raise
        except Exception:
            if turn == generation:
                await emit("error", message="实时处理失败，请检查模型状态或 LLM 配置")

    async def interrupt():
        nonlocal generation
        generation += 1
        for pending in (task, partial):
            if pending and not pending.done():
                pending.cancel()
        await emit("speech.start", turn=generation)

    try:
        await socket.accept()
        await emit("ready", input_rate=SAMPLE_RATE, output_rate=24000, frame_bytes=FRAME_BYTES, llm=llm_enabled)
        while True:
            packet = await asyncio.wait_for(socket.receive(), timeout=120)
            if packet["type"] == "websocket.disconnect":
                break
            raw = packet.get("bytes")
            if raw is not None:
                if len(raw) != FRAME_BYTES:
                    await socket.close(code=1003)
                    break
                event, audio = await asyncio.to_thread(segmenter.feed, raw)
                if event == "start":
                    await interrupt()
                elif event == "partial" and (not partial or partial.done()):
                    partial = asyncio.create_task(process(audio, generation, False))
                elif event == "end":
                    if partial:
                        partial.cancel()
                    task = asyncio.create_task(process(
                        audio, generation, True, time.perf_counter(), segmenter.last_voiced_at, "vad"))
            else:
                try:
                    command = json.loads(packet.get("text") or "{}")
                except ValueError:
                    command = {}
                if isinstance(command, dict) and command.get("type") == "commit":
                    if audio := segmenter.flush():
                        if partial:
                            partial.cancel()
                        task = asyncio.create_task(process(
                            audio, generation, True, time.perf_counter(), segmenter.last_voiced_at, "commit"))
                else:
                    await emit("error", message="未知实时指令")
    except TimeoutError:
        await socket.close(code=1000)
    finally:
        state.realtime_connections -= 1
        for pending in (task, partial):
            if pending:
                pending.cancel()
        await asyncio.gather(*(pending for pending in (task, partial) if pending), return_exceptions=True)
