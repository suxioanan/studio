# Studio Voice V1.1 部署方案

> 版本：1.1.0 ｜ 状态：待实施 ｜ 平台：Apple M1 Max / 64GB ｜ 目标：低延迟本地 AI 语音基础设施

## 1. 项目目标与实施范围

部署根目录：`/Users/sunan/AI_LLM/studio`。本文档计划存放于 `docs/Studio-Voice-Deployment-V1.1.md`。

Studio Voice 提供独立语音转文字（ASR/STT）、文字转语音（TTS）API、Web 管理控制台，并逐步实现低延迟实时双向语音对话。语音识别和合成在本机运行，不依赖 LLM 或外部语音 API；LLM 可以接入已有本地服务或远程服务。

已确认的实施原则：

- 响应速度优先，采用 Whisper + Kokoro + Silero VAD；不部署 Qwen3-TTS 或 ChatTTS。
- 使用 Apple MLX / Metal，macOS ARM64 原生运行，不使用 Docker。
- 第一阶段必须交付可用的 Web 管理控制台，不能仅预留 `web/` 目录。
- 默认允许外部设备访问，监听 `0.0.0.0:8765`；同时实施身份认证和访问控制。
- 默认保存用户录音和对话内容，提供两个互相独立、可持久化的设置开关。
- 独立提供 OpenAI 风格的语音转文字与文字转语音接口，无需配置 LLM 即可调用。
- 模型常驻、预热、流式输出；避免重复加载权重及不必要的音频编码。
- 独立项目环境，不破坏已有 LLM 服务，不修改全局 Python 或 Shell 配置。
- 不用设置开机自启、登录自启及 launchd 自动启动配置

## 2. 技术栈及模型

| 模块 | 选型 | 用途 |
|---|---|---|
| 平台 | Apple M1 Max / 64GB | 统一内存、Metal GPU |
| Python 环境 | Python 3.12、uv、独立 .venv | 依赖隔离及版本锁定 |
| ASR | Whisper Large V3 Turbo FP16 | 中文、英文、日文识别 |
| TTS | Kokoro 82M 4bit | 低延迟语音合成 |
| VAD | Silero VAD ONNX / CPU | 自动断句及打断检测 |
| 模型框架 | MLX / MLX-Audio | GPU 推理 |
| API | FastAPI / Uvicorn | HTTP、WebSocket、OpenAPI |
| 音频 | FFmpeg、NumPy、SoundDevice / PortAudio | 解码、重采样、原生采集 |
| 语言处理 | Misaki 中文及日文依赖 | Kokoro 音素处理 |
| Web | Vue 3、TypeScript、Vite、Element Plus、Pinia、ECharts | 第一阶段管理控制台 |
| 存储 | SQLite WAL + 本地音频文件 | 记录、配置及历史 |
| 运维 | Shell 脚本；后续 launchd | 服务管理 |
| HTTPS | Caddy 或受信任的 VPN / HTTPS 接入 | 安全远程访问 |
| LLM | OpenAI 兼容流式接口 | 可选，不新增默认 LLM |

模型候选仓库（正式实施时验证仓库 revision、加载 API、音色及依赖兼容性）：

| 模型 | 仓库 | 项目内路径 |
|---|---|---|
| Whisper | `mlx-community/whisper-large-v3-turbo-asr-fp16` | `models/asr/whisper-large-v3-turbo/` |
| Kokoro | `mlx-community/Kokoro-82M-4bit` | `models/tts/kokoro-82m-4bit/` |
| Silero | `snakers4/silero-vad` | `models/vad/silero-vad/` |

预留 10–20GB 磁盘空间作为初始规划，不包含其他 LLM 和持续增长的历史音频。实际磁盘及内存需求以部署测试为准。Kokoro 4bit 是速度优先的候选；保留 BF16 对照测试选项，不要求同时常驻两个版本。

## 3. 系统架构

