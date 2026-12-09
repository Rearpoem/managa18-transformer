# 环境与依赖

> 最后回写：2026-12-08 ｜ 对应 commit：c61d8e0
> 当前态文档。验收标准：**另一台干净机器照着这份文档能把项目跑起来。**
> 环境变了就改写，不追加历史。
> 本文的 `##` 标题被 `CLAUDE.md` / 路由表按名引用，**不要改标题**。

## 技术栈与版本

| 组件 | 版本 | 备注 |
|---|---|---|
| Python 运行时 | 3.12（复用 `image-hanhua/runtime/venv/bin/python`） | 含 Pillow（支持 WebP）、ctranslate2、sentencepiece；系统 Homebrew Python 3.14 无 Pillow |
| 网页后端 | Python 标准库 `ThreadingHTTPServer`（`webapp.py`） | 零第三方 Web 依赖，默认监听 `0.0.0.0:17864` |
| 网页前端 | 原生单文件 HTML/CSS/JS（`web/index.html`） | 零构建、无 Node/npm 依赖 |
| 翻译与 OCR 后端 | 本机 `image-hanhua` v0.4.1（`127.0.0.1:17863`） | macOS Vision OCR（`runtime/ocr` 支持 `en`/`ko`/`es-ES`）+ 离线 M2M100/Argos + DeepSeek AI |
| 字体（macOS） | `STHeiti Medium.ttc`（index 1）/ `Hiragino Sans GB.ttc`（index 2/0） | `PingFang.ttc` 在本机 Pillow `truetype` 加载失败，已规避 |
| 跨网私有组网 | Tailscale（macOS / iOS / Windows） | 私有网段 `100.64.0.0/10`，本机固定 IP `100.76.203.47` |

## 起项目

```zsh
PY=/Users/fhun/Desktop/myfile/image-hanhua/runtime/venv/bin/python

# 1. 首次准备配置（仓库不带 config.json）
cp config.example.json config.json

# 2. 确保本机 image-hanhua 服务在跑（监听 127.0.0.1:17863）
curl -s http://127.0.0.1:17863/health

# 3. 启动网页服务（支持局域网与 Tailscale 手机访问；或直接双击 ./start-web.command）
nohup $PY /Users/fhun/Desktop/myfile/manga18/webapp.py --lan > webapp.log 2>&1 < /dev/null &

# 4. 带远程口令启动（开启公网隧道如 Cloudflare Tunnel / ngrok 时必填）
$PY webapp.py --lan --pin 你的强口令

# 5. 基础语法检查与健康检查
$PY -m py_compile manga18_tool.py webapp.py
curl -s http://127.0.0.1:17864/api/health
```

## 配置来源

| 配置层 | 在哪 | 本地开发怎么拿到 |
|---|---|---|
| 项目运行配置（追踪列表、压缩格式、切片、口令开关） | 仓库根 `config.json`（gitignored） | 首次从 `config.example.json` 复制；网页端添加漫画/改压缩设置会自动原子回写 |
| 配置模板（字段默认值参考） | `config.example.json`（已入库） | **不要在这里找本机真实追踪列表或口令，它只是结构模板** |
| 章节与目录缓存状态 | 仓库根 `state.json`（v2 格式，gitignored） | 运行时自动生成并从 v1 无损迁移；**不要手工硬改，以免破坏并发锁一致性** |
| `image-hanhua` 配对码 | `/Users/fhun/Desktop/myfile/image-hanhua/runtime/pairing-token.txt` | `config.json` 中 `pairingToken` 留空时由 `manga18_tool.py` 自动读取 |
| AI 翻译模型与 API Key（DeepSeek） | `/Users/fhun/Desktop/myfile/image-hanhua/runtime/ai-config.json` | 在 Mac 本机浏览器打开 `http://127.0.0.1:17863/ai-settings` 配置；**不要在 manga18 仓库内找 AI Key** |
| 远程访问口令（可选） | 优先级：`--pin` > 环境变量 `MANGA18_WEB_PIN` > `config.json` `webPin` | 留空即关闭口令；仅在暴露公网隧道时需要配置 |

## 配置与密钥

| 配置项 | 用途 | 从哪拿 |
|---|---|---|
| `pairing-token.txt` | 调用本机 `image-hanhua` 接口的鉴权头 | 本机 `/Users/fhun/Desktop/myfile/image-hanhua/runtime/pairing-token.txt`（由 `image-hanhua` 首次启动自动生成） |
| DeepSeek API Key | `/ai/jobs` 漫画上下文翻译 | DeepSeek 控制台，填在 `http://127.0.0.1:17863/ai-settings`（落盘到 `image-hanhua/runtime/ai-config.json`） |
| `webPin` / `MANGA18_WEB_PIN` | 公网隧道场景下的网页远程访问口令 | 使用者自设，仅存本机 `config.json` 或启动命令 |

## 外部依赖

| 依赖 | 环境 / 地址 | 挂了会怎样 | 有没有降级方案 |
|---|---|---|---|
| `manga18.me` | `https://manga18.me` | 无法检查更新或下载未缓存的新章节 | 已翻译章节与 `.orig/` 缓存仍可离线阅读与本地重翻 |
| `image-hanhua` 本机服务 | `http://127.0.0.1:17863` | 无法执行新翻译/OCR（返回 503） | 书架、最近更新与已翻章节阅读完全不受影响 |
| DeepSeek AI API | `api.deepseek.com/chat/completions`（经 `image-hanhua` 调用） | `/ai/jobs` 报错，章节标 `failed` | `image-hanhua` 内置英/韩/西离线模型（仅 `ocrOnly=False` 路径） |
| Tailscale | 本机客户端 + 手机/Windows 客户端 | 异地无法直连 `100.76.203.47:17864` | 同 Wi-Fi 走局域网 IP / `.local`，或改用 Cloudflare Tunnel / ngrok + `--pin` |

## 本地开发的坑

- **系统 `python3` 没有 Pillow**：本机默认 `python3` 是 Homebrew 3.14，跑工具必须用 `/Users/fhun/Desktop/myfile/image-hanhua/runtime/venv/bin/python`。
- **Clash TUN 与 Tailscale 共存**：Mac / Windows 开 Clash TUN 时会生成 `198.18.0.1` 假 IP（`webapp.py` 已自动过滤不展示），必须在 Tailscale Preferences 取消勾选 **Use Tailscale DNS settings**（可同时取消 `Use Tailscale subnets`），否则与 Clash Fake-IP 抢 DNS。
- **iOS 单 VPN 通道限制**：iPhone 无法同时开启 Tailscale 与梯子；需无感共存时改用 `cloudflared` / `ngrok` + `--pin`。
- **后台运行脱离 PTY**：用 `nohup ... > webapp.log 2>&1 < /dev/null &` 启动，不要把 `webapp.py` 挂在临时交互终端 PTY 上，否则父终端退出后 `print` 写断管会导致服务卡死返回空响应。
- **重启 `image-hanhua`**：不要用模糊 `pkill -f`，直接 `lsof -ti :17863 | xargs kill` 再拉起，避免漏杀相对路径启动的旧进程。
- **macOS SSH 读桌面目录**：从 Windows SSH 进 Mac 访问 `~/Desktop/myfile/manga18` 时，需在 macOS **System Settings → General → Sharing → Remote Login → `ⓘ`** 打开 **Allow full disk access for remote users**。
