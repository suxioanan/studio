# Studio Voice Linux 原生部署与迁移

Linux 直接运行 Studio Voice 的 API、控制台、实时 PCM、模型和存储。CPU 模式使用 CTranslate2 INT8 识别。NVIDIA 模式使用 CTranslate2 CUDA FP16 识别。两种模式均使用 Kokoro ONNX CPU 合成，以及 Silero ONNX CPU 检测语音。

## 1. 准备目标机

建议从使用 glibc 的 Debian 或 Ubuntu 开始。准备 Python 3.12、uv、Node.js（建议 22.12 或更新版本）、npm 和如下系统依赖。依赖链有可能在目标机编译日语前处理扩展，因此需要 C/C++ 工具链。使用 Ubuntu 系统 Python 3.12 时，安装匹配的开发头文件。

```sh
sudo apt-get update
sudo apt-get install -y build-essential cmake python3.12-dev libespeak-ng1 ffmpeg curl openssl lsof
```

使用带 NVIDIA GPU 的 x86_64 Linux 时，先安装合适的 NVIDIA 驱动及 CTranslate2 所需的 CUDA 12 和 cuBLAS 运行库。使用依赖 cuDNN 的构建时还需安装兼容的 cuDNN 9。确认服务进程能找到动态库。使用普通 CPU 模式不需要这些库。Linux AArch64 的预构建 CTranslate2 wheel 按上游说明为 CPU-only，Jetson CUDA 自行编译不在当前方案内。参见 [faster-whisper GPU 安装](https://github.com/SYSTRAN/faster-whisper#gpu) 和 [CTranslate2 AArch64 说明](https://opennmt.net/CTranslate2/installation.html#nvidia-jetson-aarch64-cuda)。

## 2. 选择平台和推理设备

```sh
cd /path/to/studio
cp -n config/runtime.env.example config/runtime.env
```

编辑 `config/runtime.env`，将两个默认值改为 Linux CPU：

```sh
export STUDIO_PLATFORM="${STUDIO_PLATFORM-linux}"
export STUDIO_GPU_ENABLED="${STUDIO_GPU_ENABLED-0}"
```

- `0` 表示 CPU。无独立显卡、使用 AMD 或 Intel 显卡但不启用加速时使用此值。
- `1` 表示 NVIDIA CUDA。设置前用 `nvidia-smi` 检查驱动与硬件。没有可用 CUDA 设备时服务拒绝启动。模型初始化和预热失败时服务不会报告就绪。

Linux 未设置变量时默认 CPU。macOS 自动选择 `mac` 和 `1`。显式设置的平台必须与运行系统一致。安装、下载、启动和重启会读取 `config/runtime.env`。执行独立 Python 验收脚本前，先加载该文件。

## 3. 安装、下载模型和启动

```sh
./scripts/setup.sh
./scripts/download_models.sh
./scripts/build_web.sh
./scripts/start.sh
./scripts/status.sh
```

安装按 `uv.lock` 和 npm 锁文件重建依赖。首次下载需要连接模型源。Whisper 使用固定 revision 的 CTranslate2 权重，CPU 和 CUDA 共用下载文件。Kokoro 使用固定发布版本的 ONNX 权重和音色包，并校验 SHA-256。Silero 权重同样校验 SHA-256。Linux 下载脚本会使用本机 Kokoro 生成一条中文验收录音。macOS 的 MLX 权重保留在自己的目录中。

默认打开 `http://<Linux 局域网 IP>:8765/`。首次启动时使用该机器 `run/setup-token` 中的令牌初始化管理员。有数据备份时，恢复旧账号后可直接登录。服务管理使用 `./scripts/stop.sh` 和 `./scripts/restart.sh`。

若只需要语音识别、合成和转录，可在启动前执行 `export LLM_BASE_URL=''`。需要实时语音回复时，通过 `LLM_BASE_URL`、`LLM_MODEL` 和可选的 `LLM_API_KEY` 配置已有的 OpenAI 兼容服务。 可将这些导出项保存在由 Git 忽略的 `config/llm.local.env`，并将文件权限设为 `600`。启动脚本会在载入公共默认配置前读取该文件。 对支持 `chat_template_kwargs.enable_thinking` 的端点，可选设 `LLM_DISABLE_THINKING=1`，以便实时语音优先生成可播报的正文。若使用本机 Ollama，可按需执行 `./scripts/download_ollama_model.sh`。 如果用 `systemd-run` 手动启动便携版 Ollama，需要显式传入 Ollama 可写的 `HOME`，并可用 `OLLAMA_MODELS` 指定模型目录。Studio Voice 与 Ollama 同机时，Ollama 可只监听 `127.0.0.1:11434`。

## 4. 从 Mac 迁移数据

源机执行 `./scripts/backup.sh`，把归档复制到新机。完成目标机 `setup.sh` 后，从项目根目录恢复到尚不存在的目录：

```sh
.venv/bin/python scripts/restore.py /path/to/studio-backup.tar.gz "$PWD/data-restored"
export STUDIO_DATA="$PWD/data-restored"
```

启动、重启和备份都应沿用该目录。使用原密码重新登录，验证历史文字、音频、API 密钥和回复音色。已经安装的同名音色可直接使用。迁移机器无需复制 `.venv/`、`web/dist/`、`run/` 或 macOS 的 MLX 权重。

## 5. 在目标机验收

```sh
curl -fsS http://127.0.0.1:8765/ready
. ./config/runtime.env
export PYTHONPATH="$PWD/src" HF_HUB_OFFLINE=1
.venv/bin/python scripts/smoke_models.py
.venv/bin/python scripts/verify_api.py
```

先确认「概览」中显示的设备与配置一致，再验证文件识别、合成试听、回复声音和 WebSocket。若使用 CUDA，须在目标机器执行本段的实际识别测试，覆盖权重加载和 CUDA 卷积依赖。服务端基准可运行 `.venv/bin/python scripts/benchmark.py`，以目标机器数据评估实时延迟。 Linux CPU 如需固定 Whisper 线程数，可在 `config/runtime.env` 设置 `STUDIO_ASR_CPU_THREADS`。从 0（使用库默认）和几个候选值做对照，按目标机实测结果选择。

局域网普通 HTTP 可使用文件调试。远程麦克风请按 [HTTP 与 HTTPS 配置](Studio-Voice-HTTP-HTTPS.md) 使用浏览器信任的 HTTPS 或 SSH 本地转发。第三方调用示例见 [API 对接文档](Studio-Voice-Third-Party-API.md)。
