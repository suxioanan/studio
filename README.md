# Studio Voice

本机 ASR、TTS、VAD 和管理控制台。模型加载完成后，语音推理无需 LLM 或外部语音 API。

## Git 仓库内容

| 分类 | 路径 | 提交方式 |
| --- | --- | --- |
| 后端、前端源码 | `src/`、`web/src/`、Vite 配置和 HTML 入口 | 提交 |
| 依赖声明和锁文件 | `pyproject.toml`、`uv.lock`、`web/package.json`、`web/package-lock.json` | 提交 |
| 安装、运维、模型下载与验证工具 | `scripts/`，包括 Silero 校验文件 | 提交 |
| 公共默认配置、部署模板和文档 | `config/`、`deploy/`、`docs/`、`README.md` | 提交公共内容。部署凭据由启动环境注入。 |
| 已安装依赖、编译产物及缓存 | `.venv/`、`web/node_modules/`、`web/dist/`、`__pycache__/`、`cache/` | 忽略，目标机按锁文件重建 |
| 下载的模型和音色 | `models/` | 忽略，按下表下载 |
| 本机数据和运行文件 | `data/`、`logs/`、`run/`、`reports/` | 忽略。SQLite、录音和备份单独迁移。报告按需脱敏分享。 |

`config/llm.env` 只提交可公开的默认地址和模型名。API Key、初始化令牌和证书私钥由实际部署环境保管。局域网自用的 `deploy/caddy/Caddyfile.lan` 也忽略，模板见 [HTTP 与 HTTPS 配置手册](docs/Studio-Voice-HTTP-HTTPS.md)。

### 模型下载与复现

| 模型 | 内容与存放位置 | 下载方式 |
| --- | --- | --- |
| Whisper Large V3 Turbo | macOS 使用 MLX 权重，Linux 使用 CTranslate2 权重，分别放在 `models/asr/` 的独立子目录 | `./scripts/download_models.sh`，按平台固定 Hugging Face revision |
| Kokoro 82M | macOS 使用 MLX 4-bit，Linux 使用 ONNX 权重和音色包，分别放在 `models/tts/` 的独立子目录 | 同上，分别固定 revision 或发布版本与 SHA-256 |
| Silero VAD | ONNX，`models/vad/silero-vad.onnx` | 同上，从固定版本下载并校验 SHA-256 |
| Qwen2.5 14B（可选） | Ollama 对话模型，存于 Ollama 管理的模型目录 | Ollama 已安装且运行时，执行 `./scripts/download_ollama_model.sh`。可传模型名。 |

新机器先执行初始化，再下载本地语音模型和构建前端。只使用 ASR/TTS 或接入已有远程 LLM 时，可跳过 Ollama 下载。按 [macOS 迁移手册](docs/Studio-Voice-Deploy-macOS.md) 或 [Linux 部署手册](docs/Studio-Voice-Deploy-Linux.md) 操作。

## 平台选择

复制 `config/runtime.env.example` 为 `config/runtime.env`，按目标机器修改两个值。安装、模型下载、启动和重启会自动读取该文件。首次迁移请在目标机从模板生成自己的配置。本地文件由 Git 忽略，模板随项目提交。模板写法允许已导出的同名变量临时覆盖文件值。

| 环境变量 | 可选值 | 默认 |
| --- | --- | --- |
| `STUDIO_PLATFORM` | `mac`、`linux` | 从宿主系统识别 |
| `STUDIO_GPU_ENABLED` | `0` 使用 CPU，`1` 启用 GPU | Mac 为 `1`，Linux 为 `0` |

Apple Silicon 使用 Metal。Linux CPU 和 NVIDIA CUDA 使用独立 ASR 后端，共用 CPU 上的 Kokoro ONNX 和 Silero ONNX。Linux CUDA 不会自动回退到 CPU。详细的运行库要求和验收命令见 Linux 部署手册。

## 启动与局域网调试

```sh
./scripts/setup.sh
./scripts/download_models.sh
./scripts/build_web.sh
./scripts/start.sh
./scripts/status.sh
```

服务默认监听 `0.0.0.0:8765`。本机打开 http://127.0.0.1:8765/，同一局域网的设备打开 `http://<Mac局域网IP>:8765/`。首次初始化所需令牌存放在 `run/setup-token`，管理员密码由操作者设置，至少 12 字符。登录后在 API 密钥页面创建调用密钥。两个内容保存开关默认开启，可在系统设置独立调整。

使用 `./scripts/stop.sh` 停止、`./scripts/restart.sh` 重启。日志见 `logs/studio.log`。

## 通过 HTTPS 访问

使用已配置 DNS、证书和网络可达性的 HTTPS 地址，以同一个 `STUDIO_ORIGIN` 启动网关和 Caddy。网关保留本机监听，Caddy 提供外部接入。

```sh
export STUDIO_ORIGIN=https://voice.example.com
./scripts/restart.sh
caddy run --config deploy/caddy/Caddyfile
```

用外部设备打开配置好的 HTTPS 地址并在语音识别页面验证录音许可和识别结果。局域网 HTTP 支持文件上传识别和语音合成。手机等外部设备通过普通 HTTP 访问时，浏览器一般会限制麦克风访问。使用 Caddy 时可通过 `STUDIO_HOST=127.0.0.1` 将后端限制为本机监听。

