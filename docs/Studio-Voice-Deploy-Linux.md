# Studio Voice Linux 部署与接入

当前完整语音后端依赖 Apple Silicon 的 MLX/Metal。现有 Linux 部署可由 Linux 主机承担客户端、网关或 LLM 服务，Apple Silicon Mac 承担 Whisper、Kokoro 和 Silero。ARM64 Linux 的 CPU 架构与 Apple Silicon 相近，但当前项目仍需要 macOS 的 Metal 运行环境。

## 1. 部署模型服务

在 Apple Silicon Mac 按 [macOS 部署与迁移](Studio-Voice-Deploy-macOS.md) 初始化项目。历史数据使用 Studio Voice 自带的备份和恢复脚本迁移。确认 Mac 上 `/ready` 返回就绪，再接入 Linux 主机。

LLM 可位于 Linux 服务器。确认 Linux 上的 OpenAI 兼容端点可从 Mac 访问，在 Mac 的启动环境配置其 `LLM_BASE_URL` 和 `LLM_MODEL`，服务需要认证时设置 `LLM_API_KEY`。配置缺失时仍可独立使用语音 API 和实时转录。

## 2. 从 Linux 验收

将示例地址换成目标 Mac 的局域网地址。需先在控制台创建 API Key，并把密钥注入当前终端环境。

```sh
BASE=http://192.168.1.50:8765
curl -fsS "$BASE/ready"
curl -fsS "$BASE/v1/models" -H "Authorization: Bearer $STUDIO_API_KEY"
curl -fsS "$BASE/v1/audio/transcriptions" \
  -H "Authorization: Bearer $STUDIO_API_KEY" \
  -F 'file=@sample.wav' -F 'language=zh'
curl -fsS "$BASE/v1/audio/speech" \
  -H "Authorization: Bearer $STUDIO_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"input":"你好，Linux 客户端测试。","response_format":"wav"}' \
  -o speech.wav
```

## 3. 可选：Linux 浏览器和网关

浏览器可直接打开 Mac 的局域网 URL，使用文件识别和语音合成。需要在 Linux 桌面使用麦克风且已可 SSH 登录 Mac 时，可以将服务转发到 Linux 本机。

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 mac-user@192.168.1.50
```

保持 SSH 进程运行，在该 Linux 桌面的浏览器打开 `http://127.0.0.1:8765/`，重新登录并允许使用麦克风。若本机端口被占用，可改左侧端口。

若已有 Linux 反向代理，后端填写 Mac 的局域网地址和端口，转发原请求 Host 和 WebSocket 升级，并让 Mac 的 `STUDIO_ORIGIN` 与浏览器实际使用的完整来源一致。部署后用代理入口验收登录、上传、WebSocket 和音频播放。通过共享网络传输账号和录音时，使用受信任的 TLS 或 SSH 隧道。

## 4. Linux 原生运行的边界

只有 Linux 服务器且无法提供 Mac 时，当前 `studio` 还不能直接部署完整语音后端。需要实现 Linux CPU 或 GPU 的 ASR/TTS 适配器、适配模型权重、生成 Linux 环境锁并修改启动脚本。完成后重新验证独立接口、实时 PCM、模型预热、音质、端到端延迟和持久化。现有 macOS 基准不可直接用于 Linux 验收。

## 5. 原生移植时的推理适配器选型

以下是针对目标机器的移植方案。当前仓库没有集成这些后端，表中组合需要实现后在目标机验收。

| 硬件 | ASR 推荐 | TTS 与 VAD 推荐 |
|---|---|---|
| NVIDIA GPU | faster-whisper / CTranslate2 CUDA，先测 `large-v3-turbo`，再按需要对比量化配置。 | Kokoro ONNX 和 Silero ONNX 先用 CPU，实测 TTS 成为瓶颈后再评估 GPU。 |
| CPU | faster-whisper CPU INT8，先测 `large-v3-turbo`，延迟过高时对照多语言 `small`。 | Kokoro ONNX 和 Silero ONNX 使用 CPU。 |
| AMD 或 Intel GPU | whisper.cpp，先按目标显卡和驱动验收 Vulkan。Linux 上的 AMD 可另评估 ROCm，Intel 可另评估 OpenVINO。 | Kokoro ONNX 和 Silero ONNX 使用 CPU 作为基线。 |

参考 [faster-whisper](https://github.com/SYSTRAN/faster-whisper)、[whisper.cpp](https://github.com/ggml-org/whisper.cpp) 和 [Kokoro ONNX](https://github.com/thewh1teagle/kokoro-onnx)。

### 权重与语言资源

faster-whisper 使用 CTranslate2 格式的 Whisper 权重，whisper.cpp 使用对应的 GGML 权重，Kokoro ONNX 使用匹配版本的 ONNX 权重、音色文件和文本前处理资源。分别固定下载来源、版本以及校验值。现有 Mac 的 MLX 权重应保留给 Mac 后端。

中文优先可先测 Kokoro ONNX `v1.1-zh`，该发布版本覆盖中英。日语需选取支持日语的模型与音色组合，并逐项确认其文本前处理和离线运行。 [Kokoro ONNX 模型发布页](https://github.com/thewh1teagle/kokoro-onnx/releases)

### Studio Voice 迁移与验收

1. 在 `src/studio_voice/engines.py` 的边界增加可按平台和设备选择的 ASR/TTS 后端。让文件识别和 WebSocket 的实时转录共用同一 ASR 适配器，处理实时路径对 MLX 的直接调用。
2. 保留 FastAPI、Vue、SQLite、Silero VAD 和 Ollama 接入。适配器应支持模型常驻和预热，维持上传识别接口、实时 PCM 帧和历史记录语义。
3. 为目标平台整理依赖、环境锁和启动脚本。模型与语言资源下载完成后，验证断网识别、合成和本地实时转录。LLM 部署在远端时，单独验证 LLM 不可用对独立语音接口的影响。
4. 使用同组中文、英语、日语和混读音频比较结果。分别测模型加载、首段音频、端到端延迟、峰值内存和并发下的错误率。重点核对中文专名、日语音色和离线文本前处理。正式验收采用目标机器的数据。

若目标是带 NVIDIA 显卡的 Linux 服务器，优先落地 faster-whisper CUDA，Kokoro 和 Silero 先走 CPU。
