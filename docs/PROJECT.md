# 项目文档 · manga18 更新抓取 + 图片汉化

> 记录：目标、已完成工作、架构、网页版规划、待办与决策。
> 更新方式：每次有功能变动或新决策时补充对应小节。

---

## 1. 目标

对 manga18.me 上关注的漫画做每日更新抓取：

1. 每天检查一次章节更新情况；
2. 发现新章节后，下载条漫图片；
3. 用 `image-hanhua` 项目（本机 OCR + AI 翻译）把图内文字翻译成简体中文并画回图片；
4. 翻译好的图文下载到本地文件夹（`output/`）供查看；
5. 提供本地网页端：展示多漫画更新情况、添加/移除漫画追踪、沉浸式条漫阅读器与就地翻译。

---

## 2. 已完成工作

### 2.1 调研（2026-12-06）

**manga18.me 页面结构**

| 页面 | 结构 | 解析方式 |
|---|---|---|
| 漫画详情页 `/manga/<slug>` | `<ul class="row-content-chapter">` 内 `<li>`：`<a class="chapter-name" href="/manga/<slug>/chapter-N">` + `<span class="chapter-time">` 日期 | 正则 `CHAPTER_RE` |
| 章节页 `/manga/<slug>/chapter-N` | 图片明文 `<img ... src='https://img-r*.manga18.me/chapters/...jpg'>`，每章约 15 张 | 正则 `IMG_RE` |
| 图片 | 720×7990 竖长条图（每章 15 张，约 21 MB/章） | — |

**image-hanhua 项目**（`/Users/fhun/Desktop/myfile/image-hanhua`）

- 本机服务 `service/server.py`，监听 `127.0.0.1:17863`，配对码在 `runtime/pairing-token.txt`。
- `POST /jobs`：图片 base64 → `{width, height, boxes:[{x,y,width,height,line_height,original,translation,source}]}`，坐标归一化 0..1；`ocrOnly: true` 只识别不翻译。
- `POST /ai/jobs`：`{blocks:[{id,text}], context:{title,text,previous}}` → `{translations:[{id,text}], failures:[...]}`，走配置的 OpenAI 兼容接口（当前 DeepSeek）。
- `GET /jobs/<id>` 轮询任务状态；`GET /health` 健康检查。
- Mac 后端：Vision OCR（`runtime/ocr`，swiftc 编译）；离线模型 en-zh（Argos）+ ko-zh（M2M100）。
- 服务会把图片 thumbnail 到 2400px 以内 → **长条图必须切片后再送 OCR**。

### 2.2 安装与配置（2026-12-06）

- 运行 `image-hanhua/mac/安装.command`：venv（Python 3.12）+ ctranslate2/sentencepiece/Pillow + en-zh 模型（67 MB）+ ko-zh 模型（467 MB）+ 编译 `runtime/ocr`。
- 启动服务：`image-hanhua/runtime/venv/bin/python service/server.py`（后台，日志 `manga18/service.log`）。
- AI 翻译配置：用户在 http://127.0.0.1:17863/ai-settings 填入 DeepSeek（`api.deepseek.com/chat/completions`，模型 `deepseek-flash`，密钥已存 `image-hanhua/runtime/ai-config.json`）。

### 2.3 主工具 `manga18_tool.py`（含图片汉化 v2 排版引擎）

命令：

| 命令 | 行为 |
|---|---|
| `run` | 增量抓取：章节号 > state 里最大章节号的章节才处理；state 为空时首次只抓最新 1 章（支持 `--manga <slug>` 指定单部） |
| `run --all` | 重抓全部章节（已完成的跳过，除非 `--force`） |
| `run --chapter 133` | 只处理指定章节（章节名或 chapter-N 匹配） |
| `retry` | 重试全部失败章节（支持 `--manga <slug>`） |
| `list` | 列章节更新情况 + 本地状态标记（✓ 已翻译 / ✗ 失败 / · 未处理） |
| `status` | 汇总：已翻译/失败章节数、最近失败原因 |

流水线（`run_chapter`）：

