# DeskBeam

用手机或平板的浏览器控制 Windows 桌面。只想移动鼠标、翻页或输入文字时，可以关闭画面，减少流量。需要看桌面时，再打开实时视频。

| 模式 | 用法 |
| --- | --- |
| **REMOTE** | 把手机当触控板，使用鼠标键、滚轮、快捷键和文字输入。 |
| **SCREEN** | 查看实时桌面，双指缩放画面，在画面上操作。 |
| **GYRO** | 利用手机陀螺仪移动光标。进入后可按需开启 VIDEO 或 GAME。 |

点击顶部的 **REMOTE / SCREEN** 切换画面。点击 **LIVE** 打开操作面板，可进入 GYRO、切换主题、调整分辨率和帧率，或退出登录。

## 快速开始

被控电脑需要 Windows 图形桌面、Python 和 Git。建议使用 Python 3.12。控制端无需安装应用，观看视频需要浏览器支持 WebRTC 和 H.264。

**首次启动前请设置口令。** 示例配置里的 `token` 为空，留空运行会关闭登录认证，能连接服务的人就能操作电脑。

在被控电脑上打开 PowerShell，执行以下命令。已有 `config.json` 时请保留原文件。

```powershell
git clone https://github.com/anzye2016/deskbeam.git
cd deskbeam
Copy-Item config.example.json config.json
notepad config.json
```

1. 把 `token` 改成独立的随机长口令，保存配置。可用 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成。
2. 确认所选端口（默认 `8770`）没有被其他应用占用。启动脚本会尝试结束占用该端口的进程。
3. 运行 `.\start.bat`，按提示授予管理员权限。脚本会建立虚拟环境、安装依赖、生成自签名证书并配置入站防火墙规则。
4. 在同一局域网的手机上打开 `https://<电脑的局域网 IPv4 地址>:8770/`，核对证书后输入口令。可在电脑上用 `ipconfig` 查看地址。

启动脚本创建的规则可能允许所有网络配置文件的入站连接。请将防火墙规则限制在可信网络或设备范围内，避免直接暴露到公网。需要远程访问时，可使用 Tailscale 等私有组网工具。

## 视频和网络

DeskBeam 通过 FFmpeg 的 `ddagrab` 采集桌面，依次尝试 NVIDIA NVENC、AMD AMF、Intel QSV 和软件编码 libx264。没有本地 FFmpeg 时，服务会尝试从配置的 `ffmpeg_url` 下载。离线部署可提前把支持上述功能的 Windows 构建放到 `ffmpeg\ffmpeg.exe`。

- 网页、控制和信令走 HTTPS / WebSocket。H.264 视频通过 WebRTC 的 RTP/UDP 传输，支持丢包重传和自动码率调整。
- 仅转发网页端口可能只能遥控，无法观看视频。两端还需要能通过 ICE 建立媒体连接，防火墙须允许可信来源访问服务进程的 UDP 临时端口。
- 当前版本仅支持 Windows 被控端。没有 TCP 视频回退、系统声音回传或语音识别。

## 常用配置

修改 [config.json 示例](config.example.json) 中对应的字段时，请编辑本地 `config.json` 并重启服务。不要公开配置、口令和证书私钥。

| 字段 | 作用 |
| --- | --- |
| `port`、`lan_access` | 网页端口、是否允许局域网直接访问。关闭 LAN 前请确认有其他可用入口。 |
| `token`、`totp_secret` | 登录口令和可选的 TOTP 动态码密钥。先设置口令，再启用动态码。 |
| `lan_width`、`lan_height`、`wan_width`、`wan_height` | 分别设置局域网、其他网络的画面尺寸。宽高均为 0 时使用原始尺寸。 |
| `max_fps`、`max_fps_lan` | 两种网络的目标帧率，示例均为 30。 |
| `maxrate`、`maxrate_lan` | 编码码率上限，示例分别为 3M 和 20M。 |
| `rtp_mtu`、`rtp_pacer_mbps` | H.264 分包载荷上限和发送节拍控制。示例为 1100 字节，节拍控制默认关闭。 |
| `ice_servers` | 可选的 STUN/TURN 服务，直连环境可保留空列表。 |

### 可选的 ESP USB 键鼠

配合 [esp-macro](https://github.com/anzye2016/esp-macro) 可用 ESP32-S3 发送 USB 键鼠输入。配置 `esp_relay_url`，按需填写 `esp_token` 和 `esp_device`。仅向可信设备开放访问，登录后的浏览器会收到 ESP 连接参数。

## 常见问题

- **能登录但没有画面**：确认 FFmpeg 已就绪、被控电脑有活动显示输出，检查浏览器 H.264 支持和 UDP 连通性。锁屏或 UAC 安全桌面期间，桌面采集可能暂停。
- **画面卡顿**：先降低帧率或分辨率，再检查上传带宽和丢包。在 LIVE 面板查看实际编码器，确认是否回退到软件编码。
- **点 Shutdown 后服务又启动了**：若通过 `deskbeam-daemon.ps1` 常驻运行，守护进程会自动拉起服务。需要持续停机时，请先停止对应的守护任务。

## 许可证

[MIT](LICENSE)