```mermaid
flowchart TD
    A[Mac / 手机 / 第三方应用] --> B[HTTP / HTTPS / WebSocket]
    B --> C[认证 / 限流 / 请求限制]
    C --> D[Studio Voice Gateway - FastAPI]
    D --> W[Vue Web 控制台]
    D --> ASR[Whisper - MLX GPU]
    D --> TTS[Kokoro - MLX GPU]
    D --> VAD[Silero - ONNX CPU]
    D --> LLM[可选 LLM 流式接口]
    D --> S[存储写入队列]
    S --> DB[SQLite WAL]
    S --> F[本地音频文件]
```

实时对话链路（第二阶段）：麦克风 → PCM 音频缓冲 → Silero VAD → Whisper 滚动识别 → LLM 流式输出 → 智能分句 → Kokoro 分段合成 → 音频播放。用户打断时立即停止播放、清空旧音频队列、取消旧请求后续输出。GPU 推理采用统一调度，VAD 在 CPU 运行。Whisper 不属于原生连续流式识别模型，滚动分块、重叠去重和最终结果确认需单独实现。

生产模式由 FastAPI 托管构建后的 `web/dist`，同源访问，不长期启动 Vite 开发服务。默认单进程单 worker，避免重复加载 GPU 模型。使用有界推理队列和存储队列，避免阻塞异步网络事件循环。

## 4. 项目目录

```text
/Users/sunan/AI_LLM/studio/
├── README.md
├── pyproject.toml
├── uv.lock
├── .env
├── .env.example
├── .gitignore
├── .venv/
├── config/
│   ├── system.yaml
│   ├── models.yaml
│   ├── audio.yaml
│   ├── storage.yaml
│   ├── security.yaml
│   └── llm.yaml
├── models/
│   ├── asr/whisper-large-v3-turbo/
│   ├── tts/kokoro-82m-4bit/
│   └── vad/silero-vad/
├── src/studio_voice/
│   ├── main.py
│   ├── settings.py
│   ├── api/              # ASR、TTS、VAD、实时、健康及管理接口
│   ├── engines/          # 模型加载、预热、推理适配
│   ├── audio/            # 缓冲、采集、播放、重采样
│   ├── pipeline/         # 分句、对话、调度及打断
│   ├── auth/
│   ├── database/
│   ├── storage/
│   ├── monitoring/
│   └── middleware/
├── web/
│   ├── package.json
│   ├── package-lock.json
│   ├── vite.config.ts
│   ├── index.html
│   ├── public/
│   ├── dist/
│   └── src/
│       ├── App.vue
│       ├── main.ts
│       ├── api/
│       ├── assets/
│       ├── components/
│       ├── layouts/
│       ├── router/
│       ├── stores/
│       ├── composables/
│       └── views/        # Login、Dashboard、ASR、TTS、Chat、History、Models、APIKeys、Monitor、Settings
├── scripts/
│   ├── setup.sh
│   ├── download_models.sh
│   ├── build_web.sh
│   ├── start.sh
│   ├── stop.sh
│   ├── restart.sh
│   ├── status.sh
│   ├── backup.sh
│   ├── warmup.py
│   └── benchmark.py
├── tests/
├── data/
│   ├── database/studio.db
│   ├── recordings/
│   ├── synthesized/
│   ├── exports/
│   ├── samples/
│   └── temp/
├── cache/
│   ├── huggingface/
│   ├── uv/
│   └── torch/
├── logs/
├── run/
├── reports/
├── docs/
└── deploy/
    ├── launchd/
    └── caddy/
```

模型、缓存、日志、数据库、录音、`.env`、虚拟环境及 `node_modules` 不提交 Git。Homebrew 系统工具继续由 Homebrew 管理。

## 5. 安装与初始化计划

以下命令是实施参考，尚未在目标 Mac 执行。执行前先检查现有项目，避免覆盖文件或升级影响其他服务的系统依赖。

