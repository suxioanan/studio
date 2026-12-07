# Studio Voice 第三方 API 对接文档

适用于 Studio Voice 1.1 当前部署。HTTP 接口用于提交语音识别或合成任务，WebSocket 接口用于实时转录和多轮语音对话。地址和 API Key 由部署方提供。

## 1. 地址与授权

| 用途 | 地址示例 |
|---|---|
| HTTP 基础地址 | `http://<Studio-Voice 主机>:8765` |
| OpenAI SDK base_url | `http://<Studio-Voice 主机>:8765/v1` |
| WebSocket 基础地址 | `ws://<Studio-Voice 主机>:8765` |

第三方客户端统一在 HTTP 请求和 WebSocket 握手中发送：

```http
Authorization: Bearer <STUDIO_API_KEY>
```

管理员在控制台的「API 密钥」页面创建或撤销密钥。创建时只展示一次明文。密钥撤销后，新请求和新 WebSocket 握手会被拒绝。已建立的 WebSocket 连接在本次握手后不再检查密钥，撤销时应主动断开相关连接。第三方服务应在服务端保管密钥，避免将它放进浏览器源码、查询参数或日志。跨共享网络接入时使用部署方提供的 HTTPS/WSS 或受信任的加密通道。

每个密钥在 60 秒内最多 60 次受认证请求，WebSocket 按握手计入。实例同时最多接受 4 条实时连接。推理资源由 HTTP 和实时任务共享，队列满时可能返回限流错误。

浏览器原生 WebSocket API 无法设置 Authorization 头。自建第三方页面应由自己的后端保管密钥并转发。本系统默认未开放跨域 CORS，控制台同源会话是独立的登录方式。

以下示例约定 `BASE_URL` 已设置为 HTTP 基础地址（不含 `/v1`），`STUDIO_API_KEY` 已通过安全方式注入环境。

```sh
curl -fsS "$BASE_URL/ready"
curl -fsS "$BASE_URL/v1/models" -H "Authorization: Bearer $STUDIO_API_KEY"
curl -fsS "$BASE_URL/v1/voices" -H "Authorization: Bearer $STUDIO_API_KEY"
```

`/ready` 返回 200 表示语音模型就绪，503 表示暂不可用。LLM 连通性需通过实际对话验证。

## 2. 语音转文字

**POST `/v1/audio/transcriptions`**，请求类型为 `multipart/form-data`。

| 参数 | 必填 | 说明 |
|---|---|---|
| `file` | 是 | FFmpeg 可解码的非空音频，例如 WAV、MP3。文件最多 100 MiB，解码后时长最多 120 秒。 |
| `model` | 否 | 默认且仅支持 `whisper-large-v3-turbo`。 |
| `language` | 否 | 默认 `zh`，可指定 Whisper 支持的两个字符语言码，例如 `en`、`ja`。 |
| `response_format` | 否 | `json`（默认）或 `text`。 |
| `temperature` | 否 | 0–1，默认 0。 |

此 HTTP 路由在完成整段识别后返回。低延迟字幕使用第 4 节的实时转录接口。

```sh
curl --fail-with-body "$BASE_URL/v1/audio/transcriptions" \
  -H "Authorization: Bearer $STUDIO_API_KEY" \
  -F 'file=@sample.wav' \
  -F 'language=zh' \
  -F 'response_format=json'
```

JSON 响应示例：

```json
{"text":"你好，欢迎使用语音服务。"}
```

指定 `response_format=text` 时返回 UTF-8 纯文本。

## 3. 文字转语音

**POST `/v1/audio/speech`**，请求类型为 `application/json`。

| 参数 | 必填 | 说明 |
|---|---|---|
| `input` | 是 | 待合成文本，1–2000 字符。 |
| `model` | 否 | 默认且仅支持 `kokoro-82m`。 |
| `voice` | 否 | 默认 `zf_xiaobei`。从 `GET /v1/voices` 获取已安装音色，并选择与语言匹配的音色。 |
| `lang_code` | 否 | Studio 扩展。默认 `z`（中文），也支持 `a`（美式英语）、`b`（英式英语）、`j`（日语）。 |
| `speed` | 否 | 0.5–2.0，默认 1.1。 |
| `response_format` | 否 | `wav`（默认）或 `pcm`。 |
| `stream` | 否 | Studio 扩展，默认 `false`。设为 `true` 时必须同时指定 `response_format=pcm`。 |

WAV 返回 `audio/wav`。PCM 返回 `application/octet-stream`，24 kHz、单声道、16 位有符号小端，无 WAV 文件头。PCM 响应附带 `X-Audio-Format: pcm_s16le`、`X-Audio-Rate: 24000`、`X-Audio-Channels: 1`。流式 HTTP 的读取块边界可能拆开采样，播放器应保留尾部不足一个采样的字节后与下一块拼接。