```
fetch_chapters()  解析详情页章节列表（name + date + url）
fetch_page_images()  解析章节页图片 URL（去重，上限 maxPagesPerChapter=80）
process_page()  下载长条图（并缓存原图至 output/<slug>/.orig/<Chapter_N>/page-NN.jpg，重翻免重下）
              → slice_image() 按 1000px 窗口切片（重叠 140px，近正方形避免短气泡 OCR 失真）
              → 每片 POST /jobs（ocrOnly）→ 坐标按切片偏移还原，line_height 按切片比例缩放
              → dedupe_slice_boxes() 跨切片重叠 NMS 去重（优先保留远离切缝的框）
              → detect_bubble_region() 气泡连通域分析：区分封闭白气泡 / 开口白气泡 / 淡色框 / 非气泡画面
              → 过滤衣服印花、背景招牌、烟盒、彩色贴字等非气泡文字
              → merge_bubble_boxes() 同封闭气泡合并（IoU ≥ 0.72）与同类型对齐合并（不跨黑框线）
translate_pages()  全部气泡汇总 → POST /ai/jobs（DeepSeek 漫画口语化系统提示词，12 框/批）
draw_translations()  气泡内像素级精准擦除（封闭气泡 3px 内缩 + free_y 避让 Q 版人物；
              开口/破框气泡仅擦除孤立深色文字笔画 lum<175，保留气泡弧线与背景）
              → 基于气泡宽高动态拟合字号 + wrap_balanced 均衡换行（防行首孤标点）
              → Heiti SC Medium / Hiragino Sans GB W6 居中渲染
保存  output/<slug>/<Chapter_N>/page-NN.jpg（quality=90）
```

### 2.6 图片汉化质量迭代与西班牙语支持（2026-12-07）

- **配套 `image-hanhua`（v0.4.1）升级**：
  - `mac/ocr.swift` 加入 `"es-ES"` 语言并重编译 `runtime/ocr`，原生识别 `¿/¡/ñ/á/é/í/ó/ú` 等西语字符。
  - `service/server.py` 扩展拉丁字符正则与单字母西语连接词（`Y`/`O`）；利用已有 M2M100 模型开启离线 `es→zh` 直译（`/health` 返回 `sources: ["en", "ko", "es"]`）；放宽斜体/居中多行合并阈值；保留低置信度阈值至 `0.25` 供客户端结合气泡区域判断。
  - `service/ai.py` 强化漫画汉化口语化系统提示词，针对西语/韩语短叹词气泡优化自然度。
- **典型问题修复与验证（Chapter 133）**：
  - 修复短气泡漏翻（`¿QUÉ...?` → `什么……？`、`AÑO...!!` → `三年级..！！`）。
  - 修复跨切片重叠导致的重复叠加渲染与同气泡内字号忽大忽小。
  - 修复矩形白底破坏椭圆形气泡边框及误擦除背景/Q 版人物问题；保留 T 恤印花与背景招牌不乱翻。
  - 新增原图缓存（`.orig/`）与阅读器 `译文 / 原图` 一键原地切换（快捷键 `O`）。

状态记录 `state.json`：

```json
{
  "manga": "https://manga18.me/manga/wireless-onahole-raw",
  "chapters": {
    "chapter-133": {
      "status": "done", "name": "Chapter 133", "date": "04 Dec 2026",
      "url": "...", "pages": 15, "boxes": 380,
      "output": "output/wireless-onahole-raw/Chapter_133",
      "finishedAt": "2026-12-06 22:47:16"
    }
  }
}
```

### 2.4 验证结果（2026-12-06）

- **Chapter 133**：15 页、380 框全部翻译成功，输出 `output/wireless-onahole-raw/Chapter_133/`。
- **Chapter 132**：15 页完成，输出 `output/wireless-onahole-raw/Chapter_132/`。
- 译文抽查可读：如第 133 章第 3 页「细一点的，那种 / 看起来好看的，懂吗？」。
- 渲染验证：译文框中心像素为白底、暗像素 2777（文字笔画），CLI OCR 复读识别出「测试翻译文本」conf=1.00。
- 增量逻辑验证：state 记录 chapter-133 后 `run` 输出「没有新章节」。
- 修复：`state.json` 的 `manga` 字段空串问题（`setdefault` 不覆盖已存在键 → 改为直接赋值）。

### 2.5 其他文件

- `config.json` / `config.example.json`：漫画地址、服务地址、配对码（默认自动读 pairing-token.txt）、切片参数。
- `daily-run.command`：确保服务在跑（没有则拉起并等就绪）→ `run`，日志追加到 `run.log`。
- `README.md`：使用说明。

---

## 3. 架构总览

```
┌────────────────────────── manga18/ ──────────────────────────┐
│ manga18_tool.py ──▶ image-hanhua 服务 (127.0.0.1:17863)       │
│   抓取/切片/合成     ├─ Vision OCR（runtime/ocr）              │
│   state.json        ├─ /jobs  /ai/jobs  /health              │
│   output/           └─ DeepSeek AI 翻译（ai-config.json）     │
│ daily-run.command ──▶ 每日触发入口（launchd / DSH 定时）       │
└──────────────────────────────────────────────────────────────┘
```

关键设计决策：