```bash
uname -m
sw_vers
xcode-select -p
brew --version
df -h /Users/sunan/AI_LLM
ls -la /Users/sunan/AI_LLM/studio
lsof -nP -iTCP:8765 -sTCP:LISTEN
```

确认原生 `arm64`、MLX 支持的 macOS 版本、磁盘空间、端口和已安装依赖。Python 3.12 与相关包版本在实际安装时核验。

```bash
brew install uv python@3.12 ffmpeg portaudio espeak-ng node
mkdir -p /Users/sunan/AI_LLM/studio
cd /Users/sunan/AI_LLM/studio
export STUDIO_ROOT="$PWD"
export HF_HOME="$STUDIO_ROOT/cache/huggingface"
export UV_CACHE_DIR="$STUDIO_ROOT/cache/uv"
export TORCH_HOME="$STUDIO_ROOT/cache/torch"
export XDG_CACHE_HOME="$STUDIO_ROOT/cache"
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install 'mlx-audio[server]' 'misaki[zh,ja]' huggingface_hub \
  silero-vad onnxruntime sounddevice soundfile numpy scipy fastapi \
  'uvicorn[standard]' python-multipart websockets httpx openai \
  pydantic-settings python-dotenv pyyaml pytest
```

实际开发时补充认证、数据库迁移等必要依赖，使用 `pyproject.toml` 和 `uv lock` 固定兼容版本，并验证 `uv sync --locked` 能复现环境。Silero 若通过 ONNX 直接加载权重，可评估避免引入不必要的 PyTorch 依赖。

```bash
hf download mlx-community/whisper-large-v3-turbo-asr-fp16 \
  --local-dir models/asr/whisper-large-v3-turbo
hf download mlx-community/Kokoro-82M-4bit \
  --local-dir models/tts/kokoro-82m-4bit
```

从 Silero 官方项目取得 ONNX 权重，固定版本及 SHA-256；同时为 Hugging Face 模型记录 revision。先完成单模块加载、中文识别及合成，再实现网关。上述安装脚本及仓库可用性需要实机确认，不把计划中的自定义 API 当作 MLX-Audio 已自带的功能。

前端源码开发完成后，在 `web/` 下执行 `npm ci && npm run build`；后端托管产物。初始化脚本应可重复执行且不覆盖用户配置。

## 6. 第一阶段 Web 管理控制台

| 页面 | 第一阶段交付内容 |
|---|---|
| 登录 | 首次初始化管理员、登录、退出、会话保护 |
| 概览 | 服务就绪、模型状态、请求量、内存及实际延迟 |
| 语音识别 | 文件上传、浏览器录音、语言选择、结果复制及导出 |
| 语音合成 | 文本、音色、语速、合成播放、下载、耗时显示 |
| 实时对话 | 第一阶段提供入口及 LLM 配置/状态；完整实时对话在第二阶段启用 |
| 历史记录 | 分页、筛选、播放、文本导出、删除 |
| 模型管理 | 模型版本、设备、加载/卸载及预热，操作需管理员权限 |
| API 管理 | 密钥创建、撤销、接口文档、curl 示例及在线调试 |
| 性能监控 | ASR/TTS 延迟、队列、错误率、资源占用及 P50/P95 |
| 系统设置 | 两个存储开关、网络、LLM、音频及保留策略 |

界面要求：中文优先、响应式布局、支持手机浏览器；展示真实状态而非模拟指标。控制台通过独立 ASR/TTS API 完成测试。远程浏览器麦克风功能必须在受信任的 HTTPS 安全上下文中验收；单纯 LAN HTTP 可以进行文件上传与 TTS，但不保证浏览器允许录音。

## 7. 网络与安全

默认监听 `0.0.0.0:8765`，允许非本机设备通过网络访问。

