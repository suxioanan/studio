import asyncio
import io
import json
import logging
import os
import re
import sqlite3
import time
import wave
from collections import deque

import numpy as np
from fastapi import HTTPException, WebSocket

FRAME_BYTES = 1024
SAMPLE_RATE = 16000
MAX_FRAMES = 375
BARGE_IN_FRAMES = 5  # Allow short spoken commands to reach semantic confirmation.
BARGE_IN_WINDOW = 10
BARGE_IN_SCORE = 0.65
BARGE_IN_RMS = 0.007
logger = logging.getLogger(__name__)


def llm_config():
    return {name: os.getenv("LLM_" + name.upper(), "") for name in ("base_url", "api_key", "model")}


def wav_input(raw):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(raw)
    return buffer.getvalue()


class ReplyPlayback:
    def __init__(self):
        self.reset()

    def reset(self):
        self.sending = False
        self.client_playing = False
        self.audio_ends_at = 0.0

    def begin(self):
        self.sending = True

    def sent_audio(self, pcm):
        self.begin()
        # PCM is 24 kHz signed 16-bit mono.
        self.audio_ends_at = max(self.audio_ends_at, time.monotonic()) + len(pcm) / 48000

    def finish(self):
        self.sending = False

    def report(self, active):
        self.client_playing = active
        if not active and not self.sending:
            self.audio_ends_at = min(self.audio_ends_at, time.monotonic())

    def speech_gate_required(self):
        return self.sending or self.client_playing or time.monotonic() < self.audio_ends_at + 0.45



class Segmenter:
    def __init__(self, engine):
        self.engine = engine
        self.state = np.zeros((2, 1, 128), np.float32)
        self.context = np.zeros(64, np.float32)
        self.preroll = []
        self.active = []
        self.silence = self.voiced = 0
        self.last_voiced_at = None
        self.guarded = False
        self.barge_in_votes = deque(maxlen=BARGE_IN_WINDOW)

    def feed(self, raw, guarded=False):
        frame = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
        score, self.state = self.engine.run(None, {
            "input": np.concatenate((self.context, frame))[None, :],
            "state": self.state, "sr": np.array(SAMPLE_RATE, np.int64),
        })
        self.context = frame[-64:]
        probability = score.item()
        voiced = probability >= 0.5
        if voiced:
            self.last_voiced_at = time.perf_counter()
        if not self.active:
            if guarded != self.guarded:
                self.guarded = guarded
                self.voiced = 0
                self.barge_in_votes.clear()
            self.preroll = (self.preroll + [raw])[-(BARGE_IN_WINDOW + 3 if guarded else 8):]
            if guarded:
                audible = probability >= BARGE_IN_SCORE and np.sqrt(np.mean(frame * frame)) >= BARGE_IN_RMS
                self.barge_in_votes.append(bool(audible))
                started = audible and sum(self.barge_in_votes) >= BARGE_IN_FRAMES
            else:
                self.voiced = self.voiced + 1 if voiced else 0
                started = self.voiced >= 5
            if started:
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
        self.barge_in_votes.clear()
        self.silence = self.voiced = 0
        return raw


INTERRUPTION_CUE = re.compile(
    r"^(?:请先|麻烦先|请|麻烦)?(?:等一下|等一等|稍等一下|先停一下|停一下|暂停一下|"
    r"(?:我)?打断一下|我想插一句|我想问一下|studio\s*voice|"
    r"(?:等下|稍等|先停|暂停|我想问)(?=$|[\s，。！？、；：,.!?;:]|我|你|帮|先))",
    re.IGNORECASE,
)


def is_stop_command(text):
    compact = re.sub(r"[\s，。！？、；：,.!?;:「」“”]", "", text)
    return bool(re.fullmatch(r"(?:(?:打[断斷](?:一下)?|不[对對]|停一下|暂停(?:一下)?|暫停(?:一下)?))+", compact))