| 决策 | 理由 |
|---|---|
| 复用 image-hanhua 服务而非自带翻译栈 | 用户指定；服务已含 OCR + 离线/AI 翻译 + 缓存 |
| 长条图切片 1000px / 重叠 140px | 720×1000 近正方形切片避免 Apple Vision 内部缩放导致短气泡（如 `¿QUÉ...?`）失真；140px 重叠配合 NMS 去重防断字防重影 |
| 增量按「章节号 > 已记录最大章节号」 | 避免 state 落后时把全部历史章节当新章节（曾因此误跑 132 章） |
| 首次运行只抓最新 1 章 | 控制首次时长（用户选择） |
| AI 翻译优先 + 西/英/韩离线兜底 | 默认 DeepSeek 漫画口语化翻译，同时 `image-hanhua` 已支持西/英/韩离线模型 |

---

## 4. 网页版实现（已完成）

> 视觉与交互规范见 [DESIGN.md](../DESIGN.md)（Zinc 中性灰 + Blue 主色、`rounded-md`、亮/暗切换 + 独立暗底阅读器，零构建单文件实现）。

### 4.1 后端改造（`manga18_tool.py` 多漫画支持）

- `config.json` 支持 `mangaList: [url, ...]`（兼容旧 `manga` 字段）。
- `state.json` 升级为 v2 格式：`{"version": 2, "manga": {<slug>: {...}}}`，启动时自动无损迁移 v1，并缓存章节目录与元数据，支持线程安全原子写入。
- 新增 `validate_manga_url`（严格限定 `manga18.me/manga/<slug>`）、`fetch_manga_meta`（解析标题、封面、章节列表）、`run_chapter(..., progress_cb=...)` 实时进度回调、`retry` 重试失败命令。

### 4.2 本地网页服务（`webapp.py` + `start-web.command`）

- 纯 Python 标准库 `ThreadingHTTPServer`，默认监听 `0.0.0.0:17864`（支持同一 Wi-Fi 下手机访问；可通过 `--local-only` 或 `config.json` 中 `"lanAccess": false` 限制仅 `127.0.0.1`）。启动时自动探测并打印本机局域网 IPv4（自动过滤 `198.18.0.0/15` 代理虚拟网卡）、`.local` Bonjour 主机名，以及 Tailscale 异地组网 IP（`100.64.0.0/10`），前端抽屉提供一键复制。`image-hanhua` 翻译后端仍严格仅监听 `127.0.0.1:17863`。
- **可选远程访问口令保护**：通过 `--pin <口令>`、环境变量 `MANGA18_WEB_PIN` 或 `config.json` 的 `"webPin"` 开启。本机直连 `127.0.0.1` 自动免密；局域网、Tailscale 或经由 Cloudflare Tunnel / ngrok 转发（带 `X-Forwarded-For` / `CF-Connecting-IP`）的请求必须验证口令后签发 `HttpOnly; SameSite=Lax` Cookie 才可访问。
- 内置串行异步翻译队列 `JobManager`（按 `(slug, chapterKey)` 去重，支持大批量入队不丢任务、取消排队中任务，汇报抓取/OCR/AI 翻译/合成实时进度）。
- 已实现接口：

| 接口 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 托管 `web/index.html` 单页应用 |
| `/api/auth/status` | GET | 查询是否启用远程访问口令及当前登录状态 |
| `/api/auth/login` / `logout` | POST | 口令登录（签发 `HttpOnly` 会话 Cookie）/ 退出 |
| `/api/health` | GET | 汇总 `image-hanhua` 服务状态、运行/排队任务、局域网/Tailscale 地址与口令状态 |
| `/api/manga` | GET | 追踪列表 + 每漫画更新情况、状态与统计 |
| `/api/updates` | GET | 最近更新数据：各漫最新一话列表（`byManga`）+ 全局近期章节时间流（`feed`，按日期倒序） |
| `/api/manga` | POST | 添加漫画（严格校验 `manga18.me/manga/<slug>` 并抓详情页验证） |
| `/api/manga/<slug>` | DELETE | 移除追踪（保留 `output/` 图片） |
| `/api/manga/restore` | POST | 恢复追踪（配合 Toast 撤销） |
| `/api/manga/check` | POST | 检查全部或指定漫画的章节更新 |
| `/api/manga/<slug>/chapters` | GET | 章节列表 + 本地状态（支持 `?refresh=1` 拉取远端） |
| `/api/manga/<slug>/chapters/<key>/pages` | GET | 章节阅读页数据、译文/原图地址（`origUrl`/`hasOrig`）与上/下一话导航 |
| `/api/manga/<slug>/translate-all` | POST | 单本漫画一键批量翻译（支持 `scope: pending/all`、`limit`、`order: newest/oldest`） |
| `/api/manga/<slug>/retry-failed` | POST | 批量重试该漫画全部失败章节 |
| `/api/chapters/<slug>/<key>` | POST | 触发异步翻译/重翻（支持 `force`） |
| `/api/jobs` / `/api/jobs/<id>` | GET | 翻译任务队列与实时进度 |
| `/api/jobs/cancel` | POST | 取消排队中的任务（按 `slug`、`jobId` 或全部，不打断正在翻译的当前话） |
| `/api/storage` | GET | 统计 `output/` 译文与 `.orig/` 原图磁盘占用及压缩配置 |
| `/api/settings` | POST | 保存 `keepOriginal`、`outputFormat`（`webp`/`jpeg`）、`outputQuality` 配置 |
| `/api/storage/clear-orig` | POST | 一键清理全部或指定漫画的 `.orig/` 原图缓存 |
| `/api/storage/delete-chapters` | POST | 删除指定章节的本地图片与原图缓存并重置为待翻译状态 |
| `/api/cover/<slug>` | GET | 封面图（本地缓存或优先取 `page-02` 避开原站首页横幅水印） |
| `/view/<slug>/<chapter>/<file>` | GET | 译文静态图片服务（严格校验 `is_relative_to(OUTPUT_ROOT)`） |
| `/view-orig/<slug>/<chapter>/<file>` | GET | 原图静态图片服务（用于阅读器译文/原图即时对照） |