| 场景 | 地址 |
|---|---|
| 本机控制台 | `http://127.0.0.1:8765/` |
| 局域网控制台 | `http://<Mac局域网IP>:8765/` |
| API Base URL | `http://<Mac局域网IP>:8765/v1` |
| 接口文档 | `http://<Mac局域网IP>:8765/docs` |
| 公网 / 安全远程访问 | 受信任 HTTPS 域名或 VPN 接入 |

`0.0.0.0` 是监听地址，不能当作客户端目标地址。默认监听全部网卡不等于自动公网可达；不默认修改路由器端口映射或防火墙规则。公网访问优先 HTTPS 反向代理或 VPN；不要把未加密的原始 HTTP 服务直接暴露到公网。对于可信局域网以外的任何网络，必须使用 HTTPS/WSS 或安全隧道，防止录音、密码及 API Key 明文传输。

第一阶段安全要求：

- 初始化管理员密码，不使用固定默认密码；登录限流，密码采用成熟密码哈希算法（如 Argon2id）。
- 管理控制台采用安全会话 Cookie，启用适当 SameSite、HttpOnly、HTTPS 下 Secure 及 CSRF 防护。
- 第三方 API 使用 `Authorization: Bearer <API_KEY>`；仅存密钥摘要，支持创建、权限区分及撤销，明文仅生成时展示。
- API、WebSocket、历史文件、管理操作和文档按权限保护；不允许通过静态文件路径绕过授权。历史记录按用户/密钥所有权隔离，管理员权限明确。
- 默认同源；CORS 白名单按需配置，不使用任意来源通配。
- 限制上传体积、音频时长、文本长度、请求频率和队列长度；校验输入文件及解码超时，防止资源耗尽。
- 日志不写入密钥、原始录音或对话文本；数据库与音频目录使用最小文件权限。
- 告知远程用户录音及文本默认保存策略，提供查询、删除及导出功能。

## 8. 数据保存与历史管理

两个开关均默认开启，互相独立，Web 设置修改后持久化到 SQLite，重启不丢失。YAML 仅提供初始默认值，避免运行配置与数据库发生冲突。

| 保存用户录音 | 保存对话内容 | 行为 |
|---|---|---|
| 开 | 开 | 保存输入音频、识别文本、用户消息、AI 回复、TTS 文本及生成语音附件 |
| 开 | 关 | 只保存用户输入音频，不保存对话文字及 AI 音频 |
| 关 | 开 | 保存文字内容及 AI 合成语音附件，不保存用户输入音频 |
| 关 | 关 | 仅实时处理，不持久化用户内容；可记录不含内容的运行指标 |

约定：上传的 ASR 音频也属于用户录音；独立 ASR 结果和 TTS 输入文本归入对话内容开关。AI 合成语音暂归入对话附件（设计选择，并非第三个开关）。关闭开关不删除历史记录，历史删除需单独操作。写入队列在开关关闭时应重新核验保存策略并丢弃不再允许写入的待处理内容。临时文件按需清理，避免关闭保存后仍留下用户内容。

音频按 `data/recordings/YYYY/MM/DD/` 和 `data/synthesized/YYYY/MM/DD/` 存储，文件名采用服务端生成的 ID；数据库存索引、权限、时间、模型、时长、文件路径等。SQLite 启用 WAL，短事务，串行/有界写入，避免存储阻塞实时推理。默认不自动删除历史；控制台可配置保留期、磁盘配额及清理策略。删除记录应同步处理关联文件和数据库索引，并定义备份保留策略。

| 数据表 | 用途 |
|---|---|
| users | 账户和角色 |
| sessions | 对话会话 |
| messages | 用户文本和 AI 回复 |
| recordings | 用户录音索引 |
| transcriptions | ASR 结果 |
| synthesis_records | TTS 文本与音频索引 |
| api_keys | 密钥摘要与权限 |
| api_requests | 不含敏感内容的请求指标 |
| system_settings | 存储开关与运行设置 |
| model_registry | 模型版本、状态、设备 |

## 9. 核心 API（第一阶段必需）