def is_interruption(text):
    if is_stop_command(text):
        return True
    spoken = text.strip().lstrip("，。！？、；：,.!?;:「“")
    if INTERRUPTION_CUE.match(spoken):
        return True
    if sum(char.isalnum() for char in spoken) < 4:
        return False
    return bool(re.search(
        r"[？?]$|[吗嗎么麼呢][。！!？?]?$|为什么|為什麼|什么|什麼|怎么|怎麼|"
        r"多少|哪里|哪裡|哪儿|哪兒|星期几|星期幾|几点|幾點|能不能|可不可以|"
        r"^(?:请问|請問|请你|請你|帮我|幫我|告诉我|告訴我|你先听我|你先聽我|听我说|聽我說|我想补充|我想補充|我的意思是)",
        spoken,
    ))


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
            if first or len(head) >= 16 or len(text) >= 48:
                boundaries.append((match.end(), "clause"))
    if boundaries:
        return min(boundaries)[0]
    if len(text) >= 72:
        spaces = [match.start() for match in re.finditer(r"\s+", text[:68])
                  if match.start() >= 18 and safe(match.start())]
        if spaces:
            return spaces[-1]
    return None


async def reply_phrases(client, model, messages, mark, *, disable_thinking=False):
    mark("llm_request")
    options = {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}} if disable_thinking else {}
    stream = await client.chat.completions.create(
        model=model, messages=messages, stream=True, max_tokens=512, **options,
    )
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
                    if any(char.isalnum() for char in phrase):
                        mark("first_phrase")
                        first = False
                    yield phrase
    if pending.strip():
        if any(char.isalnum() for char in pending):
            mark("first_phrase")
        yield pending