```sh
curl --fail-with-body "$BASE_URL/v1/audio/speech" \
  -H "Authorization: Bearer $STUDIO_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"input":"你好，欢迎使用 Studio Voice。","voice":"zf_xiaobei","response_format":"wav"}' \
  -o speech.wav
```

流式例子：

```sh
curl --no-buffer --fail-with-body "$BASE_URL/v1/audio/speech" \
  -H "Authorization: Bearer $STUDIO_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"input":"你好。\n欢迎使用 Studio Voice。","voice":"zf_xiaobei","response_format":"pcm","stream":true}' \
  -o speech.pcm
```

### OpenAI Python SDK

识别和合成支持下面的 OpenAI 风格调用。服务支持的字段和格式以本文为准。Studio 专用参数可通过 SDK 的 `extra_body` 传入。实时 WebSocket 使用第 4 节的 Studio 协议。

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url=os.environ["BASE_URL"].rstrip("/") + "/v1",
    api_key=os.environ["STUDIO_API_KEY"],
)

with open("sample.wav", "rb") as source:
    result = client.audio.transcriptions.create(
        model="whisper-large-v3-turbo", file=source, language="zh",
    )
print(result.text)

with client.audio.speech.with_streaming_response.create(
    model="kokoro-82m", voice="zf_xiaobei", input="你好。", response_format="wav",
    extra_body={"lang_code": "z"},
) as result:
    result.stream_to_file("speech.wav")
```

SDK 的 `with_streaming_response` 控制客户端读取 HTTP 响应的方式。若要启用 Studio 逐段合成，仍须在请求中明确传入 `stream: true` 和 `response_format: pcm`。

## 4. 实时语音对话与转录

| WebSocket 路径 | 用途 |
|---|---|
| `/v1/realtime` | 同一连接内多轮语音对话。需要部署方配置可用的 LLM 才会生成回复。 |
| `/v1/audio/transcriptions/realtime` | 实时中文转录，独立于 LLM。 |

### 客户端发送

1. 用 Bearer API Key 建立连接，等待服务器发送 `ready`。
2. 发送**二进制**音频消息。每条恰好 **1024 字节**，即 512 个采样、32 ms，格式为 **16 kHz 单声道 PCM16 小端**。按采集速率发送。末帧不足时补零。音频帧应去掉 WAV 文件头。
3. Silero 可自动判定一句结束。文件发送完后可发**文本 JSON** `{"type":"commit"}` 请求结束已检测到的当前语音段。若没有检测到有效语音，此指令可能不产生字幕。聊天时客户端应持续接收服务器消息，再继续发送下一轮录音。

收到 `ready.playback_guard=true` 的对话客户端可在开始播放回复时发送 `{"type":"playback","active":true}`，播放结束或清空播放队列时发送 `{"type":"playback","active":false}`。两条消息都可以附带当前 `turn`，以便服务端忽略过期的播放状态。等待回复或播报期间，服务端先按音量和持续时间筛选候选语音，再后台识别。确认候选语音是提问、直接请求或含打断提示词时，才发送新轮次的 `speech.start`。连续讲话时可约每秒检查已收到的片段，前一次确认未完成时不重复提交，无需等用户说完。确认期间原回复继续输出，忽略的候选语音不写进历史。

当对话连接声明 `ready.button_interrupt=true` 时，用户点打断按钮后，客户端立即清空本地待播音频，同时发送 `{"type":"interrupt","turn":1}`。`turn` 取本次连接中用户所打断的回答轮次。服务端取消该轮后续输出、解除播放保护，并返回 `{"type":"reply.interrupted","turn":1,"status":"interrupted"}`。当前轮重复请求返回 `already_interrupted`，过期、未来或无效轮次返回 `ignored`。回执保留同一条连接；下一次真实讲话才触发新的 `speech.start`。客户端可在发出指令后继续顺序发送麦克风帧，无须等待旧轮的 `reply.done`。对未声明能力的连接，客户端仅在本地停止播放。

两条实时路由当前使用中文识别。对话回复使用管理员在「回复声音」页面保存的中文 TTS 音色。静音期间可发送实时采集的静音帧。连续约 120 秒收不到客户端消息会关闭连接。重连后重新开始一段对话，上一个连接的模型上下文不会继承。

### 服务端返回

| 消息 | 字段与处理 |
|---|---|
| `ready` | `input_rate`、`output_rate`、`frame_bytes` 描述音频格式。若 `llm=false`，只处理实时转录。 |
| `speech.start` | `turn` 表示检测到新的用户语音轮次。收到后立即停止并清空旧轮次待播放的音频。 |
| `speech.end` | `turn`。本轮音频已提交识别，客户端可显示正在识别。 |
| `transcript.partial` | `turn`、`text`。滚动估计，可能重复或变化，用于替换临时字幕。 |
| `transcript.final` | `turn`、`text`。本轮最终识别结果。 |
| `reply.delta` | `turn`、`text`、`voice`。按顺序追加 `text` 到本轮回复，`voice` 是本轮播报音色 ID。 |
| 二进制音频 | 对话回复，**24 kHz 单声道 PCM16 小端**，无文件头。按消息顺序读取并播放，长度随合成片段变化。 |
| `metrics.turn` | 诊断事件。含 `turn`、`endpoint` 和 `timings_ms`。多数时间点以该轮断句或提交为零点，`vad_tail_ms` 表示服务端记录的语音尾段。字段会随链路而异。 |
| `reply.done` | `turn`、`audio_chunks`、`audio_ms`。该轮服务端回复输出结束，播放器可能仍有待播数据。音频计数和时长可用于核对接收完整性。 |
| `error` | `message`。当前操作失败，客户端可提示用户，按连接状态决定是否重试。 |

JSON 示例：

```json
{"type":"ready","input_rate":16000,"output_rate":24000,"frame_bytes":1024,"llm":true}
```

提前打断时可能不再收到旧轮次的 `reply.done`。以 `speech.start` 作为新的轮次边界，按 `turn` 丢弃旧文本和诊断事件。二进制音频没有内嵌轮次字段，按同一 WebSocket 上的消息顺序处理即可。

### Python 单轮对话示例

此示例使用支持 `additional_headers` 的 `websockets` 客户端。部署方须启用 LLM。先准备带语音的单声道 16 kHz PCM16 WAV：

```sh
ffmpeg -i input.wav -ar 16000 -ac 1 -c:a pcm_s16le sample.wav
```

```python
import asyncio
import json
import os
import wave
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect


async def main():
    base = urlsplit(os.environ["BASE_URL"])
    scheme = "wss" if base.scheme == "https" else "ws"
    url = urlunsplit((scheme, base.netloc, base.path.rstrip("/") + "/v1/realtime", "", ""))
    headers = {"Authorization": "Bearer " + os.environ["STUDIO_API_KEY"]}

    async with connect(url, additional_headers=headers) as socket:
        ready = json.loads(await asyncio.wait_for(socket.recv(), 10))
        if ready.get("type") != "ready" or not ready.get("llm"):
            raise RuntimeError("目标服务未启用语音对话")

        async def send_audio():
            with wave.open("sample.wav", "rb") as source:
                assert (source.getframerate(), source.getnchannels(), source.getsampwidth()) == (16000, 1, 2)
                while pcm := source.readframes(512):
                    await socket.send(pcm.ljust(1024, b"\0"))
                    await asyncio.sleep(0.032)
            await socket.send(json.dumps({"type": "commit"}))

        async def receive_audio():
            with wave.open("reply.wav", "wb") as reply:
                reply.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                while True:
                    message = await asyncio.wait_for(socket.recv(), 45)
                    if isinstance(message, bytes):
                        reply.writeframes(message)
                        continue
                    event = json.loads(message)
                    if event["type"] in {"transcript.final", "reply.delta"}:
                        print(event["text"])
                    elif event["type"] == "error":
                        raise RuntimeError(event["message"])
                    elif event["type"] == "reply.done":
                        return

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(send_audio())
            tasks.create_task(receive_audio())


asyncio.run(main())
```

示例适用于单段语音。生产多轮客户端需按 `turn` 管理播放队列及打断，按连接处理空闲超时和退避重连。

## 5. 错误处理

| HTTP 状态 | 含义 |
|---|---|
| 400 | 音频无法解码、时长超限、音色或格式不支持。 |
| 401 | 密钥缺失、无效或已撤销。 |
| 403 | 来源校验未通过。纯第三方调用应避免附带控制台 Cookie。 |
| 411 | 音频 POST 请求缺失有效 `Content-Length`。 |
| 413 | 文件或请求体超限。TTS 请求体最多 32 KiB。 |
| 422 | 请求字段缺失或类型、长度及范围校验失败。 |
| 429 | 请求限流或推理队列已满，可退避重试。 |
| 503 | 模型未就绪，稍后查询 `/ready`。 |

业务错误通常返回 `{"error":{"message":"…","code":400}}`。框架校验错误可能返回 `detail`，部分入口校验只提供 `error.message`。处理时以 HTTP 状态为准。若流式响应已开始再失败，连接可能直接中断。推理调用可能保存历史，网络重试也可能生成重复记录。

WebSocket 在握手前拒绝连接时常表现为 HTTP 403，客户端应先检查密钥、Origin 和模型状态。连接建立后，发送非 1024 字节的二进制消息会触发关闭码 1003，空闲超时可返回 1000。达到连接上限时服务侧使用 1013 拒绝，若拒绝发生在握手阶段，客户端也可能只看到 HTTP 403。