ASR 与 TTS 可完全独立调用，不依赖 LLM 或实时对话。网关负责模型别名映射、鉴权、错误响应、保存策略、性能记录和接口兼容。完整兼容范围以 curl 和 OpenAI Python SDK 实测为准。

### 9.1 语音转文字 ASR

`POST /v1/audio/transcriptions`，`multipart/form-data`。

| 字段 | 类型 | 默认 |
|---|---|---|
| file | 音频文件 | 必填 |
| model | string | whisper-large-v3-turbo |
| language | string | zh；可显式选择其他语言 |
| response_format | string | json |
| temperature | number | 0 |
| stream | boolean | false；流式协议单独验收 |

支持 WAV、MP3、M4A、FLAC 等 FFmpeg 可解码且通过验证的格式。转换为 16kHz 单声道进行识别。

```bash
curl --fail-with-body -X POST http://127.0.0.1:8765/v1/audio/transcriptions \
  -H "Authorization: Bearer $STUDIO_API_KEY" \
  -F 'file=@test.wav' \
  -F 'model=whisper-large-v3-turbo' \
  -F 'language=zh' \
  -F 'response_format=json'
```

响应示例（非实测）：

```json
{"text":"你好，欢迎使用 Studio Voice。"}
```

### 9.2 文字转语音 TTS

`POST /v1/audio/speech`，`application/json`。

| 字段 | 类型 | 默认 |
|---|---|---|
| input | string | 必填 |
| model | string | kokoro-82m |
| voice | string | zf_xiaobei |
| lang_code | string | z（Studio 扩展字段） |
| speed | number | 1.1 |
| response_format | string | wav |
| stream | boolean | false（Studio 扩展字段） |

```bash
curl --fail-with-body -X POST http://127.0.0.1:8765/v1/audio/speech \
  -H "Authorization: Bearer $STUDIO_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"kokoro-82m","input":"你好，欢迎使用 Studio Voice。","voice":"zf_xiaobei","lang_code":"z","speed":1.1,"response_format":"wav"}' \
  --output speech.wav
```

普通模式返回有效 WAV 文件（`audio/wav`）。流式模式优先采用明确采样率、声道与位宽的 PCM 数据流，客户端逐段播放；不将独立 WAV 文件简单拼接为有效流。实际可用音色由模型枚举并测试。对于 SDK 默认格式等未实现参数，明确返回参数错误或提供转换支持，不静默忽略。

### 9.3 OpenAI Python SDK 调用

```python
import os
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8765/v1",
                api_key=os.environ["STUDIO_API_KEY"])

with open("test.wav", "rb") as audio:
    result = client.audio.transcriptions.create(
        model="whisper-large-v3-turbo", file=audio, language="zh")
print(result.text)

with client.audio.speech.with_streaming_response.create(
    model="kokoro-82m", voice="zf_xiaobei",
    input="你好，欢迎使用 Studio Voice。", response_format="wav"
) as response:
    response.stream_to_file("speech.wav")
```

### 9.4 其他接口

| 方法 | 路径 | 功能/阶段 |
|---|---|---|
| GET | /health | 基础健康检查 |
| GET | /ready | 模型就绪 |
| GET | /v1/models | 模型列表 |
| GET | /v1/voices | 音色列表 |
| POST | /v1/audio/vad | VAD 检测 |
| GET / PATCH | /api/settings | 读取及修改设置 |
| GET | /api/history | 历史列表 |
| DELETE | /api/history/{id} | 删除授权记录 |
| GET | /api/recordings/{id} | 获取授权录音 |
| POST | /api/keys | 创建密钥 |
| DELETE | /api/keys/{id} | 撤销密钥 |
| GET | /api/system/status | 服务状态 |
| GET | /api/metrics | 性能统计 |
| POST | /api/models/warmup | 模型预热 |
| GET | /docs | Swagger 文档 |
| WS | /v1/audio/transcriptions/realtime | 第二阶段实时转录 |
| WS | /v1/realtime | 第二阶段实时对话 |

