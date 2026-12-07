# Studio Voice Windows 部署与接入

现有语音后端面向 macOS 和 Linux。Windows 原生 Python 环境仍需独立适配。Windows 可作为浏览器或 API 客户端，接入 Apple Silicon Mac 或 Linux 上运行的 Studio Voice，也可以通过 SSH 转发。

## 1. 部署模型服务

把 `studio` 源码、锁文件、脚本和模型部署到 Apple Silicon Mac。需要迁移账号、设置和录音时，用旧机的备份脚本生成归档，再在目标 Mac 恢复到新目录。按 [macOS 部署与迁移](Studio-Voice-Deploy-macOS.md) 完成初始化，确认模型就绪。也可以用 [Linux 原生部署](Studio-Voice-Deploy-Linux.md) 搭建语音后端，此时把后文的示例地址与 SSH 用户替换为 Linux 服务器的实际值。

如果 Windows 上已有 OpenAI 兼容 LLM 服务，也可以让 Mac 上的 Studio Voice 指向它。设置 Mac 启动环境中的 `LLM_BASE_URL`、`LLM_MODEL`，按需设置 `LLM_API_KEY`。该服务必须通过计划中的私网路径从 Mac 可达。Windows 上的 `127.0.0.1` 只代表 Windows 自己。

## 2. 从 Windows 验收

同一局域网内，在 PowerShell 执行以下命令。将示例地址换为新 Mac 的实际地址。

```powershell
$Base = "http://192.168.1.50:8765"
Invoke-RestMethod "$Base/health"
Invoke-RestMethod "$Base/ready"
Start-Process "$Base/"
```

登录后验证音频文件上传、TTS 播放和历史记录。调用 API 时使用控制台创建的密钥。将密钥从部署环境注入 `STUDIO_API_KEY` 后，测试接口如下。

```powershell
$Headers = @{ Authorization = "Bearer $env:STUDIO_API_KEY" }
Invoke-RestMethod "$Base/v1/models" -Headers $Headers
$Body = @{ input = "你好，Windows 客户端测试。"; response_format = "wav" } | ConvertTo-Json
Invoke-WebRequest "$Base/v1/audio/speech" -Method Post -ContentType "application/json; charset=utf-8" -Headers $Headers -Body ([System.Text.Encoding]::UTF8.GetBytes($Body)) -OutFile speech.wav
```

## 3. 可选：Windows 麦克风

局域网普通 HTTP 可调试文件，浏览器会限制该地址的麦克风权限。如果已经可以通过 SSH 登录部署 Mac，使用 Windows 的 OpenSSH 客户端，将 Mac 的服务转发到 Windows 本机。

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 mac-user@192.168.1.50
```

保持该窗口运行，在 Windows 浏览器打开 `http://127.0.0.1:8765/`，重新登录并允许麦克风。如果 Windows 的 8765 端口已被使用，修改转发命令左侧端口和浏览器地址。

## 4. Windows 原生运行的边界

如果目标只有 Windows GPU 或 CPU，当前项目没有原生 Windows 安装包。完成原生移植需要更换 ASR/TTS 推理适配器和兼容权重，整理 Windows 依赖锁，并重新验收延迟、音色、流式输出、存储和脚本。现有 `setup.sh`、模型目录及 macOS 性能数据不能作为 Windows 原生部署验收依据。

## 5. 原生移植时的推理适配器选型

以下是针对目标机器的移植方案。当前仓库没有集成这些后端，表中组合需要实现后在目标机验收。

| 硬件 | ASR 推荐 | TTS 与 VAD 推荐 |
|---|---|---|
| NVIDIA GPU | faster-whisper / CTranslate2 CUDA，先测 `large-v3-turbo`，再按需要对比量化配置。 | Kokoro ONNX 和 Silero ONNX 先用 CPU，实测 TTS 成为瓶颈后再评估 GPU。 |
| CPU | faster-whisper CPU INT8，先测 `large-v3-turbo`，延迟过高时对照多语言 `small`。 | Kokoro ONNX 和 Silero ONNX 使用 CPU。 |
| AMD 或 Intel GPU | whisper.cpp，先按目标显卡和驱动验收 Vulkan。Intel 设备可另评估 OpenVINO。 | Kokoro ONNX 和 Silero ONNX 使用 CPU 作为基线。 |

参考 [faster-whisper](https://github.com/SYSTRAN/faster-whisper)、[whisper.cpp](https://github.com/ggml-org/whisper.cpp) 和 [Kokoro ONNX](https://github.com/thewh1teagle/kokoro-onnx)。

### 权重与语言资源

faster-whisper 使用 CTranslate2 格式的 Whisper 权重，whisper.cpp 使用对应的 GGML 权重，Kokoro ONNX 使用匹配版本的 ONNX 权重、音色文件和文本前处理资源。分别固定下载来源、版本以及校验值。现有 Mac 的 MLX 权重应保留给 Mac 后端。

中文优先可先测 Kokoro ONNX `v1.1-zh`，该发布版本覆盖中英。日语需选取支持日语的模型与音色组合，并逐项确认其文本前处理和离线运行。 [Kokoro ONNX 模型发布页](https://github.com/thewh1teagle/kokoro-onnx/releases)

### Studio Voice 迁移与验收

1. 在 `src/studio_voice/engines.py` 的边界增加可按平台和设备选择的 ASR/TTS 后端。让文件识别和 WebSocket 的实时转录共用同一 ASR 适配器，处理实时路径对 MLX 的直接调用。
2. 保留 FastAPI、Vue、SQLite、Silero VAD 和 Ollama 接入。适配器应支持模型常驻和预热，维持上传识别接口、实时 PCM 帧和历史记录语义。
3. 为目标平台整理依赖、环境锁和启动脚本。模型与语言资源下载完成后，验证断网识别、合成和本地实时转录。LLM 部署在远端时，单独验证 LLM 不可用对独立语音接口的影响。
4. 使用同组中文、英语、日语和混读音频比较结果。分别测模型加载、首段音频、端到端延迟、峰值内存和并发下的错误率。重点核对中文专名、日语音色和离线文本前处理。正式验收采用目标机器的数据。

若目标是带 NVIDIA 显卡的 Windows 主机，建议从 CUDA ASR 和 CPU TTS 的组合开始。
