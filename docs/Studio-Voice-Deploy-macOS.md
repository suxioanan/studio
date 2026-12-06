# Studio Voice macOS 部署与迁移

适用于 Apple Silicon Mac。当前项目已在 M1 Max 上验证，使用 Python 3.12、MLX/Metal 运行 Whisper 和 Kokoro，Silero 使用 ONNX CPU。首次安装需联网。已有权重、语言资源和依赖后，ASR/TTS 可独立离线运行。

## 1. 准备目标 Mac

安装 Xcode Command Line Tools，准备可在终端运行的 `uv`、Python 3.12、Node.js、npm、FFmpeg 和 OpenSSL。已使用 Homebrew 的机器可安装缺少的项目。

```sh
uname -m                         # 应为 arm64
xcode-select -p
brew install uv python@3.12 node ffmpeg
uv --version
python3.12 --version
node --version
npm --version
ffmpeg -version
```

系统语音 `Tingting` 用于生成测试音频。如果目标 Mac 缺少该语音，可以在运行初始化脚本前放入现有的 `data/samples/zh-smoke.wav`，避免现场生成测试录音。预留环境、模型、日志和录音空间。复用本机 Ollama 时另留模型空间。

## 2. 复制项目

复制 `src/`、`web/` 源码与 npm 锁文件、`scripts/`、`config/`、`deploy/`、`docs/`、`pyproject.toml`、`uv.lock` 和 `README.md`。可复制 `models/` 加快迁移，或从固定版本重新下载。

在新机器重建 `.venv/`、`web/node_modules/` 和 `web/dist/`。运行目录 `run/`、日志和缓存可重新生成。有历史数据时按第 4 节迁移，避免在旧服务运行过程中直接复制 SQLite 文件。

目标目录可变更。以下命令在新机器的项目根目录执行。

```sh
cd /path/to/studio
./scripts/setup.sh
./scripts/download_models.sh
shasum -a 256 -c scripts/silero-vad.sha256
./scripts/build_web.sh
```

`setup.sh` 使用 `uv.lock`，`download_models.sh` 下载固定的 Whisper、Kokoro 版本并校验 Silero，`build_web.sh` 使用 npm 锁文件生成 Web 控制台。

## 3. 配置 LLM

项目默认使用同一台 Mac 上的 Ollama，端点为 `http://127.0.0.1:11434/v1`，模型为 `qwen2.5:14b`。需要语音回复时，先确认对应 Ollama 服务已启动且模型可用。

```sh
ollama list
ollama pull qwen2.5:14b          # 仅在目标机缺少该模型时执行
curl -fsS http://127.0.0.1:11434/v1/models
```

可在启动环境中覆盖 `LLM_BASE_URL`、`LLM_MODEL` 和 `LLM_API_KEY`。密钥放在部署环境中管理。若只部署语音服务，启动前执行 `export LLM_BASE_URL=""`。实时转录、ASR 和 TTS 可独立使用。

## 4. 可选：恢复旧数据

在旧机器上运行 `./scripts/backup.sh`。将输出的 `studio-*.tar.gz` 通过可信渠道复制到目标机器。备份含账号、密钥摘要、配置、历史文字和音频，应限制访问权限。

在目标项目根目录执行以下命令。目标目录须尚未存在。

```sh
.venv/bin/python scripts/restore.py /path/to/studio-backup.tar.gz "$PWD/data-restored"
export STUDIO_DATA="$PWD/data-restored"
```

恢复脚本会校验 SQLite 和关联音频，更新存储路径并使旧登录会话失效。用原管理员密码重新登录。后续每次启动、重启和备份都须传入相同的 `STUDIO_DATA`。建议先在新地址验收，再切换客户端。保留原服务和备份，直到新服务通过验收。

## 5. 启动与验收

```sh
./scripts/start.sh
./scripts/status.sh
curl -fsS http://127.0.0.1:8765/health
curl -fsS http://127.0.0.1:8765/ready
```

默认监听 `0.0.0.0:8765`。在部署 Mac 上打开 `http://127.0.0.1:8765/`，局域网客户端打开 `http://<部署Mac的局域网IP>:8765/`。首次使用从目标机的 `run/setup-token` 读取完整令牌并设置管理员密码。恢复旧库后直接登录。

验收上传音频识别、TTS 播放、浏览器实时转录、API Key 和历史存储设置。局域网 HTTP 下可用音频文件验收；浏览器麦克风可在 Mac 的本机地址测试。外部设备直接录音需要浏览器信任的 HTTPS，或通过客户端 SSH 转发使用本机地址。

```sh
HF_HOME="$PWD/cache/huggingface" HF_HUB_OFFLINE=1 PYTHONPATH="$PWD/src" \
  .venv/bin/python scripts/verify_api.py
. ./config/llm.env
HF_HOME="$PWD/cache/huggingface" HF_HUB_OFFLINE=1 PYTHONPATH="$PWD/src" \
  .venv/bin/python scripts/verify_dialog.py
```

两条验收脚本使用临时数据库。第二条需要可用的 LLM。部署完成的判断依据是目标机器上的实际输出。

## 6. 日常操作

使用 `./scripts/stop.sh`、`./scripts/restart.sh`、`./scripts/status.sh`。查看 `logs/studio.log` 和 `logs/bootstrap.log`。默认手动启动。试运行时可用 `./scripts/serve.sh` 前台运行；该入口不写 PID 文件，以终端的 Ctrl-C 停止。测试新监听端口可设置 `STUDIO_PORT`，单实例运维脚本仍使用同一项目的 PID 文件。

如无法启动，依次检查端口占用、锁定环境、模型文件和 Metal 设备。若只对 SSH 转发客户端开放，启动前设置 `STUDIO_HOST=127.0.0.1`。备份和恢复操作见第 4 节。