管理 API 还需实现登录、退出、历史导出与模型加载/卸载等操作。实时 WebSocket 是自定义协议，不默认宣称完全兼容 OpenAI Realtime API。统一错误结构及 HTTP 状态码：400/422 参数错误、401 未认证、403 无权限、413 文件过大、429 限流/队列满、503 模型未就绪。

## 10. 配置设计

以下均为 Studio 自定义 YAML 格式，由网关代码读取、校验并映射，不是 MLX-Audio 原生配置。敏感值从 `.env` 或安全配置注入，不提交 Git。

### config/system.yaml

```yaml
system:
  name: Studio Voice
  version: '1.1.0'
  mode: low_latency
  timezone: Asia/Tokyo
  language: zh-CN
server:
  host: 0.0.0.0
  port: 8765
  workers: 1
  external_access: true
web:
  enabled: true
  static_dir: web/dist
  authentication: true
performance:
  warmup_on_start: true
  keep_models_loaded: true
  max_concurrent_inference: 1
  prioritize_realtime: true
  streaming_enabled: true
```

### config/models.yaml

```yaml
asr:
  engine: whisper
  backend: mlx
  model_path: models/asr/whisper-large-v3-turbo
  precision: fp16
  language: zh
  temperature: 0.0
  preload: true
tts:
  engine: kokoro
  backend: mlx
  model_path: models/tts/kokoro-82m-4bit
  quantization: 4bit
  voice: zf_xiaobei
  lang_code: z
  speed: 1.1
  sample_rate: 24000
  streaming: true
  preload: true
vad:
  engine: silero
  backend: onnx
  device: cpu
  sample_rate: 16000
  threshold: 0.5
  min_speech_duration_ms: 160
  min_silence_duration_ms: 300
  speech_pad_ms: 96
  preload: true
```

### config/audio.yaml

```yaml
input:
  sample_rate: 16000
  channels: 1
  format: pcm16
  frame_samples: 512
output:
  sample_rate: 24000
  channels: 1
  format: pcm16
  buffer_ms: 80
realtime:
  auto_endpoint: true
  barge_in: true
  partial_transcription: true
  streaming_playback: true
  echo_cancellation: false
chunking:
  min_chars: 8
  preferred_chars: 20
  max_chars: 40
  max_wait_ms: 200
```

### config/storage.yaml

```yaml
storage:
  database: data/database/studio.db
  save_user_audio: true
  save_conversation: true
  recordings_dir: data/recordings
  synthesized_dir: data/synthesized
  async_write: true
  retention_days: null
```

### config/security.yaml

```yaml
security:
  api_key_required: true
  admin_login_required: true
  cors_allowed_origins: []
  max_upload_size_mb: 100
  rate_limit_per_minute: 60
```

### config/llm.yaml

```yaml
llm:
  enabled: false
  provider: openai_compatible
  base_url: ${LLM_BASE_URL}
  api_key: ${LLM_API_KEY}
  model: ${LLM_MODEL}
  streaming: true
  temperature: 0.3
  max_tokens: 512
```

端口、限流、VAD、音频缓冲及分句值是初始设计参数，不代表已验证最优值。若 `external_access` 关闭，应切换实际监听地址到 loopback 并提示需要重启服务；不能只改变 UI 状态。

## 11. 低延迟优化及验收

- 模型常驻并预热；测量冷启动与热启动差异，区分模型载入与推理。
- ASR 先验收短句/文件识别，再实现滚动分块、上下文管理与去重。
- VAD 约 300ms 初始静音阈值，实测误截断和长停顿，动态调整。
- TTS 对 LLM 文字按自然短语分句，避免逐字合成或等待全文；流式 PCM 播放。
- 单一有界 GPU 调度器，实时请求优先但避免普通任务无限饥饿；对照测试 4bit/BF16 和现有 LLM 并行影响。
- 内存直传，避免频繁落盘；存储异步写入，保持背压、失败报告和安全关闭机制。
- 打断停止播放并取消后续输出；正在执行的 GPU kernel 未必能立即取消，需要忽略旧请求结果。
- 第二阶段先用耳机验证打断，扬声器环境需要回声消除（AEC）并检查自触发问题。

