"""Ephemeral real Studio HTTP server for the third-party browser test.

Only the acoustic embedding is synthetic. No application settings, service
ports, browser accounts or live databases are used.
"""
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

import uvicorn

from studio_voice import main
from studio_voice.speaker_profiles import SpeakerProfiles
from studio_voice.store import Store, digest
from studio_voice.transcription_jobs import Queue
from test_voiceprint import Configured, sample


def main_fixture():
    with TemporaryDirectory(prefix="studio-api-browser-") as home, socket.socket() as listener:
        db = Store(Path(home))
        with db.connect() as conn:
            conn.execute("INSERT INTO admin VALUES (1,'only-a-fixture')")
            conn.execute("INSERT INTO sessions VALUES (?,?)",
                         (digest("browser-fixture-admin-session"), time.time() + 120))
            conn.executemany("INSERT INTO keys VALUES (?,?,?)", [
                ("browser-fixture-reader", "Fixture read", digest("browser-test-identify-key")),
                ("browser-fixture-ordinary", "Fixture ordinary", digest("browser-test-ordinary-key")),
            ])
            conn.execute("INSERT INTO speaker_key_access VALUES ('browser-fixture-reader','identify')")
            now = time.time()
            conn.execute("""INSERT INTO transcription_jobs
                 (id,owner,request_key,signature,name,language,status,source_bytes,created_at,expires_at,done,total,segments)
                 VALUES (?,'admin','editor-fixture','editor-fixture','subtitle-fixture.wav','zh','completed',0,?,?,1,1,?)""",
                 ("e"*32, now, now+300, '[{"start":0,"end":2,"text":"原始转录结果"}]'))
        engine = Configured(db)
        profiles = SpeakerProfiles(engine)
        person = profiles.enroll("admin", "demo.user", True, [sample(.07), sample(.08), sample(.09)])
        profiles.grants(person["id"], ["browser-fixture-reader"], True)
        main.app.state.store = db
        main.app.state.transcription_jobs = Queue(db)
        main.app.state.speaker = engine
        main.app.state.profiles = profiles
        main.app.state.engines = None
        main.app.state.model_transition = False
        main.app.state.pending = 0
        main.app.state.runtime = SimpleNamespace(device="fixture")
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        print(listener.getsockname()[1], flush=True)
        try:
            server = uvicorn.Server(uvicorn.Config(main.app, lifespan="off", access_log=False, log_level="error"))
            server.run(sockets=[listener])
        finally:
            engine.close()


if __name__ == "__main__":
    main_fixture()