### 4.3 前端页面（`web/index.html` 单文件 SPA）

1. **书架（Dashboard）**：2:3 竖版漫画海报网格（手机 375px 双列、安全区适配）、真实封面/兜底封面、最新话与日期、中性描边+圆点状态徽标、卡片 `···` 菜单内支持一键翻最新 5 话 / 全部未翻、「添加漫画」弹窗、「检查更新」主操作、顶部总体状态汇总与服务/任务/手机访问抽屉、移除追踪支持 Toast 一键撤销。
2. **漫画详情（Detail）**：紧凑头部信息 + 主阅读/翻译按钮、**一键翻译**（≤5 话直接一键入队，>5 话下拉可选最新 5 话 / 最新 10 话 / 全部未翻最新优先 / 从最早起）与**取消排队**按钮、状态筛选标签（全部/已翻译/待翻译/失败）+ 搜索与倒序/正序切换、两行式 `divide-y` 章节列表、行内实时进度条与失败重试。
3. **条漫阅读器（Webtoon Reader）**：独立深黑沉浸底色、无缝/留白竖条滚动、自动收起顶部导航条（目录返回、自定义章节选择器、上/下一话、页码追踪、**译文 / 原图即时切换**、4 档宽度调节）、键盘快捷键（`←`/`→`、`F`、`O`、`Esc`）、未翻译章节「就地翻译此章」与完成后自动切入阅读。
4. **远程访问口令门禁**：当服务端开启 `webPin` / `--pin` 时，非本机访问自动弹出极简口令解锁层，验证后无缝恢复当前路由。

---

## 5. 待办与开放问题

| 项 | 状态 | 说明 |
|---|---|---|
| 每日自动触发 | 未做 | 用户选了「先手动」；后续可加 launchd plist 定时任务 |
| 多漫画追踪 | 已完成 | `config.json` `mangaList` + `state.json` v2 自动迁移 |
| 网页前端与局域网手机访问 | 已完成 | `webapp.py --lan` (`0.0.0.0:17864`) + `web/index.html` + `start-web.command` |
| 图片汉化质量与西语支持 | 已完成 | 西语 OCR/离线/AI 翻译、气泡连通域精准擦除、自适应字号与非气泡过滤 |
| 原图缓存与阅读器译文/原图对照 | 已完成 | `.orig/` 本地缓存 + 阅读器一键切换（快捷键 `O`） |
| 单本漫画一键批量翻译与取消排队 | 已完成 | `POST /api/manga/<slug>/translate-all` + `POST /api/jobs/cancel` + 详情页/书架入口 |
| 跨局域网（异地）iPhone 访问 | 已完成支持 | 自动探测 Tailscale IP + 可选 `webPin`/`--pin` 远程访问口令保护（适配 Tailscale / Cloudflare Tunnel） |
| GitHub 仓库托管 | 已完成 | 推送至 `https://github.com/Rearpoem/managa18-transformer`（`.gitignore` 排除本地配置与图片） |
| 章节页改版适配 | 风险 | 图片 URL 正则 `IMG_RE` 依赖 `img-*.manga18.me` 域名与 `data-src/src` 属性 |

---

## 6. 运行环境速查

| 项 | 值 |
|---|---|
| 工作区 | `/Users/fhun/Desktop/myfile/manga18` |
| Python | `image-hanhua/runtime/venv/bin/python`（3.12） |
| image-hanhua 服务 | `http://127.0.0.1:17863`，配对码 `image-hanhua/runtime/pairing-token.txt` |
| AI 翻译 | DeepSeek，配置在 `image-hanhua/runtime/ai-config.json` |
| 服务日志 | `manga18/service.log`；运行日志 `manga18/run.log` |
| 输出 | `manga18/output/<slug>/<Chapter_N>/page-NN.jpg` |