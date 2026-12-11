# Studio Voice 第三方声纹库 API

这组接口用于比对**事先同意并明确登记**的说话人。它与 `/v1/audio/voiceprint` 的个人模板、实时通话的本人过滤，以及不关联身份的分说话人转录是不同的功能。比较结果仅供业务参考：没有活体检测，回放、合成声音、噪声和麦克风差异都可能影响结果；不要把它作为登录、支付或门禁的唯一依据。

## 服务地址和授权

- 在 Studio 主机上测试时，使用 `http://127.0.0.1:8765` 或运维确认的回环端口。其它机器通过运维批准的 HTTPS 地址接入，不把 HTTP 服务或令牌直接暴露到公网。`BASE_URL` 不包含 `/v1`。
- 调用端在服务端保管 `Authorization: Bearer <STUDIO_API_KEY>`，不要写进网页、查询参数、日志或聊天。不要和使用者共享能管理声纹的密钥。
- 管理员在 Studio 控制台发放专用 API Key，并按工作所需授权：`none`（默认，包括升级前的旧 Key）不能访问此声纹库；`identify` 只能列表和识别明确授予该 Key 的档案；`manage` 还可以创建和删除它自己的档案。新增 `all`（控制台显示「所有权限」），可调用普通业务 API 和 `manage` 能调用的声纹库 API；不是管理员，不能发放密钥、替换管理员录入的声纹或改变其他档案授权。声纹库范围不变：只看自己录入及逐个授权的档案；只管理自己录入的档案。专用 `identify` / `manage` Key 仍只用于声纹库，不能访问普通转录、个人声纹或实时通话。已有密钥不会自动升级。
- 本组接口须在本机安装声纹模型和加密密钥，见 [声纹功能部署说明](Studio-Voice-Speaker.md)。`available: false` 表示模型或加密条件未就绪；不能将它解释成“不匹配”。

## API

| 方法及路径 | 输入 | 结果 |
| --- | --- | --- |
| `GET /v1/audio/speaker-profiles` | 无 | `{available, profiles}`。档案含 `id`、`username`、`created_at`（Unix 秒）、`manageable`；只有控制台管理员视图含 `key_ids`。空列表不代表服务器上没有其它归属人的档案。 |
| `POST /v1/audio/speaker-profiles` | `multipart/form-data`：`username`、`consent=true`，同名 `samples` 字段发三次 | `201` 返回新档案，为同一个人录制三个不同样本，每段至少约 2 秒有效人声；仅可录入已获同意的音频。每个身份最多 32 个自有档案。 |
| `POST /v1/audio/speaker-profiles/identify` | `multipart/form-data`：`file`；可选 `username`（第三方做一对一验证请填写） | 返回 `status`。传用户名时只比对它在调用者授权范围内对应的一个档案，不回退到全库；不指定目标时才在获授权的声纹库内查找。只有 `match` 返回 `speaker_id` 和 `username`。 |
| `DELETE /v1/audio/speaker-profiles/{id}` | 无 | `204`，仅归属人可删，删除后该档案不再参与匹配。 |
| `PUT /api/speaker-profiles/{id}/grants` | JSON `{"key_ids":["<由控制台显示的 Key ID>"],"consent":true}` | 仅控制台管理员可为控制台登记的档案替换授权列表；新增共享必须确认已取得本人同意，传 `consent: true`。仅撤销无需再次确认，传空 `key_ids` 撤销全部。返回 `{key_ids}`；每档最多 32 个授权 Key，ID 不是明文令牌。 |

