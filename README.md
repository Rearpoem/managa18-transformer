# manga18 漫画更新追踪 + 自动汉化阅读站

自动抓取 [manga18.me](https://manga18.me) 追踪漫画的新章节，调用本机 `image-hanhua` 服务完成 OCR（支持英语 / 韩语 / 西班牙语）与 AI 漫画口语化翻译，结合气泡区域识别与自适应排版将中文译文回填到原图，并提供零构建网页端与手机阅读体验。

## 主要功能

- **多漫画追踪与最近更新**：网页端添加/移除漫画（支持撤销），一键检查更新；内置「最近更新」页（`#/updates`），按更新时间倒序展示**各漫最新一话**与**近期章节时间流**，支持状态筛选、搜索与行内直达阅读/翻译。
- **单本漫画一键批量翻译**：支持一键翻译最新 5 / 10 话、全部未翻（最新优先或从第 1 话起顺序翻译），随时一键取消排队中的任务。
- **漫画气泡感知排版引擎**：
  - 720×1000 近正方形切片 + 跨切片 NMS 去重，避免长条图缩图失真与切缝重影；
  - 连通域气泡检测：封闭气泡精准 3px 内缩保护边框与内部画面，开口/破框气泡仅擦除孤立文字笔画；
  - 自动过滤衣物印花、背景招牌、彩色 Logo 等非气泡文字；
  - 基于气泡尺寸自适应字号与均衡换行（防行首孤标点）。
- **沉浸式条漫阅读器**：独立暗黑底色、无缝/留白切换、4 档栏宽、键盘快捷键（`←`/`→`、`F`、`O`、`Esc`）、**译文 / 原图即时切换**、未翻章节就地翻译。
- **本地存储与压缩管理**：默认 WebP 压缩（实测较 JPEG 90 省约 50% 空间，超大条图自动回退 JPEG），支持在网页抽屉实时切换 `keepOriginal` 原图缓存开关、WebP/JPEG 格式，以及一键清理原图缓存、单话或已读章节本地图片。
- **局域网与跨网（异地）手机访问**：默认开放同局域网访问（自动识别 Wi-Fi IP 与 `.local`），自动检测 Tailscale 异地组网 IP，支持可选远程访问口令保护（本机 `127.0.0.1` 免密）。

## 目录结构

| 文件 | 说明 |
|---|---|
| `manga18_tool.py` | 核心抓取、切片 OCR、气泡分析、AI 翻译与排版合成引擎（CLI + 供网页端调用） |
| `webapp.py` | 网页服务（纯 Python 标准库，默认监听 `0.0.0.0:17864`） |
| `web/index.html` | 单文件零构建前端 SPA（书架、漫画详情、沉浸条漫阅读器、口令门禁） |
| `start-web.command` | 一键启动本地网页端并在浏览器打开 |
| `daily-run.command` | 一键确保翻译服务运行并增量抓取翻译新章节 |
| `config.example.json` | 配置文件模板（首次使用复制为 `config.json`） |
| `docs/README.md` | 项目文档总导航（路由表、架构、运行手册、设计规范与进度） |
| `CLAUDE.md` / `AGENTS.md` | Agent 开发与文档维护规则入口 |

> 注：`config.json`、`state.json`、`output/`、`*.log` 已加入 `.gitignore`，不会提交到仓库。

## 前置条件

1. 本机已部署并启动 `image-hanhua` 服务（监听 `http://127.0.0.1:17863`），提供 Vision OCR、离线模型与 AI 翻译接口（`/ai-settings` 可配置 OpenAI 兼容接口如 DeepSeek）。
2. 复制配置模板并按需修改：
   ```zsh
   cp config.example.json config.json
   ```

## 快速使用

```zsh
PY=/Users/fhun/Desktop/myfile/image-hanhua/runtime/venv/bin/python

# 1. 启动网页端（支持同局域网与 Tailscale 手机访问）
./start-web.command
# 或命令行启动：
$PY webapp.py --lan

# 若开启公网隧道（如 Cloudflare Tunnel），建议加访问口令（本机 127.0.0.1 仍免密）：
$PY webapp.py --lan --pin 你的访问口令

# 若只需本机访问（不开放局域网）：
$PY webapp.py --local-only

# 2. CLI 工具常用命令
$PY manga18_tool.py list                   # 查看全部追踪漫画的章节状态
$PY manga18_tool.py run --chapter 133      # 仅翻译指定章节
$PY manga18_tool.py retry                  # 重试全部失败章节
$PY manga18_tool.py status                 # 查看本地已翻译/失败统计
```

## 手机跨局域网（异地）访问指南

当 Mac 在家、iPhone 在外（4G/5G 或其他 Wi-Fi）时，推荐以下两种方案：

### 方案 A：Tailscale 私有组网（最推荐，最安全稳定）

1. Mac 与 iPhone（App Store）分别安装 **Tailscale** 并登录同一个账号。
2. Mac 启动 `webapp.py --lan` 时会自动识别 Tailscale 私有地址（形如 `http://100.x.y.z:17864`），并在终端与网页右上角「服务与任务队列」抽屉中显示。
3. iPhone 无论在何处，打开 Tailscale 开关后在 Safari 访问该地址即可（全程 WireGuard 端到端加密，不暴露公网，个人版免费）。
4. 建议在 Mac 系统设置中保持不休眠（或执行 `caffeinate -i`），确保外出时 Mac 在线。

### 方案 B：Cloudflare Tunnel / ngrok（手机免装 App）

如果希望手机不装 VPN 客户端直接访问，务必先开启访问口令（防止他人访问并消耗 AI 翻译额度）：

```zsh
# 1. 开启带口令保护的网页服务
$PY webapp.py --lan --pin 你的强口令

# 2. 另开终端建立 HTTPS 临时公网隧道（二选一）
cloudflared tunnel --url http://127.0.0.1:17864
# 或使用 ngrok：
ngrok http 17864
```

用手机打开隧道输出的 `https://...` 链接，输入口令解锁后即可正常看漫与触发翻译（30 天免重复输入）。

## 项目文档

项目背景、运行环境、架构设计、前端规范与当前进度请从 [docs/README.md](docs/README.md) 导航进入。