### 延迟预算（工程目标，不是实测或承诺）

| 指标 | 初始目标 |
|---|---|
| VAD 结束确认 | 约 300ms |
| Whisper 最终短句识别 | 100–300ms |
| LLM 首个可合成短语 | 300–700ms |
| Kokoro 热启动首段音频 | 100–200ms |
| 播放缓冲 | 约 80ms |
| 端到端（停止讲话至开始播放） | 争取 0.7–1.5s，取决于 LLM 与流水线 |
| 检测到打断至停止播放 | 争取 200ms 内 |

各环节耗时不保证简单相加达到目标；例如按上述预算中间值计算约 1.1 秒，实际网络、分句、调度及设备缓冲均可能增加延迟。不能将公开模型吞吐量等同于实际中文首段语音延迟。

### 基准测试

记录模型版本、macOS、输入长度、语言、采样率、量化方式及并行负载。分别测试短中文句、长中文段落、英文、日文和混合文本；每场景重复测试并记录样本量、P50/P95、失败率、首段耗时、完整耗时、实时倍率和峰值内存。ASR 增加识别错误率或人工抽样；TTS 比较听感、发音及吞吐。端到端使用实际麦克风与播放器测量，而非仅计算服务器处理时间。

报告输出 `reports/benchmark-YYYYMMDD.json` 和 Markdown 摘要。第一阶段主要验收独立 ASR/TTS 和 Web 控制台；完整端到端目标在第二阶段 LLM 接入后验收。

## 12. 服务管理

| 命令 | 计划功能 |
|---|---|
| ./scripts/setup.sh | 初始化环境及依赖 |
| ./scripts/download_models.sh | 下载并校验模型 |
| ./scripts/build_web.sh | 构建前端 |
| ./scripts/start.sh | 启动、加载模型及健康检查 |
| ./scripts/stop.sh | 优雅停止、清理资源 |
| ./scripts/restart.sh | 重启 |
| ./scripts/status.sh | PID、端口、就绪状态 |
| .venv/bin/python scripts/warmup.py | 模型预热 |
| .venv/bin/python scripts/benchmark.py | 基准测试 |
| ./scripts/backup.sh | 数据库及授权音频备份（后续完善） |
| tail -f logs/studio.log | 查看日志 |

这些是待开发的脚本，不是已经存在的文件。启动脚本使用项目根目录、固定 Python 环境及缓存路径，检查端口占用和重复启动；停止脚本仅停止自己管理的服务。后续可选注册 launchd 用户级服务，第一阶段不默认注册开机自启。

## 13. 分阶段实施计划

### 第一阶段：完整基础平台（必须交付 Web）

- [ ] 检查 macOS、ARM64、磁盘、现有目录和端口，记录环境。
- [ ] 建立独立 Python 环境、前端工程和依赖锁文件。
- [ ] 下载、校验并独立验证 Whisper、Kokoro、Silero。
- [ ] 完成模型加载、预热、常驻与统一 GPU 调度。
- [ ] 实现独立 STT 与 TTS API，包含鉴权、输入限制、错误处理。
- [ ] 实现 Vue Web 管理控制台，完成登录、概览、ASR、TTS、历史、模型、API、监控及设置；实时对话入口标记为待启用。
- [ ] 实现 SQLite、音频文件存储及两个独立默认开启的持久化开关。
- [ ] 验证开关四种组合，检查日志、临时文件及异步写入队列。
- [ ] 完成默认外部访问、管理员认证、API Key、权限隔离及限流。
- [ ] 提供受信任 HTTPS/WSS 接入选项并验收远程浏览器录音。
- [ ] 支持历史查询、播放、导出、删除和音色选择。
- [ ] 提供启动、停止、重启、状态脚本及 API 文档。
- [ ] 完成 curl、OpenAI SDK、离线语音及真实性能验收。

