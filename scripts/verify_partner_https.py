"""Studio partner integration acceptance via real, certificate-verified HTTPS."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx


ROOT = Path(__file__).resolve().parents[1]
PROFILE = "/v1/audio/speaker-profiles"
IDENTIFY = PROFILE + "/identify"
JOBS = "/v1/audio/transcription-jobs"


class AcceptanceFailure(Exception):
    pass


def check(condition, step):
    if not condition:
        raise AcceptanceFailure(step)


def response(client, method, path, status, step, **data):
    try:
        result = client.request(method, path, **data)
    except httpx.RequestError:
        raise AcceptanceFailure(step + "：连接、证书校验或传输失败") from None
    if result.status_code != status:
        raise AcceptanceFailure(f"{step}：HTTP {result.status_code}，预期 {status}")
    return result


def payload(result, step):
    try:
        value = result.json()
    except ValueError:
        raise AcceptanceFailure(step + "：响应不是 JSON") from None
    check(isinstance(value, dict), step + "：响应结构不正确")
    return value


def client(url, cafile=None, token=None):
    parsed = urlsplit(url)
    check(parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None
          and parsed.path in ("", "/") and not parsed.query and not parsed.fragment,
          "地址必须是 HTTPS 服务根地址，不得携带用户名、密码、路径、参数或锚点")
    try:
        context = ssl.create_default_context(cafile=str(cafile) if cafile else None)
    except OSError:
        raise AcceptanceFailure("无法读取指定的 CA 文件") from None
    return httpx.Client(base_url=url, verify=context, timeout=httpx.Timeout(18, connect=5),
                        trust_env=False, follow_redirects=False,
                        headers={"Authorization": "Bearer " + token} if token else None)


def file_part(data):
    # Do not relay real fixture filenames to the service.
    return "acceptance-audio.bin", data, "application/octet-stream"


def verify(url, ca, token, username, voice_audio, job_audio, language, denied=None, wait=180):
    with client(url, ca) as anonymous, client(url, ca, token) as api:
        ready = response(anonymous, "GET", "/ready", 200, "HTTPS /ready")
        check(payload(ready, "HTTPS /ready").get("status") == "ready", "HTTPS /ready：模型未就绪")
        print("PASS HTTPS: 证书、域名/IP 校验和模型就绪")
        response(anonymous, "GET", PROFILE, 401, "无凭据访问声纹库")
        response(anonymous, "GET", JOBS, 401, "无凭据访问任务")
        response(api, "GET", "/api/integrations", 401, "业务 Bearer 不可访问管理员接口")
        print("PASS 鉴权：拒绝匿名访问和业务密钥访问管理员接口")

        gallery = response(api, "GET", PROFILE, 200, "列出已授权声纹档案")
        rows = payload(gallery, "已授权声纹档案").get("profiles")
        check(isinstance(rows, list) and any(isinstance(row, dict) and row.get("username") == username for row in rows),
              "测试用户名不在该密钥的已授权档案内")
        if denied:
            response(api, "POST", IDENTIFY, 404, "未授权或不存在的声纹档案",
                     data={"username": denied}, files={"file": file_part(voice_audio)})
        speech = response(api, "POST", IDENTIFY, 200, "指定用户名声纹比对",
                          data={"username": username}, files={"file": file_part(voice_audio)})
        match = payload(speech, "声纹比对")
        verdict = match.get("status")
        allowed = ("match", "no_match", "too_short", "uncertain")
        check(verdict in allowed, "声纹比对：返回未知状态")
        check(verdict == "match" and match.get("username") == username, "声纹验证未通过：" + verdict)
        check(not {"score", "threshold", "embedding"}.intersection(match), "声纹比对：第三方响应包含内部字段")
        print("PASS 声纹：只对已授权用户名完成比对" + ("，拒绝未授权档案" if denied else ""))

        request_key = "acceptance-" + uuid4().hex
        def submit():
            return payload(response(api, "POST", JOBS, 202, "提交异步转录",
                                    headers={"Idempotency-Key": request_key}, data={"language": language},
                                    files={"file": file_part(job_audio)}), "提交异步转录")
        job = submit()
        identifier = job.get("id")
        check(isinstance(identifier, str) and len(identifier) == 32 and all(c in "0123456789abcdef" for c in identifier),
              "提交异步转录：任务 ID 无效")
        check(submit().get("id") == identifier, "幂等重试：相同请求得到不同任务 ID")
        path = JOBS + "/" + identifier
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            try:
                poll = api.get(path)
            except httpx.RequestError:
                raise AcceptanceFailure("轮询任务：连接、证书校验或传输失败") from None
            if poll.status_code == 429:
                delay = poll.headers.get("Retry-After", "")
                time.sleep(min(15, int(delay)) if delay.isdigit() and len(delay) < 5 and int(delay) > 0 else 5)
                continue
            check(poll.status_code == 200, f"轮询任务：HTTP {poll.status_code}，预期 200")
            state = payload(poll, "轮询任务")
            status = state.get("status")
            if status == "completed":
                break
            check(status in ("running", "queued"), "转录任务未完成（已失败、取消或返回未知状态）")
            time.sleep(3)
        else:
            raise AcceptanceFailure("转录任务未在验收时限内完成")
        final = payload(response(api, "GET", path + "/result", 200, "读取转录结果"), "读取转录结果")
        check(isinstance(final.get("text"), str) and final["text"].strip()
              and isinstance(final.get("segments"), list) and final["segments"], "转录结果为空，请使用含有清晰人声的样本")
        print("PASS 异步转录：提交、幂等重试、轮询和获取非空结果")


def sample(path, cap):
    try:
        check(path.is_file() and 0 < path.stat().st_size <= cap, "验收音频为空、不可用或超过大小限制")
        with path.open("rb") as file:
            value = file.read(cap + 1)
        check(0 < len(value) <= cap, "验收音频超过大小限制")
        return value
    except OSError:
        raise AcceptanceFailure("无法读取验收音频") from None


def unused_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def child(stack, name, args, env, directory):
    output = stack.enter_context((directory / (name + ".log")).open("wb"))
    process = subprocess.Popen(args, cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT)
    def stop():
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
    stack.callback(stop)
    return process


def run_local():
    check(sys.platform == "darwin" and Path("/usr/bin/say").is_file(),
          "本机自动演练需要 macOS 系统合成语音；其他系统可使用 --url 验收")
    caddy = str(ROOT / "cache/tools/caddy") if os.access(ROOT / "cache/tools/caddy", os.X_OK) else shutil.which("caddy")
    openssl = shutil.which("openssl")
    check(bool(caddy and openssl and shutil.which("ffmpeg")), "本机演练需要已安装的 Caddy、OpenSSL 和 FFmpeg")
    model = ROOT / "models/speaker/campplus.onnx"
    check(model.is_file(), "本机演练需要已安装的 CAMP++ 模型")
    with TemporaryDirectory(prefix="studio-https-acceptance-") as home, ExitStack() as stack:
        folder = Path(home)

        def cert(*args):
            subprocess.run([openssl, *args], cwd=folder, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=True, timeout=20)
        cert("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "1", "-subj",
             "/CN=Studio Isolated Acceptance CA", "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", "ca.key", "-out", "ca.crt")
        cert("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=Studio Isolated Acceptance",
             "-keyout", "server.key", "-out", "server.csr")
        (folder / "server.ext").write_text("basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n")
        cert("x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-set_serial", "2",
             "-days", "1", "-sha256", "-extfile", "server.ext", "-out", "server.crt")
        for secret in ("ca.key", "server.key"):
            (folder / secret).chmod(0o600)
        encryption = folder / "speaker.key"
        encryption.touch(mode=0o600)
        encryption.write_bytes(secrets.token_bytes(32))
        samples = []
        for n, text in enumerate((
            "我正在核对本周的工作安排，请按照原定时间把报告准备好。",
            "明天上午九点我们在会议室见面，先讨论接下来的测试顺序。",
            "请把更新后的文档发给同事，等收到他们的确认后再提交。",
            "这个语音实验只使用本机合成的录音，不包含任何真实员工资料。",
        )):
            path = folder / f"sample-{n}.aiff"
            subprocess.run(["/usr/bin/say", "-v", "Tingting", "-o", str(path), text],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=True)
            samples.append(sample(path, 4 * 1024 * 1024))
        https_port = unused_port()
        upstream_port = unused_port()
        while upstream_port == https_port:
            upstream_port = unused_port()
        url = f"https://127.0.0.1:{https_port}"
        setup = secrets.token_urlsafe(32)
        password = secrets.token_urlsafe(24)
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
               "STUDIO_DATA": str(folder / "data"), "STUDIO_SETUP_TOKEN": setup, "STUDIO_ORIGIN": url,
               "STUDIO_SPEAKER_MODEL": str(model), "STUDIO_SPEAKER_KEY_FILE": str(encryption),
               "STUDIO_SPEAKER_THRESHOLD": ".75", "HF_HUB_OFFLINE": "1",
               "HF_HOME": str(ROOT / "cache/huggingface"), "XDG_DATA_HOME": str(folder / "caddy-data"),
               "XDG_CONFIG_HOME": str(folder / "caddy-config"), "STUDIO_PORT": str(upstream_port),
               "STUDIO_HTTPS_BIND": "127.0.0.1", "STUDIO_HTTPS_PORT": str(https_port),
               "STUDIO_TLS_CERT": str(folder / "server.crt"), "STUDIO_TLS_KEY": str(folder / "server.key")}
        for variable in ("STUDIO_TEST_API_KEY", "OPENAI_API_KEY", "LLM_API_KEY"):
            env.pop(variable, None)
        origin = {"Origin": url}
        upstream = child(stack, "studio", [sys.executable, "-m", "uvicorn", "studio_voice.main:app",
                                          "--host", "127.0.0.1", "--port", str(upstream_port), "--no-access-log",
                                          "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1"], env, folder)
        edge = child(stack, "caddy", [caddy, "run", "--config", str(ROOT / "deploy/caddy/Caddyfile.dual"),
                                     "--adapter", "caddyfile"], env, folder)
        ca = folder / "ca.crt"
        with client(url, ca) as admin:
            for _ in range(75):
                check(upstream.poll() is None and edge.poll() is None, "隔离的 Studio 或 Caddy 进程退出")
                try:
                    if admin.get("/ready").status_code == 200:
                        break
                except httpx.RequestError:
                    pass
                time.sleep(1)
            else:
                raise AcceptanceFailure("隔离 HTTPS 服务未达到就绪状态")
            # Exercise real trust and hostname verification; do not install any CA.
            for address, trust, label in ((url, None, "未受信 CA"), (f"https://localhost:{https_port}", ca, "错误主机名")):
                with client(address, trust) as wrong:
                    try:
                        wrong.get("/ready")
                    except httpx.ConnectError as error:
                        check("CERTIFICATE_VERIFY_FAILED" in str(error), label + "没有发生预期的证书校验失败")
                    else:
                        raise AcceptanceFailure(label + "未被拒绝")
            response(admin, "POST", "/api/auth/setup", 200, "初始化隔离账号",
                     headers=origin, json={"setup_token": setup, "password": password})
            login = response(admin, "POST", "/api/auth/login", 200, "经 Caddy HTTPS 登录",
                             headers=origin, json={"password": password})
            cookie = login.headers.get("set-cookie", "")
            check(cookie.startswith("__Host-studio_session=") and "Secure" in cookie, "HTTPS 登录未返回安全 Cookie")
            for _ in range(30):
                status = response(admin, "GET", PROFILE, 200, "检查本地声纹引擎")
                if payload(status, "检查本地声纹引擎").get("available"):
                    break
                time.sleep(.5)
            else:
                raise AcceptanceFailure("本机声纹模型未就绪")
            account = payload(response(admin, "POST", "/api/integrations", 201, "创建隔离测试应用",
                                       headers=origin, json={"name": "isolated acceptance", "speaker_access": "all",
                                                             "requests_per_minute": 120, "expires_in_days": 1}), "创建测试应用")
            read_only = payload(response(admin, "POST", "/api/integrations", 201, "创建隔离声纹只读应用",
                                         headers=origin, json={"name": "isolated speech-only", "speaker_access": "identify",
                                                               "requests_per_minute": 60, "expires_in_days": 1}), "创建只读应用")
            with client(url, ca, read_only["key"]) as limited:
                response(limited, "GET", JOBS, 403, "声纹只读密钥不可调用异步转录")
            username, denied = "acceptance.user", "acceptance.private"
            for item in (username, denied):
                enrolled = payload(response(admin, "POST", PROFILE, 201, "录入合成测试声纹",
                                            headers=origin, data={"username": item, "consent": "true"},
                                            files=[("samples", file_part(clip)) for clip in samples[:3]]), "录入合成测试声纹")
                if item == username:
                    response(admin, "PUT", "/api/speaker-profiles/" + enrolled["id"] + "/grants", 200,
                             "为隔离应用授予指定档案声纹权限", headers=origin,
                             json={"key_ids": [account["application_id"]], "consent": True})
        print("PASS 隔离网关：Caddy HTTPS、安全 Cookie、拒绝错误 CA 或主机名")
        verify(url, ca, account["key"], username, samples[3], samples[3], "zh", denied)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--local", action="store_true", help="temporary loopback HTTPS + synthetic test fixtures on macOS")
    mode.add_argument("--url", help="approved staging HTTPS base URL")
    parser.add_argument("--ca", type=Path, help="optional staging root CA file; default uses system trusted CAs")
    parser.add_argument("--username")
    parser.add_argument("--denied-username", help="optional fixed ungranted staging profile")
    parser.add_argument("--voice-audio", type=Path)
    parser.add_argument("--job-audio", type=Path, help="default: same sample as --voice-audio")
    parser.add_argument("--language", default="zh", choices=["zh", "en", "ja"])
    args = parser.parse_args()
    try:
        if args.local:
            run_local()
        else:
            token = os.environ.get("STUDIO_TEST_API_KEY", "")
            check(1 <= len(token) <= 256 and token.isascii() and all(c.isalnum() or c in "_-" for c in token),
                  "请从环境安全注入 STUDIO_TEST_API_KEY（不要把密钥作为命令参数）")
            check(bool(args.username and args.voice_audio), "验收现有测试环境需指定 --username 和 --voice-audio")
            check(not args.denied_username or args.denied_username != args.username, "授权与未授权测试用户名需要不同")
            print("说明：会向指定 HTTPS 环境上传测试录音并创建一条异步转录任务。")
            voice = sample(args.voice_audio, 4 * 1024 * 1024)
            audio = sample(args.job_audio, 64 * 1024 * 1024) if args.job_audio else voice
            verify(args.url, args.ca, token, args.username, voice, audio, args.language, args.denied_username)
        return 0
    except AcceptanceFailure as error:
        print("FAIL " + str(error), file=sys.stderr)
    except (OSError, subprocess.SubprocessError, ValueError, httpx.HTTPError):
        print("FAIL 测试文件、环境、证书或子进程初始化失败（未输出密钥及原始响应）。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
