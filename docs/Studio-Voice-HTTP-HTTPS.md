# Studio Voice HTTP、SSH 转发与局域网 HTTPS 配置

示例使用部署 Mac 的局域网地址 `192.168.21.34`。迁移后替换为新地址，并尽量固定 IP，例如在路由器设置 DHCP 地址保留。本手册以手动启动为例。

## 1. 选择访问方式

| 使用场景 | 访问地址 | 麦克风 |
|---|---|---|
| 部署 Mac 本机 | `http://127.0.0.1:8765/` | 浏览器授权后可用 |
| 可信局域网文件识别、合成、API 调试 | `http://192.168.21.34:8765/` | 普通局域网 HTTP 通常不可用 |
| Windows 或 Linux 临时使用麦克风 | 通过 SSH 转发打开客户端本机 `http://127.0.0.1:8765/` | 浏览器授权后可用 |
| 手机或多台设备直接访问并录音 | `https://192.168.21.34:8443/` | 信任本地 CA 后，再授予麦克风权限 |

这些步骤配置的是客户端到 Studio Voice 的入口。部署在同一 Mac 上的 Ollama 仍可使用 `http://127.0.0.1:11434/v1`。

## 2. 保持或切回局域网 HTTP

在部署 Mac 的项目目录执行：

```sh
cd /Users/sunan/AI_LLM/studio
unset STUDIO_ORIGIN
export STUDIO_HOST=0.0.0.0
export STUDIO_PORT=8765
./scripts/restart.sh
./scripts/status.sh
curl -fsS http://127.0.0.1:8765/ready
curl -fsS http://192.168.21.34:8765/ready
```

两个就绪检查应返回 `{"status":"ready"}`。在另一台局域网设备打开上述 LAN 地址，重新登录，验证文件识别和语音合成。如果访问不到，检查 Mac 防火墙、端口监听和 Wi-Fi 客户端隔离。普通 HTTP 上的密码、密钥、录音和回复以明文传输，限定在可信局域网内调试。

## 3. 可选：用 SSH 转发录音

前提是客户端已能 SSH 登录部署 Mac。以下命令在 **Windows 或 Linux 客户端**的终端执行，替换账号和 IP：

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 mac-user@192.168.21.34
```

保持 SSH 窗口运行，在该客户端浏览器打开 `http://127.0.0.1:8765/`，重新登录并允许麦克风。客户端端口被占用时，把第一个 `8765` 改为 `18765`，浏览器也使用 `18765`。如果专门使用此入口并且无需局域网直连，可以让 Studio Voice 只监听部署 Mac 的 `127.0.0.1`。该模式应按第 2 节取消 `STUDIO_ORIGIN`，使应用按当前访问地址校验请求来源。

## 4. 配置局域网 HTTPS

使用 Caddy 为局域网 IP 签发证书并反向代理。客户端连接 Caddy 的 `8443`，Caddy 转发到 Mac 本机的 `127.0.0.1:8765`。此方式无需公网域名、VPN 或公网端口映射。

### 4.1 准备并校验 Caddy 配置

在 Mac 安装 Caddy，例如 `brew install caddy`。把以下示例保存为项目下的 `deploy/caddy/Caddyfile.lan`。其中的 IP 需要和浏览器实际访问的 IP 一致。

```caddyfile
{
    skip_install_trust
    auto_https disable_redirects
}

https://192.168.21.34:8443 {
    tls internal
    request_body {
        max_size 106MiB
    }
    reverse_proxy 127.0.0.1:8765
}
```

