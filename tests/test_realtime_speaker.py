"""Authenticated Studio WebSocket regression with synthetic PCM and a fake matcher."""

import asyncio
import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import numpy as np
from fastapi.testclient import TestClient
from starlette.datastructures import State
from starlette.websockets import WebSocketDisconnect

from studio_voice import main, realtime
from studio_voice.integrations import Integrations
from studio_voice.realtime import FRAME_BYTES
from studio_voice.speaker import VoiceprintError
from studio_voice.store import Store, digest


OWNER = "test-owner"
AUTH = {"Authorization": "Bearer temporary-test-key"}
URL = "/v1/realtime"
FOCUS_URL = "ws://127.0.0.1" + URL + "?speaker_filter=1&speaker_focus=1"
LOCAL_HEADERS = {"Cookie": "studio_session=focus-fixture", "Origin":"http://127.0.0.1"}


class Engines:
    def __init__(self):
        self.vad = self
        self.transcribed = []
        self.text = "fixture"
        self.voices = []

    def run(self, _, data):
        # Positive-amplitude PCM simulates a voiced frame. No real audio is read.
        voiced = bool(np.max(data["input"]) > 0.05)
        return np.array([float(voiced)]), data["state"]

    def transcribe(self, wav, *_):
        self.transcribed.append(("final", wav))
        return self.text

    def transcribe_samples(self, samples, *_):
        self.transcribed.append(("partial", samples.size))
        return "partial fixture"

    def synthesize(self, phrase, *_):
        return b"\0" * 44 + phrase.encode()


class Speaker:
    def __init__(self):
        self.result = "match"
        self.checks = []
        self.block_first = None
        self.cancelled = None

    def verify_pcm(self, owner, raw):
        self.checks.append((owner, len(raw)))
        if isinstance(self.result, Exception):
            raise self.result
        return {"status": self.result}

    async def run(self, function, *args):
        if self.block_first is not None and not self.block_first.is_set():
            self.block_first.set()
            try:
                await asyncio.sleep(20)
            except asyncio.CancelledError:
                self.cancelled.set()
                # Simulate a worker completing with a stale positive after cancellation.
                return {"status": "match"}
        return function(*args)


def socket_receive(socket):
    async def receive():
        with anyio.fail_after(4):
            return await socket._send_rx.receive()

    return socket.portal.call(receive)


def packet(socket):
    return json.loads(socket_receive(socket)["text"])