### 第二阶段：低延迟实时语音对话

- [ ] 实现实时 WebSocket PCM 音频传输与会话状态管理。
- [ ] 集成 Silero 自动断句、Whisper 滚动识别和最终确认。
- [ ] 接入可配置的流式 LLM（不影响两个独立语音 API）。
- [ ] 实现文字分句、Kokoro 流式合成及连续播放。
- [ ] 实现播放打断、任务取消、旧音频丢弃和实时字幕。
- [ ] 完善实时对话 Web 页面并测量端到端实际延迟。

### 第三阶段：优化与运维

- [ ] 对照 4bit/BF16，优化 VAD、分句、GPU 队列和缓冲。
- [ ] 完善扬声器回声消除、多轮及长时间运行稳定性。
- [ ] 测试并发请求、异常退出、磁盘不足和存储失败。
- [ ] 完成备份/恢复、日志轮转、保留期与磁盘配额。
- [ ] 按需配置 launchd 自动启动和异常重启。
- [ ] 输出最终性能、稳定性报告与运维手册。

## 14. 第一阶段交付验收清单

| 项目 | 验收要求 |
|---|---|
| Web | 能登录，核心页面真实联调，无伪造状态数据 |
| 网络 | 本机及授权外部设备可访问；远程录音在 HTTPS 下通过 |
| ASR | Whisper 使用 MLX 推理，curl、SDK、网页可识别并返回文字 |
| TTS | Kokoro 使用 MLX 推理，curl、SDK、网页可生成和播放有效音频 |
| VAD | ONNX CPU 推理正常 |
| 独立接口 | LLM 未配置或不可用时，ASR、TTS 仍正常 |
| 录音开关 | 默认开启，可单独关闭，重启保留 |
| 对话开关 | 默认开启，可单独关闭，重启保留 |
| 存储四种组合 | 不越权写入，关闭后无用户内容泄漏至日志/临时目录 |
| 历史 | 授权范围内可查询、播放、导出和删除 |
| 安全 | 无效密钥拒绝；历史隔离、密钥撤销、输入限制和登录保护通过 |
| 常驻 | 正常请求不重复加载权重；模型就绪可观测 |
| 离线 | 权重及依赖下载后，本地 ASR/TTS 不需要外部网络 |
| 运维 | 启动、停止、重启、状态和日志正常 |
| 性能 | 提供真实短句/长句、P50/P95、峰值内存及冷热启动报告 |

## 15. 参考项目与实施前核对事项

- MLX：https://github.com/ml-explore/mlx
- MLX-Audio：https://github.com/Blaizzy/mlx-audio
- Whisper MLX 模型：https://huggingface.co/mlx-community/whisper-large-v3-turbo-asr-fp16
- Kokoro：https://github.com/hexgrad/kokoro
- Kokoro MLX 4bit：https://huggingface.co/mlx-community/Kokoro-82M-4bit
- Silero VAD：https://github.com/snakers4/silero-vad
- FastAPI：https://fastapi.tiangolo.com/
- Vue：https://vuejs.org/

待实机确认：macOS 版本、既有目录及依赖、实际端口占用、Python/MLX-Audio/模型 revision 兼容性、中文音色及速度、网络访问范围、HTTPS 证书方案、现有 LLM 接口及真实延迟。本文为前述对话确认方案的整理，未重新联网验证所有依赖版本或仓库状态，也未执行安装、修改目标 Mac 或运行测试。

**最终实施基线：Studio Voice V1.1 = MLX Whisper + Kokoro + Silero VAD + FastAPI + Vue Web + SQLite/音频文件 + 默认外部访问及独立存储开关。**