## 声纹与分说话人转录

控制台可选用本地声纹登记、实时通话过滤和匿名说话人转录。默认不启用通话过滤；依赖、模型、密钥文件与验收见 [Studio 声纹部署说明](docs/Studio-Voice-Speaker.md)。经本人同意录入其他人时使用独立的多人声纹库，调用与授权见 [多人声纹第三方 API](docs/Studio-Voice-Speaker-API.md)。

### Studio Voice 工作台

- **语音指令**：本机按住说指令，支持暂停配音、播放当前结果中的指定段和查询最近转录进度；见 [语音指令](docs/Studio-Voice-Commands.md)。

- **声音复刻**：Apple Silicon Mac 本机使用已获授权的参考音频生成标注为合成的语音，见 [声音复刻](docs/Studio-Voice-Replica.md)。

- **转录任务**：长录音普通转录，支持批量提交、关页后继续处理和 SRT/VTT 字幕校对导出。第三方轮询、幂等和保留期限见 [异步转录任务](docs/Studio-Voice-Async-Transcription.md)。

- **多人声纹库**：录入或更新同一人的模板时，按段查看录音质量问题。重新录入时，第四段不参与建模，独立用来比较现有模板和候选模板。单次结果只反映这一次测试，不是准确率。保留已有第三方授权仍需要本人同意。
- **第三方接入测试**：用业务用户名、专用 API Key 和经本人同意的测试音频，走同一服务真实的第三方鉴权和比对。只测试当前 Studio 实例，不把请求转给外部服务。看错误原因、调用量、失败率与限流；诊断统计不记录录音或明文密钥。
- **多人转录编辑**：在「语音识别」选择区分说话人。点时间定位原音，修改文字、整理匿名标签，再导出带时间戳的字幕或 JSON。编辑稿在当前浏览器页面中，不会自动加入声纹库或修改历史。

本地验收：安装开发测试所需的 Playwright（和 Chromium），在仓库根目录运行
`./scripts/check_speaker_workspace.sh`。macOS 上可另外传 `--real-model` 用系统合成测试语音跑真实模型，不用真人录音或业务密钥。
若 Playwright 不在 `web/node_modules`，可用 `STUDIO_PLAYWRIGHT_MODULE` 指向已有的测试模块入口。

## 接口验证

第三方接入前，按 [HTTPS 接入验收](docs/Studio-Voice-Partner-Acceptance.md) 在本机做隔离演练，再从实际调用环境复测。

`scripts/verify_api.py` 使用临时库验证 OpenAI Python SDK、VAD、登录、密钥撤销、历史记录隔离和四种存储策略。需要可访问 Metal GPU，且 `data/samples/zh-smoke.wav` 已准备。

```sh
HF_HOME="$PWD/cache/huggingface" HF_HUB_OFFLINE=1 PYTHONPATH="$PWD/src" .venv/bin/python scripts/verify_api.py
```

## 备份

`./scripts/backup.sh` 在 `data/backups/` 生成 SQLite 与关联音频的一致快照。备份包含历史内容和账户信息，文件权限继承项目的私有运行环境。备份过程会暂时阻止内容写入。

## 实时转录与对话

在控制台打开「实时对话」。局域网 HTTP 可选择音频文件，按原速推送实时转录。Mac 本机通过 `127.0.0.1` 访问时，可在浏览器许可后使用麦克风。

`/v1/audio/transcriptions/realtime` 提供独立转录，`/v1/realtime` 可选接入 OpenAI 兼容 LLM。两条路由接收每帧 512 个采样的单声道 16 kHz PCM16 LE。服务返回 JSON 字幕与事件，对话语音以 24 kHz PCM16 LE 二进制帧返回。发送 `{"type":"commit"}` 可结束当前语音段。Cookie 会话须匹配 Origin，客户端也可以使用 Bearer API Key。

在启动服务的环境中设置 `LLM_BASE_URL` 和 `LLM_MODEL` 后重启，即可启用对话回复。服务端需要鉴权时同时设置 `LLM_API_KEY`。请使用信任的 LLM 服务，语音转录文本会发送给该服务。

本机部署默认从 `config/llm.env` 使用已有的 Ollama 和 `qwen2.5:14b`。如需更换，启动前设置对应环境变量。将 `LLM_BASE_URL` 设为空字符串可切回仅转录。

### 恢复演练

```sh
.venv/bin/python scripts/restore.py data/backups/选定的备份.tar.gz data/restored
```

恢复到新目录后可用 `STUDIO_DATA="$PWD/data/restored" STUDIO_PORT=8766 ./scripts/serve.sh` 验证。恢复会检查 SQLite、校对音频引用并使备份中的旧登录会话失效。

## 历史保留与日志

控制台的「系统设置」可分别设置历史保留天数和音频配额，两项默认不限。显式启用保留期后，保存时、服务启动时及以后每小时清理到期记录和音频。配额只计算录音及合成音频，达到上限时照常返回推理结果，按其他保存设置保留可保存的文本。单独创建的备份由操作者管理。

`logs/studio.log` 按 5 MiB 滚动，保留最近三个归档。启动和第三方库直接输出可在 `logs/bootstrap.log` 查看。