def voice(socket, frames=36, *, commit=True):
    pcm = (11000).to_bytes(2, "little", signed=True) * (FRAME_BYTES // 2)
    for _ in range(frames):
        socket.send_bytes(pcm)
    if commit:
        socket.send_json({"type": "commit"})


class RealtimeSpeakerTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.engine = Engines()
        self.speaker = Speaker()
        self.store = Store(Path(stack.enter_context(TemporaryDirectory())))
        with self.store.connect() as db:
            db.execute("INSERT INTO keys VALUES (?,?,?)", (OWNER, "Fixture", digest("temporary-test-key")))
        executor = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        state = State({
            "engines": self.engine, "runtime": SimpleNamespace(device="GPU"),
            "pool": executor, "confirmation_pool": None,
            "speaker": self.speaker, "store": self.store, "model_transition": False,
            "pending": 0, "pending_lock": Lock()
        })
        stack.enter_context(patch.object(main.app, "state", state))
        stack.enter_context(patch.dict(os.environ, {"LLM_BASE_URL": "", "LLM_MODEL": ""}))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def history(self):
        with self.store.connect() as db:
            return [tuple(row) for row in db.execute("SELECT owner,kind,text FROM history")]

    def focused_client(self):
        with self.store.connect() as db:
            db.execute("INSERT INTO sessions VALUES (?,?)", (digest("focus-fixture"), time.time()+300))
        client = TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 43444))
        self.addCleanup(client.close)
        return client

    def test_focus_requires_local_session_and_explicit_filter(self):
        client = self.focused_client()
        for path, headers in [
            ("ws://127.0.0.1"+URL+"?speaker_focus=1", LOCAL_HEADERS), (FOCUS_URL, AUTH),
            (FOCUS_URL, {}), (FOCUS_URL+"&speaker_focus=0", LOCAL_HEADERS),
            (FOCUS_URL, {**LOCAL_HEADERS,"Host":"other.example"}),
        ]:
            with self.assertRaises(WebSocketDisconnect) as closed:
                with client.websocket_connect(path, headers=headers): pass
            self.assertEqual(closed.exception.code, 1008)

    def test_focus_ignores_non_target_and_ack_then_accepts_content(self):
        with self.focused_client().websocket_connect(FOCUS_URL, headers=LOCAL_HEADERS) as socket:
            self.assertTrue(packet(socket)["speaker_focus"])
            socket.send_json({"type": "playback", "active": True})
            self.speaker.result = "no_match"
            voice(socket)
            self.assertEqual(packet(socket), {"type":"speaker.rejected","reason":"no_match"})
            self.assertEqual(packet(socket), {"type":"focus.outcome","result":"no_match"})
            self.assertEqual(self.engine.transcribed, [])
            self.speaker.result = "match"
            self.engine.text = "嗯，好的。"
            voice(socket)
            self.assertEqual(packet(socket), {"type":"focus.outcome","result":"acknowledgement"})
            self.assertEqual(self.history(), [])
            self.engine.text = "我们还是用昨天的设计方案。"
            voice(socket)
            self.assertEqual(packet(socket), {"type":"speech.start","turn":1})
            cut = packet(socket)
            self.assertEqual((cut["type"], cut["result"], cut["early"]), ("focus.outcome","interrupted",False))
            self.assertGreaterEqual(cut["decision_ms"], 0)
            self.assertEqual(packet(socket)["type"], "speech.end")
            self.assertEqual(packet(socket)["text"], self.engine.text)
        self.assertEqual(len(self.history()), 1)

    def test_focus_explicit_prefix_can_stop_before_commit_but_final_still_verified(self):
        with self.focused_client().websocket_connect(FOCUS_URL, headers=LOCAL_HEADERS) as socket:
            packet(socket)
            socket.send_json({"type":"playback","active":True})
            self.engine.text = "打断一下。"
            voice(socket, frames=realtime.FOCUS_EARLY_FRAMES, commit=False)
            self.assertEqual(packet(socket), {"type":"speech.start","turn":1})
            event = packet(socket)
            self.assertEqual((event["result"], event["early"]), ("interrupted", True))
            self.speaker.result = "no_match"  # Full audio can differ from a verified prefix.
            voice(socket, frames=3)
            self.assertEqual(packet(socket)["reason"], "no_match")
            self.assertEqual(packet(socket), {"type":"focus.outcome","result":"no_match","input_ended":True})
        self.assertEqual(len(self.speaker.checks), 2)
        self.assertEqual(len(self.engine.transcribed), 1)
        self.assertEqual(self.history(), [])

    def test_focus_ack_and_stop_rules(self):
        expected = {"嗯嗯嗯": "acknowledgement","好的，好的。":"acknowledgement","快停一下": "unclear",
                    "暂停一下。": "stop","不对。": "stop","我想问一下价格":"content","还可以使用本地安装方式":"content"}
        for phrase, category in expected.items():
            self.assertEqual(realtime.focus_intent(phrase), category, phrase)

    def test_open_integration_socket_closes_when_its_key_is_revoked(self):
        manager = Integrations(self.store)
        key = manager.create("Realtime test application", "all", 30, 1)
        headers = {"Authorization": "Bearer " + key["key"]}
        with patch.object(realtime, "INTEGRATION_KEY_RECHECK_SECONDS", .05):
            with self.client.websocket_connect(URL, headers=headers) as socket:
                self.assertEqual(packet(socket)["type"], "ready")
                manager.revoke(key["application_id"], key["id"])
                closed = socket_receive(socket)
                self.assertEqual((closed["type"], closed["code"]), ("websocket.close", 1008))
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect(URL, headers=headers):
                    pass

    def test_rejected_speaker_cannot_send_fragments_to_asr_or_history(self):
        self.speaker.result = "no_match"
        with self.client.websocket_connect(URL + "?speaker_filter=1", headers=AUTH) as socket:
            self.assertTrue(packet(socket)["speaker_filter"])
            voice(socket)
            self.assertEqual(packet(socket), {"type": "speaker.rejected", "reason": "no_match"})
        self.assertEqual(self.speaker.checks, [(OWNER, 36 * FRAME_BYTES)])
        self.assertEqual(self.engine.transcribed, [])
        self.assertEqual(self.history(), [])

    def test_positive_speaker_only_creates_one_final_turn(self):
        with self.client.websocket_connect(URL + "?speaker_filter=1", headers=AUTH) as socket:
            self.assertEqual(packet(socket)["type"], "ready")
            voice(socket)
            self.assertEqual(packet(socket), {"type": "speech.start", "turn": 1})
            self.assertEqual(packet(socket), {"type": "speech.end", "turn": 1})
            self.assertEqual(packet(socket), {"type": "transcript.final", "text": "fixture", "turn": 1})
        self.assertEqual(self.speaker.checks, [(OWNER, 36 * FRAME_BYTES)])
        self.assertEqual([kind for kind, _ in self.engine.transcribed], ["final"])
        self.assertEqual(self.history(), [(OWNER, "asr", "fixture")])

    def test_error_reasons_fail_closed_before_asr(self):
        for result, reason in [
            ("too_short", "too_short"), (VoiceprintError(409, "not_enrolled"), "not_enrolled"),
            (VoiceprintError(429, "busy"), "unavailable"), (RuntimeError("private context"), "unavailable")
        ]:
            with self.subTest(reason=reason):
                self.speaker.result = result
                with self.client.websocket_connect(URL + "?speaker_filter=1", headers=AUTH) as socket:
                    self.assertEqual(packet(socket)["type"], "ready")
                    voice(socket, frames=6)
                    self.assertEqual(packet(socket), {"type": "speaker.rejected", "reason": reason})
        self.assertEqual(self.engine.transcribed, [])
        self.assertEqual(self.history(), [])

    def test_new_utterance_discards_pending_old_match(self):
        self.speaker.block_first, self.speaker.cancelled = Event(), Event()
        self.speaker.result = "no_match"
        with self.client.websocket_connect(URL + "?speaker_filter=1", headers=AUTH) as socket:
            packet(socket)
            voice(socket)
            self.assertTrue(self.speaker.block_first.wait(3))
            voice(socket)
            self.assertEqual(packet(socket), {"type": "speaker.rejected", "reason": "no_match"})
            self.assertTrue(self.speaker.cancelled.is_set())
        self.assertEqual(self.engine.transcribed, [])
        self.assertEqual(self.history(), [])

    def test_barge_in_checks_identity_before_asr_and_still_accepts_manual_stop(self):
        self.speaker.result = "no_match"
        self.engine.text = "打断一下"
        with self.client.websocket_connect(URL + "?speaker_filter=1", headers=AUTH) as socket:
            packet(socket)
            socket.send_json({"type": "playback", "active": True})
            voice(socket, frames=42)
            self.assertEqual(packet(socket), {"type": "speaker.rejected", "reason": "no_match"})
            self.assertEqual(self.engine.transcribed, [])
            self.speaker.result = "match"
            voice(socket, frames=42)
            self.assertEqual(packet(socket), {"type": "speech.start", "turn": 1})
            self.assertEqual([kind for kind, _ in self.engine.transcribed], ["final"])
            socket.send_json({"type": "interrupt", "turn": 1})
            self.assertEqual(packet(socket), {"type": "reply.interrupted", "turn": 1, "status": "interrupted"})
        self.assertEqual(self.history(), [])  # A stop command is not a conversation entry.

    def test_rejected_barge_in_preserves_old_reply_and_audio_order(self):
        release = Event()

        class LocalClient:
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        async def phrases(*_, **__):
            yield "第一段。"
            while not release.is_set():
                await asyncio.sleep(0.01)
            yield "第二段。"

        with (patch.object(realtime, "llm_config", return_value={
                  "base_url": "http://localhost", "api_key": "", "model": "fixture"
              }),
              patch("openai.AsyncOpenAI", LocalClient),
              patch.object(realtime, "reply_phrases", phrases),
              self.client.websocket_connect(URL + "?speaker_filter=1", headers=AUTH) as socket):
            self.assertTrue(packet(socket)["llm"])
            voice(socket)
            self.assertEqual([packet(socket)["type"] for _ in range(3)],
                             ["speech.start", "speech.end", "transcript.final"])
            self.assertEqual(packet(socket)["text"], "第一段。")
            self.assertEqual(socket_receive(socket)["bytes"], "第一段。".encode())
            self.assertEqual(packet(socket)["type"], "metrics.turn")
            self.speaker.result = "no_match"
            voice(socket, frames=42, commit=False)
            for _ in range(12):
                socket.send_bytes(b"\0" * FRAME_BYTES)
            self.assertEqual(packet(socket), {"type": "speaker.rejected", "reason": "no_match"})
            release.set()
            self.assertEqual(packet(socket)["text"], "第二段。")
            self.assertEqual(socket_receive(socket)["bytes"], "第二段。".encode())
            done = packet(socket)
            self.assertEqual((done["type"], done["turn"], done["audio_chunks"]), ("reply.done", 1, 2))
        self.assertEqual([kind for kind, _ in self.engine.transcribed], ["final"])

    def test_default_preserves_partials_without_speaker_check(self):
        self.speaker.result = "no_match"
        with self.client.websocket_connect(URL, headers=AUTH) as socket:
            self.assertNotIn("speaker_filter", packet(socket))
            voice(socket, commit=False)
            self.assertEqual(packet(socket)["type"], "speech.start")
            self.assertEqual(packet(socket)["type"], "transcript.partial")
            socket.send_json({"type": "commit"})
            self.assertEqual(packet(socket)["type"], "speech.end")
            self.assertEqual(packet(socket)["type"], "transcript.final")
        self.assertEqual(self.speaker.checks, [])

    def test_wrong_query_or_unauthenticated_clients_cannot_enable_filter(self):
        for url, headers in [
            (URL + "?speaker_filter=1", {}), (URL + "?speaker_filter=yes", AUTH),
            (URL + "?speaker_filter=1&speaker_filter=0", AUTH),
            ("/v1/audio/transcriptions/realtime?speaker_filter=1", AUTH)
        ]:
            with self.assertRaises(WebSocketDisconnect) as error:
                with self.client.websocket_connect(url, headers=headers):
                    self.fail("invalid websocket was accepted")
            self.assertEqual(error.exception.code, 1008)


if __name__ == "__main__":
    unittest.main()