`tls internal` 使用 Caddy 的本地 CA。配置跳过自动安装信任证书，并关闭自动 HTTP 跳转监听。Caddy 的反向代理会处理 WebSocket 升级。参见 [Caddy TLS 配置](https://caddyserver.com/docs/caddyfile/directives/tls)、[全局选项](https://caddyserver.com/docs/caddyfile/options) 和 [反向代理文档](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)。

从项目根目录校验配置。本例将证书数据保存在项目的私有缓存目录，后续启动 Caddy 时沿用同一个目录：

```sh
cd /Users/sunan/AI_LLM/studio
umask 077
export XDG_DATA_HOME="$PWD/cache/caddy-data"
mkdir -p "$XDG_DATA_HOME"
caddy validate --config deploy/caddy/Caddyfile.lan --adapter caddyfile
```

### 4.2 切换 Studio Voice 后端

```sh
export STUDIO_HOST=127.0.0.1
export STUDIO_PORT=8765
export STUDIO_ORIGIN=https://192.168.21.34:8443
./scripts/restart.sh
curl -fsS http://127.0.0.1:8765/ready
```

`STUDIO_ORIGIN` 必须与浏览器入口的协议、主机和端口完全一致，且没有尾部斜杠。Studio Voice 用它来校验登录和 WebSocket 的来源，并设置 HTTPS 会话 Cookie。后端 HTTP 地址用于本机就绪检查，经浏览器登录和录音应使用 HTTPS 入口。每次启动和重启都要让相同的环境变量生效。

在已设置 `XDG_DATA_HOME` 的终端前台启动 Caddy：

```sh
caddy run --config deploy/caddy/Caddyfile.lan --adapter caddyfile
```

### 4.3 在客户端信任证书

Caddy 第一次启动并签发证书后，本例的根证书位于：

```text
cache/caddy-data/caddy/pki/authorities/local/root.crt
```

只通过可信方式向授权客户端分发 `root.crt`。CA 私钥留在部署 Mac 上，保留 Caddy 数据目录，以便后续重启继续使用同一 CA。证书目录规则见 [Caddy 存储约定](https://caddyserver.com/docs/conventions) 和 [本地 HTTPS 说明](https://caddyserver.com/docs/automatic-https)。

在客户端按系统或浏览器的证书管理流程，将根证书加入受信任根 CA。Windows 通常使用「受信任的根证书颁发机构」，macOS 可使用钥匙串，Linux 需按发行版及浏览器的信任库导入。手机要确认系统确实信任该根证书，iPhone 在手动安装后还需检查根证书的完全信任开关。若设备受管理策略限制，应由管理员分发证书。参见 [Caddy 客户端信任说明](https://caddyserver.com/docs/running)。

## 5. 验收与回退

在部署 Mac 使用指定 CA 发起实际 TLS 校验：

```sh
curl -fsS --cacert cache/caddy-data/caddy/pki/authorities/local/root.crt \
  https://192.168.21.34:8443/ready
```

随后从实际客户端依次验收：

1. 打开 `https://192.168.21.34:8443/`，确认浏览器无证书告警，然后登录。
2. 测试文件上传和 TTS 播放，再在「实时对话」里点「开始麦克风」，授予权限并查看字幕。
3. 在浏览器开发者工具确认 WebSocket 使用 `wss://` 且握手成功。对话语音回复还取决于 LLM 是否已配置且可用。
4. 从其他设备确认 `http://192.168.21.34:8765/` 无法直连。此时客户端应该统一走 HTTPS 入口。

证书告警时，优先检查客户端是否信任正确的 CA，访问 IP 是否与证书相符。登录出现 `403` 或 WebSocket 握手失败时，核对 `STUDIO_ORIGIN` 与实际进入的地址。连接超时时先检查 `8443` 的监听和防火墙。验收 TLS 时不要用 `curl -k` 跳过校验。

回退时，前台 Caddy 用 Ctrl-C 停止，再按第 2 节取消 `STUDIO_ORIGIN` 并重启 HTTP 入口。回退到 HTTP 后需要重新登录，其他局域网设备可继续上传文件，麦克风可改用本机地址或 SSH 转发。

## 6. 并行保留 HTTP 和 HTTPS

使用项目自带脚本时，一个 Studio Voice 进程同时服务两种入口。HTTP 使用 8765；Caddy 在 8443 提供 HTTPS/WSS，并转发到同一个后端。

在证书签发机上执行：

```sh
./scripts/generate_certs.sh mac DNS:localhost IP:127.0.0.1 IP:192.168.0.190
./scripts/generate_certs.sh linux IP:192.168.0.98
```

按实际地址替换 IP。脚本保留项目的 CA 并拒绝覆盖同名证书。续签时可用新名称签发，再修改配置引用。把对应服务器证书、对应服务器私钥和 `certs/ca.crt` 传到目标服务器。**`certs/ca.key` 只留在签发机**，客户端只需要公开的 `ca.crt`。整个 `certs/` 目录由 Git 忽略。

将 `config/https.env.example` 复制为 `config/https.env`，填写本机证书路径、HTTPS 监听地址和检验地址。若 8443 已被其他服务占用，可选一个空闲端口。Linux 服务器也可以只绑定专用局域网 IP，继续保留同端口的本机监听服务。Caddy 可以通过系统包安装，或把已校验的可执行文件放到 `cache/tools/caddy`。

双入口模式不需要固定单一 `STUDIO_ORIGIN`，后端根据请求实际的协议和 Host 校验来源。保留 HTTP 监听，启动后端，再启动 HTTPS：

```sh
unset STUDIO_ORIGIN
./scripts/start.sh
./scripts/https.sh start
./scripts/status.sh
./scripts/https.sh status
```

停止 HTTPS 可执行 `./scripts/https.sh stop`，HTTP 仍由原服务脚本管理。HTTPS 和 HTTP 使用各自的浏览器登录 Cookie。需要使用远程麦克风时，将 `certs/ca.crt` 加入设备的受信任根证书，打开实际的 HTTPS 地址重新登录，再点击「开始麦克风」并授权。链路可用以下命令验收：

```sh
curl -fsS http://192.168.0.98:8765/ready
curl -fsS --cacert certs/ca.crt https://192.168.0.98:8443/ready
```
