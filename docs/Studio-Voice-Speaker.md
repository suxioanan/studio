# Studio 声纹验证与说话人转录

## 三种用途

- **声纹管理**：在控制台明确同意，录制三段同一个人的不同句子，每段至少约 2 秒有效人声。验证只检查该登录身份或 API Key 自己登记的模板，结果是匹配、不匹配或样本太短。可以删除；不会把登记/验证录音写入历史，不提供模板下载、姓名检索、相似度分数或自动重训练。
- **实时通话过滤**：默认关闭。用户在发起通话前勾选，并在该身份下登记。服务端在 VAD 判定一段说完之后验声纹，再决定是否送 ASR、记录或回复；不会先发未校验的实时字幕。说话人不匹配、样本太短、未登记或服务不可用时不放行，也不停止正在播放的回复。很短的语音打断可能无法验证，仍可用手动停止。通过验证的通话沿用普通通话的录音/历史配置；这不替代已有登录和权限校验。
- **分说话人转录**：在「语音转文字」选择“区分说话人”。每次录音从“说话人 1”重新编号，短片段、模糊片段可显示“未确定”；不会对照已登记的声纹，也不会从声纹猜姓名。有重叠讲话时不进行音轨分离，且短促轮换、噪声、回声和同一录音中音色接近都有可能误标。按钮不会覆盖原来的普通转录。

多人录入和第三方识别使用独立的 [多人声纹库 API](Studio-Voice-Speaker-API.md)，不会加入本人声纹或改变实时通话的过滤对象。

## 部署（可选，默认关闭）

1. 安装锁定的可选依赖：`uv sync --locked --extra speaker`。现有 Studio 的 ASR、TTS、VAD 安装流程不变。
2. 由管理员准备受信任的 CAM++ ONNX 文件。验证候选为 [sherpa-onnx 官方发布的中文 CAM++ 模型](https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx)，SHA-256 `e6af4d4c444f3dab01d991bb9b7d5af98eb979e329f6c8880a19d5553561ed25`。部署前核对模型的适用许可。应用不会自动下载权重。
3. 由服务用户生成 32 字节随机密钥，存在其独占（如 0600）的普通文件中，不与数据库同放，不提交、不发送到聊天。用排他创建避免覆盖既有密钥：

   ```sh
   (umask 077; set -C; openssl rand 32 > /absolute/private/path/voiceprint.key)
   ```

4. 给服务进程设置 `STUDIO_SPEAKER_MODEL=/absolute/path/campplus.onnx` 和 `STUDIO_SPEAKER_KEY_FILE=/absolute/private/path/voiceprint.key` 后按运维流程重启。只配置模型时，可用匿名分段，但声纹登记/验证及通话过滤不可用。构建 Web 时沿用 Studio 原流程。只有内部测试确认稳定后才在客户端主动打开通话过滤。
5. `STUDIO_SPEAKER_THRESHOLD` 默认 0.75（测试起点，不是准确率承诺）。上线前用双方同意且与部署麦克风、环境匹配的样本评估误接收和误拒绝，尤其注意录音回放、合成声音、噪声和电话压缩。**没有实现活体检测**，不要作为登录、支付或其它敏感操作的单一凭证。

声纹模板使用 AES-GCM，密文绑定当前归属身份和模型指纹。重录或清除会使尚在计算的旧结果无效；撤销 API Key 同步清除该 Key 的模板。密钥丢失、密文损坏或更换模型时，需要由用户重新登记，不应静默使用旧数据。备份中的密文还受运维备份周期约束；保管密钥与数据库应分开。不要把多人语音文件用于录入，且只应处理明确同意的音频。

## 接口

现有 Authorization Bearer 或控制台会话规则不变。每个 API Key 和控制台管理员是各自独立的声纹空间。

| 方法 | 路径 | 参数 / 返回 |
|---|---|---|
| GET | `/v1/audio/voiceprint` | `{available,enrolled}` |
| POST | `/v1/audio/voiceprint/enroll` | multipart：三次 `samples`，另带 `consent=true` |
| POST | `/v1/audio/voiceprint/verify` | multipart `file`，返回 `status: match/no_match/too_short` |
| DELETE | `/v1/audio/voiceprint` | 清除当前身份模板，即使模型不可用也允许 |
| POST | `/v1/audio/diarizations` | multipart `file`，可选 `speaker_count`（1–6，最多分多少类，不保证强制填满）及 `language`（zh/en/ja）；返回 `segments: [{speaker,start,end,text}]`，时标为秒，有 `speaker_1` 等标签或 `unknown` |
| WS | `/v1/realtime?speaker_filter=1` | 只有实时对话支持。确认启用时 `ready.speaker_filter=true`；验证未通过时会收到无 `turn` 字段的 `speaker.rejected`，不影响已有回复 |

验证/登记每文件限 4 MiB、最多 20 秒音频；网页麦克风 8 秒自动停，实时通话每段 12 秒的上限不变；分说话人转录限 24 MiB、120 秒。长文件请先切分。声纹文件推理与实时声纹计算分别限流，对话以外的 ASR 分段复用现有队列，不为整个文件长时间占用 ASR。

## 隔离验证

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python scripts/test_speaker_diarization.py -v
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python scripts/smoke_speaker_macos.py /absolute/path/campplus.onnx
```

最后一项需要本机 macOS Tingting / Daniel 语音、既有 Silero / Whisper 权重和 speaker 依赖；所有语音均现场合成，使用临时数据库和临时密钥，不访问线上服务、不使用真人录音。