识别状态：`match`（匹配到唯一候选）、`no_match`（无匹配）、`too_short`（有效人声不足）、`uncertain`（有多个接近候选，不能唯一确定）。不要把 `uncertain` 当成许可，也不要因为拿到一个档案 ID 就跳过业务授权。录入与识别每个文件最多 4 MiB、20 秒。第三方结果不包含相似度数值、向量或录音；`username` 是登记时填入的业务用户名，不是模型识别出的姓名，也不等于 Studio 登录账号。建议使用第三方系统中的稳定用户名。匹配区分大小写，去除首尾空白后按 Unicode NFC 精确匹配，不支持前缀或模糊查询。同一个调用方的可见范围不能新增重名档案（录入和授权均检查）；若旧库已存在可见的同名档案，按用户名查找返回 `409 ambiguous_speaker_username`，不猜测。旧 `label` 原值可作为用户名使用，无需重新录音；API 保留旧 `label` 和 `speaker_id` 的兼容用法，但录入不能同时传 `username` 和 `label`，验证不能同时传 `username` 和 `speaker_id`，也不要传空的选择字段。

无效、撤销或缺失的令牌返回 `401`；已认证但权限不足返回 `403`。指定的档案不存在、已删除或不在调用者可见范围时返回 `404`。如果识别期间档案或授权范围发生变化，返回 `409 changed` 且不返回候选信息；应刷新授权后的列表。格式或体积不合要求应换用合规样本；排队满或声纹服务不可用时按 `429`、`503` 处理，不盲目重试登记请求。

## 示例

在安全的进程环境注入 `STUDIO_API_KEY`。示例通过标准输入传授权头，避免把令牌直接写入命令参数。不要启用 shell 跟踪或 HTTP 调试输出。登记需要 `manage` Key；识别可使用已获明确授权的 `identify` Key。

```sh
BASE_URL=http://127.0.0.1:8765
studio() {
  printf 'Authorization: Bearer %s\n' "$STUDIO_API_KEY" |
    curl --fail-with-body -sS -H @- "$@"
}

studio "$BASE_URL/v1/audio/speaker-profiles"
studio "$BASE_URL/v1/audio/speaker-profiles" \
  -F 'username=demo.user' -F 'consent=true' \
  -F 'samples=@first.wav' -F 'samples=@second.wav' -F 'samples=@third.wav'
studio "$BASE_URL/v1/audio/speaker-profiles/identify" \
  -F 'file=@candidate.wav'
# 第三方按其业务用户名做一对一声纹验证：
studio "$BASE_URL/v1/audio/speaker-profiles/identify" \
  -F 'file=@candidate.wav' -F 'username=demo.user'
studio -X DELETE "$BASE_URL/v1/audio/speaker-profiles/$SPEAKER_ID"
```

录入和验证音频不保存到 Studio 的语音历史；只持久化加密模板、用户名和归属/授权元数据。撤销共享后目标 Key 不再看见或匹配该档案；撤销 Key 会使令牌失效，并清除该 Key 独立录入的档案与关联授权；控制台拥有的档案不受影响。业务端也应及时清理此前复制出的用户名或识别结果。业务端应只为明确目的保留记录。备份中的已删除数据仍遵循部署方的保留周期。

## 控制台：排查未匹配与重新录入

在「多人声纹库」指定用户名验证时，管理员控制台会显示当次比对分数和通过门槛。它不是百分比或准确率，不写入日志或历史。第三方 API Key 无权请求分数。

连续验证失败时，可在原档案点击「重新录入声纹」。征得同一人同意后，使用三段音频建立新模板，再另录第四段验证。同一第四段分别对比旧模板和新模板；新模板须通过原有一对一门槛。若旧模板也通过且新模板没有明显改善（新分数比旧分数高不到 0.02），控制台保留旧模板。替换不改变用户名、档案 ID 或授权。保留原第三方授权需要当事人再次同意。若第四段不通过、复用同一段录音，或测试时授权发生变化，原模板和授权不变。第四段只做验证，不参与建模。

## 本地回归

`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_speaker_profiles.py -v` 使用合成 PCM 和一次性 SQLite，验证真实 HTTP 路由、授权隔离、撤销与模糊匹配，不收集真人音频。

macOS 可用 `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python scripts/smoke_speaker_profiles_macos.py models/speaker/campplus.onnx` 使用实际模型和系统合成的测试声音验证 1:1、1:N、普通未登记声音与撤销共享。此演练使用临时数据库和一次性密钥，不污染运行中的 Studio。

