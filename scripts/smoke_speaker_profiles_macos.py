"""Exercise the third-party gallery with local CAM++ and stock macOS speech."""
import argparse
import os
from pathlib import Path
import secrets
import signal
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from studio_voice import main
from studio_voice.store import digest


def smoke(model):
    with TemporaryDirectory(prefix="studio-gallery-smoke-") as location:
        folder = Path(location)
        key = folder / "private.key"
        with open(key, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
            output.write(secrets.token_bytes(32))

        def clips(voice, sentences):
            result = []
            for index, text in enumerate(sentences):
                file = folder / f"{voice}-{index}.aiff"
                subprocess.run(["/usr/bin/say", "-v", voice, "-o", str(file), text], timeout=20, check=True)
                result.append(file.read_bytes())
            return result

        first = clips("Tingting", [
            "我正在核对本周的工作安排，请按照原定时间把报告准备好。",
            "明天上午九点我们在会议室见面，先讨论接下来的测试顺序。",
            "请把更新后的文档发给同事，等收到他们的确认后再提交。",
            "这个语音实验只使用本机合成的录音，不包含任何真实员工资料。",
        ])
        second = clips("Daniel", [
            "The workshop begins tomorrow morning. Please bring your written observations.",
            "The quick report is now ready, and the next meeting is scheduled for Thursday.",
            "The prototype should return a clear result before we review it in the afternoon.",
            "Our synthetic demonstration should work on a clean computer using these stock examples.",
        ])
        third = clips("Fred", ["This third stock voice is intentionally not registered in the gallery."])[0]

        with patch.dict(os.environ, {
            "STUDIO_DATA": str(folder / "data"), "STUDIO_ORIGIN": "http://testserver",
            "STUDIO_SPEAKER_MODEL": str(model), "STUDIO_SPEAKER_KEY_FILE": str(key),
            "STUDIO_SPEAKER_THRESHOLD": ".75",
        }), patch.object(main, "load_engines", return_value=object()), TestClient(main.app) as client:
            session = secrets.token_urlsafe(16)
            with main.app.state.store.connect() as db:
                db.execute("INSERT INTO sessions VALUES (?,?)", (digest(session), time.time() + 120))
            owner = {"Cookie": f"studio_session={session}", "Origin": "http://testserver"}
            route = "/v1/audio/speaker-profiles"
            for _ in range(40):
                if client.get(route, headers=owner).json().get("available"):
                    break
                time.sleep(.15)
            else:
                raise RuntimeError("local speaker model unavailable")
            access = client.post("/api/keys", headers=owner,
                                 json={"name": "synthetic integration only", "speaker_access": "identify"})
            assert access.is_success, access.text
            identity = access.json()
            partner = {"Authorization": f"Bearer {identity['key']}"}

            def enroll(username, audio):
                response = client.post(route, data={"username": username, "consent": "true"}, headers=owner,
                                       files=[("samples", ("sample.aiff", clip, "audio/aiff")) for clip in audio[:3]])
                assert response.status_code == 201, response.text
                return response.json()["id"]

            def identify(audio, target=None):
                return client.post(route + "/identify", headers=partner, data={"username": target} if target else {},
                                   files={"file": ("sample.aiff", audio, "audio/aiff")})

            a = enroll("stock-a", first)
            b = enroll("stock-b", second)
            assert client.get(route, headers=partner).json()["profiles"] == []
            assert identify(first[3], "stock-a").status_code == 404

            def share(profile, keys, consent=False):
                return client.put(f"/api/speaker-profiles/{profile}/grants", headers=owner,
                                  json={"key_ids": keys, "consent": consent})

            assert share(a, [identity["id"]]).status_code == 400
            assert share(a, [identity["id"]], True).is_success
            result = identify(first[3], "stock-a")
            assert result.json() == {"status": "match", "speaker_id": a, "label": "stock-a", "username": "stock-a"}, result.text
            assert identify(second[3], "stock-b").status_code == 404
            assert share(b, [identity["id"]], True).is_success
            result = identify(second[3])
            assert result.json() == {"status": "match", "speaker_id": b, "label": "stock-b", "username": "stock-b"}, result.text
            assert identify(third).json() == {"status": "no_match"}
            def replace(probe, diagnostics=False):
                return client.put(f"/api/speaker-profiles/{a}/template", headers=owner,
                                  data={"consent": "true", "sharing_consent": "true", "key_ids": identity["id"],
                                        "diagnostics": str(diagnostics).lower()},
                                  files=[("samples", ("sample.aiff", clip, "audio/aiff")) for clip in first[:3]]
                                  + [("probe", ("probe.aiff", probe, "audio/aiff"))])

            rejected = replace(second[3])
            assert rejected.status_code == 422 and rejected.json()["error"]["message"] == "replacement_probe_no_match", rejected.text
            assert identify(first[3], "stock-a").json()["speaker_id"] == a
            replacement = replace(first[3])
            assert replacement.status_code == 204, replacement.text
            assert identify(first[3], "stock-a").json()["speaker_id"] == a
            comparison = replace(first[3], diagnostics=True)
            assert comparison.status_code == 200, comparison.text
            verdict = comparison.json()["replacement"]
            assert verdict["outcome"] == "kept_old" and verdict["old_score"] == verdict["candidate_score"], verdict
            check = client.post(route + "/identify", headers=owner,
                                data={"username": "stock-a", "diagnostics": "true"},
                                files={"file": ("probe.aiff", second[3], "audio/aiff")})
            assert check.json()["status"] == "no_match" and check.json()["score"] < check.json()["threshold"], check.text

            assert share(b, []).is_success
            assert identify(second[3], "stock-b").status_code == 404
            assert client.delete(f"{route}/{a}", headers=owner).status_code == 204
            assert client.get(route, headers=partner).json()["profiles"] == []
            metrics_path = "/api/speaker-identify/metrics"
            assert client.get(metrics_path, headers=partner).status_code == 401
            stats = client.get(metrics_path, headers=owner)
            assert stats.status_code == 200, stats.text
            totals = stats.json()
            assert totals["by_status"]["accepted"] >= 4 and totals["by_status"]["not_found"] >= 3, totals
            assert totals["rate_limit"]["requests"] == 60 and "stock-a" not in stats.text, stats.text
            with main.app.state.store.connect() as db:
                assert db.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 0
                assert db.execute("SELECT COUNT(*) FROM voiceprints").fetchone()[0] == 0
            print("PASS: real CAM++ and two enrolled stock voices: scoped 1:1, scoped 1:N, unknown, grant revoke, replacement with independent probe, diagnostics, identifier-free API stats, no personal templates or audio history")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    args = parser.parse_args()
    signal.alarm(120)
    smoke(args.model.resolve())