async def speech_phrases(queue):
    """Keep short comma-separated lists together, with a bounded wait for streamed text."""
    phrase = await queue.get()
    while phrase is not None:
        if isinstance(phrase, Exception):
            raise phrase
        deadline = asyncio.get_running_loop().time() + 0.18
        following = None
        have_following = False
        while len(phrase) < 44 and not SENTENCE_END.search(phrase):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                following = await asyncio.wait_for(queue.get(), remaining)
            except TimeoutError:
                break
            have_following = True
            if not isinstance(following, str) or len(phrase) + len(following) > 56:
                break
            phrase += following
            have_following = False
        yield phrase
        phrase = following if have_following else await queue.get()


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
    disable_thinking = os.getenv("LLM_DISABLE_THINKING") == "1"
    partial_enabled = not (dialog and state.runtime.device == "CPU")
    generation = 0
    interrupted_turn = None
    playback = ReplyPlayback()
    candidate_utterance = False
    confirmation = None
    early_confirmation = None
    utterance = 0
    task = None
    partial = None
    send_lock = asyncio.Lock()

    async def emit(event, **fields):
        async with send_lock:
            if fields.get("turn") == interrupted_turn and interrupted_turn is not None and event != "reply.interrupted":
                return
            await socket.send_json({"type": event, **fields})

    async def recognize(raw, final, mark, *, persist=True):
        if final:
            wav = wav_input(raw)
            def transcribe(engines):
                mark("asr_start")
                text = engines.transcribe(wav, "zh", 0)
                mark("asr_text")
                if persist:
                    store(socket).save(owner, "asr", text, wav)
                return text
            mark("asr_queued")
            return await infer(socket, "asr", transcribe, confirmation=not persist)
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
        return await infer(socket, "asr", lambda engines: engines.transcribe_samples(samples, "zh", 0))

    async def process(raw, turn, final, endpoint=None, last_voice=None, endpoint_type=None,
                      *, confirmed_text=None, timings=None):
        timings = {} if timings is None else timings
        stage = "asr"
        audio_chunks = 0
        audio_bytes = 0

        def mark(name):
            timings.setdefault(name, time.perf_counter())

        async def publish_timings():
            if endpoint is not None and turn == generation:
                measures = {key: round((value - endpoint) * 1000, 1) for key, value in timings.items()}
                if last_voice is not None:
                    measures["vad_tail_ms"] = round((endpoint - last_voice) * 1000, 1)
                await emit("metrics.turn", turn=turn, endpoint=endpoint_type, timings_ms=measures)

        try:
            if final and turn == generation:
                await emit("speech.end", turn=turn)
            text = confirmed_text if confirmed_text is not None else await recognize(raw, final, mark)
            if turn != generation:
                return
            if confirmed_text is not None:
                await asyncio.to_thread(store(socket).save, owner, "asr", text, wav_input(raw))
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
            first_pcm_reported = False
            stage = "llm"
            async with AsyncOpenAI(base_url=config["base_url"], api_key=config["api_key"] or "local",
                                   timeout=30, max_retries=0) as client:
                async def read_reply():
                    try:
                        async for phrase in reply_phrases(
                            client, config["model"], conversation, mark, disable_thinking=disable_thinking,
                        ):
                            await phrases.put(phrase)
                    except Exception as error:
                        await phrases.put(error)
                    else:
                        await phrases.put(None)

                async def save_audio(phrase, audio):
                    try:
                        await asyncio.to_thread(store(socket).save, owner, "tts", phrase, audio)
                    except (OSError, sqlite3.Error) as error:
                        logger.warning("Realtime turn=%s audio history save failed: %s",
                                       turn, type(error).__name__)

                reader = asyncio.create_task(read_reply())
                saving = None
                try:
                    async for phrase in speech_phrases(phrases):
                        if turn != generation:
                            break
                        reply.append(phrase)
                        await emit("reply.delta", text=phrase, turn=turn, voice=voice)
                        if not any(char.isalnum() for char in phrase):
                            continue

                        def synth(engines):
                            mark("tts_start")
                            audio = engines.synthesize(phrase.strip(), voice, "z", 1.1)
                            mark("tts_audio")
                            return audio

                        stage = "tts"
                        mark("tts_queued")
                        audio = await infer(socket, "tts", synth)
                        async with send_lock:
                            if turn != generation or turn == interrupted_turn:
                                return
                            pcm = audio[44:]
                            playback.sent_audio(pcm)
                            await socket.send_bytes(pcm)
                            audio_chunks += 1
                            audio_bytes += len(pcm)
                            mark("pcm_sent")
                        if not first_pcm_reported:
                            first_pcm_reported = True
                            await publish_timings()
                        if saving is not None:
                            await saving
                        saving = asyncio.create_task(save_audio(phrase, audio))
                        stage = "llm"
                finally:
                    if not reader.done():
                        reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
                    if saving is not None:
                        await saving
            if turn == generation and not first_pcm_reported:
                await emit("error", message="本轮未生成可播报的回复，可以继续讲话", stage="tts", turn=turn)
                return
            if turn == generation:
                playback.finish()
                messages[:] = [*conversation, {"role": "assistant", "content": "".join(reply)}]
                await emit("reply.done", turn=turn, audio_chunks=audio_chunks,
                           audio_ms=round(audio_bytes / 48, 1))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if turn == generation:
                logger.warning("Realtime turn=%s stage=%s error=%s status=%s", turn, stage,
                               type(error).__name__, getattr(error, "status_code", None))
                message = ("后续语音合成失败，已收到的音频会继续播放"
                           if stage == "tts" and audio_chunks else "实时处理失败，请检查模型状态或 LLM 配置")
                if final:
                    await emit("error", message=message, stage=stage, turn=turn)
        finally:
            if final and turn == generation:
                playback.finish()

    async def interrupt():
        nonlocal generation
        generation += 1
        turn = generation
        playback.reset()
        for pending in (task, partial):
            if pending and not pending.done():
                pending.cancel()
        await emit("speech.start", turn=turn)
        return turn

    async def button_interrupt(target):
        nonlocal interrupted_turn, segmenter, candidate_utterance
        if type(target) is not int or target < 1 or target != generation:
            status = "ignored"
        elif target == interrupted_turn:
            status = "already_interrupted"
        else:
            interrupted_turn = target
            for pending in (task, partial, confirmation, early_confirmation):
                if pending and not pending.done():
                    pending.cancel()
            playback.reset()
            segmenter = Segmenter(state.engines.vad)
            candidate_utterance = False
            status = "interrupted"
        await emit("reply.interrupted", turn=target if type(target) is int else None, status=status)

    async def confirm_interruption(raw, turn, utterance_id, endpoint, last_voice, endpoint_type):
        nonlocal task
        timings = {}
        try:
            text = await recognize(raw, True, lambda name: timings.setdefault(name, time.perf_counter()),
                                   persist=False)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.info("Barge-in confirmation skipped: %s", type(error).__name__)
            return
        if turn != generation or utterance_id != utterance or not is_interruption(text):
            return
        new_turn = await interrupt()
        if is_stop_command(text):
            return
        if new_turn == generation:
            if llm_enabled:
                playback.begin()
            task = asyncio.create_task(process(raw, new_turn, True, endpoint, last_voice, endpoint_type,
                                               confirmed_text=text, timings=timings))

    async def check_open_utterance(raw, turn, utterance_id):
        nonlocal candidate_utterance
        try:
            text = await recognize(raw, True, lambda _: None, persist=False)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.info("Early barge-in confirmation skipped: %s", type(error).__name__)
            return
        if (turn != generation or utterance_id != utterance or
                not candidate_utterance or not is_interruption(text)):
            return
        # Clear the old reply now and leave the active input buffer intact.
        candidate_utterance = False
        await interrupt()

    def finish_utterance(raw, endpoint_type):
        nonlocal task, confirmation, candidate_utterance
        if partial:
            partial.cancel()
        endpoint = time.perf_counter()
        last_voice = segmenter.last_voiced_at
        if candidate_utterance:
            candidate_utterance = False
            if early_confirmation and not early_confirmation.done():
                early_confirmation.cancel()
            if confirmation and not confirmation.done():
                confirmation.cancel()
            confirmation = asyncio.create_task(confirm_interruption(
                raw, generation, utterance, endpoint, last_voice, endpoint_type))
        else:
            if llm_enabled:
                playback.begin()
            task = asyncio.create_task(process(raw, generation, True, endpoint, last_voice, endpoint_type))

    try:
        await socket.accept()
        await emit("ready", input_rate=SAMPLE_RATE, output_rate=24000, frame_bytes=FRAME_BYTES,
                   llm=llm_enabled, playback_guard=dialog, button_interrupt=dialog)
        while True:
            packet = await asyncio.wait_for(socket.receive(), timeout=120)
            if packet["type"] == "websocket.disconnect":
                break
            raw = packet.get("bytes")
            if raw is not None:
                if len(raw) != FRAME_BYTES:
                    await socket.close(code=1003)
                    break
                protected = playback.speech_gate_required()
                event, audio = await asyncio.to_thread(segmenter.feed, raw, protected)
                if event == "start":
                    utterance += 1
                    if early_confirmation and not early_confirmation.done():
                        early_confirmation.cancel()
                    candidate_utterance = protected or playback.speech_gate_required()
                    if not candidate_utterance:
                        if confirmation and not confirmation.done():
                            confirmation.cancel()
                        await interrupt()
                elif event == "partial" and candidate_utterance:
                    if not early_confirmation or early_confirmation.done():
                        early_confirmation = asyncio.create_task(check_open_utterance(audio, generation, utterance))
                elif event == "partial" and partial_enabled and not candidate_utterance and (not partial or partial.done()):
                    partial = asyncio.create_task(process(audio, generation, False))
                elif event == "end":
                    finish_utterance(audio, "vad")
            else:
                try:
                    command = json.loads(packet.get("text") or "{}")
                except ValueError:
                    command = {}
                if isinstance(command, dict) and command.get("type") == "commit":
                    if audio := segmenter.flush():
                        finish_utterance(audio, "commit")
                elif dialog and isinstance(command, dict) and command.get("type") == "interrupt":
                    await button_interrupt(command.get("turn"))
                elif (dialog and isinstance(command, dict) and command.get("type") == "playback"
                      and isinstance(command.get("active"), bool)):
                    if interrupted_turn != generation and ("turn" not in command or command["turn"] == generation):
                        playback.report(command["active"])
                else:
                    await emit("error", message="未知实时指令")
    except TimeoutError:
        await socket.close(code=1000)
    finally:
        state.realtime_connections -= 1
        for pending in (task, partial, confirmation, early_confirmation):
            if pending:
                pending.cancel()
        await asyncio.gather(*(pending for pending in (task, partial, confirmation, early_confirmation) if pending), return_exceptions=True)