## 控制台：第三方应用与轮换

1. 在「第三方应用」为每个客户或业务系统创建应用，选择最小权限、每分钟调用额度和密钥有效期。仅需要声纹验证时用默认的只读权限。有效期支持 1–365 天或 `-1`（永久有效）；永久密钥仍可撤销，轮换时旧密钥仍按所选并行期到期。
2. 在「多人声纹库」逐个打开档案的「管理第三方授权」，取得当事人同意后添加对应应用。授权属于应用，不属于某一把密钥。仍传业务 `username` 和 `file`，旧调用代码不用改。
3. 仅在本机或可信 HTTPS 接入环境签发密钥。明文只显示一次，放到调用端的密钥管理服务，不写入网页、URL、日志、命令参数或截图。
4. 轮换时先设置旧密钥并行期（15 分钟、1 小时或 24 小时，最长也不超过旧密钥原到期时间）。用新密钥在接入测试台验证，再切换应用配置。确认切换完成后撤销旧密钥，或等它到期；有两把有效密钥时须先等旧密钥失效再轮换。遇到泄露可以选立即切换或直接撤销。过期或撤销的密钥发起新请求将得到 `401`；已打开的应用 WebSocket 定期复查。已经执行的请求不能事后取消。
5. 每个应用的新旧密钥共享滚动 60 秒限额（1–600 次，或 `-1` 不设每分钟限额，建议仅用于测试）；超限返回 `429`，应退避后再试。计数在当前单进程内，重启清空；不是跨实例或月度计费额度。撤销密钥不删除应用档案、历史或授权。旧的独立 API Key 保持原权限和限额。

管理端端点均需要控制台会话，第三方 Bearer 不可访问：

- `GET /api/integrations` 查看应用、权限、额度和密钥状态，不返回密钥明文。
- `POST /api/integrations` 创建并签发首把密钥：`{name, speaker_access, requests_per_minute, expires_in_days}`。
- `PATCH /api/integrations/{app_id}` 更新 `{requests_per_minute}`。
- `POST /api/integrations/{app_id}/rotate` 签发新密钥：`{expires_in_days, grace_minutes}`。
- `DELETE /api/integrations/{app_id}/keys/{key_id}` 撤销指定密钥。

## 控制台：第三方接入测试

在「第三方接入测试」填入要验证的 API Key、授权过的业务用户名和一段已获同意的测试录音。测试调用当前 Studio 的真实 `POST /v1/audio/speaker-profiles/identify`，不会使用控制台 Cookie 兜底，也不跟随重定向。界面只在 HTTPS 或可信回环地址允许发送。测试密钥只保留在当前页面内存，离开页面清除；cURL 示例始终以固定占位符显示，不填入输入框的内容。

控制台通过管理员限定的 `GET /api/speaker-identify/metrics` 读取统计。只统计该识别接口的 **Bearer POST**（包括无效令牌、限流和请求校验失败），不统计控制台 Cookie 请求，也不统计其它声纹或语音接口。不采集请求参数、返回体、档案 ID、业务用户名、音频或密钥信息。最近 60 分钟按分钟在本进程内聚合，最多保留 60 个桶。重启清零，多实例部署时不是全局报表。

- `requests` 为该窗口内尝试的调用次数；`http_failures` 为非 2xx 次数，`failure_rate = http_failures / requests`。没有调用时失败率为空。HTTP 200 的 `no_match`、`too_short`、`uncertain` 是正常比对结果，不计作 HTTP 故障。
- `by_status` 固定拆分为 HTTP 2xx `accepted`、401 `unauthorized`、403 `forbidden`、404 `not_found`、429 `throttled`、5xx `server_error`、其余非 2xx `other_error`。
- `rate_limit` 直接来自现有认证限流器：每个已认证 Key 在滚动 60 秒内最多 60 次，与该 Key 调用的其它受同一限制的接口共享。429 同时可能表示推理队列忙，统计不能把它解释为一定用完了 Key 的额度。
