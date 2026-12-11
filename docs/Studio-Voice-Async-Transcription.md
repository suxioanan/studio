# Studio Voice 异步转录任务

本机控制台的「转录任务」和 API 共用同一个队列。每个音频独立排队；关闭浏览器不影响已经提交的任务。Studio 运行时才能处理，重启后从最近已完成的时间段继续。本版本是普通转录，不做长音频分角色；新任务的字幕优先采用转写模型的分段时间戳，不是逐词对齐。旧任务或模型没有可靠时间戳的片段会明确按粗时间段显示。

## API

使用原有 Studio Bearer 认证。有普通语音业务权限的密钥（普通或所有权限）可以调用，声纹专用密钥不行。第三方应用的额度由该应用共享，轮换密钥仍可查询自己的任务，其他应用不能读结果。浏览器控制台只显示控制台身份自己提交的任务。

| 接口 | 用途 |
| --- | --- |
| POST /v1/audio/transcription-jobs | multipart 表单：file、language（zh/en/ja），必传 Idempotency-Key 请求头。返回 202 与任务 ID。 |
| GET /v1/audio/transcription-jobs | 最近 50 个未到期任务，结果结构为 {jobs}。 |
| GET /v1/audio/transcription-jobs/{id} | 查询状态、done/total、expires_at（Unix 秒）和 retryable。建议每 3–5 秒轮询，收到 429 后退避。 |
| POST /v1/audio/transcription-jobs/{id}/cancel | 取消未完成任务；进行中的模型调用结束后丢弃输出。 |
| POST /v1/audio/transcription-jobs/{id}/retry | 重试仍持有源音频的失败任务，继续未完成段；坏文件或超时长应修正后新建任务。 |
| GET /v1/audio/transcription-jobs/{id}/result | 已完成时默认返回原有的 {text,segments}，并附带 {cues,subtitle_timing}；时间单位为秒。可传 ?format=srt 或 ?format=vtt 下载原始字幕；未完成返回 409。 |

示例（在调用端安全注入 `STUDIO_API_KEY`；重试原提交时使用相同的 `JOB_REQUEST_ID`）：

```sh
BASE_URL=http://127.0.0.1:8765
printf 'Authorization: Bearer %s\n' "$STUDIO_API_KEY" |
  curl --fail-with-body -sS -H @- -H "Idempotency-Key: $JOB_REQUEST_ID" \
    -F 'language=zh' -F 'file=@meeting.wav' "$BASE_URL/v1/audio/transcription-jobs"
# 用上一步返回的 id 代入 JOB_ID，可间隔几秒查询状态。
printf 'Authorization: Bearer %s\n' "$STUDIO_API_KEY" |
  curl --fail-with-body -sS -H @- "$BASE_URL/v1/audio/transcription-jobs/$JOB_ID"
```

任务状态：queued、running、cancelling、cancelled、failed、completed。调用方应为每个逻辑提交生成一个 ID，遇到网络中断重发时复用。同一身份、同一 ID、音频和语言相同时返回原任务；内容不同返回 409。幂等记录随任务到期清理。

单文件最多 64 MiB、30 分钟；控制台一次可选最多 10 个文件，但同一身份最多同时排队和处理 4 个，其余文件可等队列释放后再次提交。后台单工作进程复用原有 ASR 模型，不另外绑端口。第三方仍需运维批准的 HTTPS 地址，不要暴露本机监听。暂不提供回调、跨机器共享队列或长音频分人。

## 数据保留

任务和输出从提交起最多保留 24 小时，服务运行时自动清理。音频是私有暂存，不加入历史；完成、取消或不可重试的失败后删除。可重试的失败只保留到同一截止时间。关闭「保存用户音频」或「保存对话」任一选项时，不允许提交或查看任务，并清除暂存任务。机器关机时清理在下次启动补做。输出可在控制台校对并导出 SRT、VTT、TXT 或 JSON。

本机回归可运行 scripts/check_speaker_workspace.sh；macOS 可另运行 scripts/smoke_transcription_jobs_macos.py，使用系统合成音频和临时数据库，不接触实际录音或密钥。

## 在控制台校对字幕

打开「转录任务 → 查看结果」。点击时间戳可以播放当前位置：本页若还持有刚提交的文件会直接使用，否则在浏览器里重新选择原文件，不会重新上传。可改文字、微调起止秒数、新增或移除字幕；需要区分说话人时，可手动分配、跨页合并匿名标签。不使用声纹库自动命名。

不保存的修改只在当前页面内存中。点「保存字幕草稿」后可重新打开任务继续编辑；历史版本、发布与授权见下文。原有结果 API 仍返回服务端未编辑的原始字幕。JSON 里的 subtitle_timing 为 model_segments、chunk、mixed 或 none。

## 保存、恢复和发布

- 「查看结果 → 字幕草稿和发布」可以保存修改。原始转录保持不变；每个任务最多保留 30 个版本，仍随原任务从提交起最多保留 24 小时。多窗口冲突会提示加载最新稿，不会静默覆盖另一窗口已保存的稿。
- 选一份历史版本点「恢复为新版本」会保留历史并另存一份，同样不会更新已发布版。
- 确认内容后，选择具体第三方应用，点击「发布已保存版本」。只有具有普通语音 API 权限的应用可选。每个应用只得到对它发布的那一份，经批准后可再手动替换或撤回。不向该应用共享控制台任务的原始转录、原音文件或其它草稿。应用换 Key 不改变发布权限；它对自己的原有转录任务的接口权限也不变。
- 第三方使用对应应用的 Bearer 密钥调用 GET /v1/audio/transcription-jobs/{id}/published-subtitle，默认 JSON，也支持 ?format=srt 或 ?format=vtt。未发布、撤回、过期或对其它应用发布时统一返回 404。撤回不能收回已被对方下载的文件。关闭任务存储设置会清理任务、草稿及发布记录。
