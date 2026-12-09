# 架构

> 最后回写：2026-12-08 ｜ 对应 commit：c61d8e0
> 当前态文档。**代码改了，这里就要改。** 想记"为什么这么选"，写 ADR，不要写在这。
> 本文的 `##` 标题被 `CLAUDE.md` / 路由表按名引用，**不要改标题**。

## 模块地图

| 模块 | 职责 | 代码位置 | 依赖谁 | 谁依赖它 |
|---|---|---|---|---|
| 抓取与排版引擎 | 抓取 `manga18.me`、长条图切片、气泡连通域识别与文字擦除、自适应排版、WebP/JPEG 落盘、v2 状态管理、CLI | `manga18_tool.py` | 本机 `image-hanhua`（17863）、Pillow | `webapp.py`、`daily-run.command` |
| 本地网页服务 | REST API、串行异步任务队列 `JobManager`、静态图安全托管、局域网/Tailscale 探测、存储统计清理、可选口令鉴权 | `webapp.py` | `manga18_tool.py`、Python 标准库 | `web/index.html`、`start-web.command` |
| 单文件前端 SPA | 书架、最近更新、漫画详情、条漫阅读器、任务/存储抽屉、口令门禁（零构建） | `web/index.html` | `webapp.py` REST API | 浏览器（Mac / iPhone / Windows） |
| 外部翻译服务（伴生） | Vision OCR（英/韩/西）、离线模型与 DeepSeek 漫画口语化 AI 翻译 | `/Users/fhun/Desktop/myfile/image-hanhua` | macOS Vision、DeepSeek API | `manga18_tool.py` |

## 主流程

```text
[浏览器 / 手机] ──HTTP(17864)──▶ webapp.py (鉴权 → 路由)
                                    ├─ 读视图 (/api/manga, /api/updates, /api/storage, /view/*)
                                    │    └─ 读 config.json / state.json / output/
                                    └─ 写任务 (/api/chapters/*, /translate-all, /retry-failed)
                                         └─ JobManager 串行队列 ──▶ manga18_tool.run_chapter()
                                              1. 抓取章节图（可选缓存 .orig/）
                                              2. 720×1000 切片(重叠140) → POST 127.0.0.1:17863/jobs (ocrOnly)
                                              3. 跨片 NMS 去重 → 气泡连通域分析 → 过滤非气泡噪点 → 合并同行
                                              4. 汇总气泡 → POST 127.0.0.1:17863/ai/jobs (DeepSeek)
                                              5. 封闭气泡3px内缩擦除 / 开口气泡孤立笔画擦除 → 自适应字号回填
                                              6. WebP/JPEG 落盘 output/<slug>/<Chapter_N>/ → 原子写 state.json
```

## 关键约束

- **单向分层**：`web/index.html` 只调 `webapp.py`；`webapp.py` 复用 `manga18_tool.py` 逻辑，不直接调用 `image-hanhua` 的 OCR/AI 细节（仅调 `tool.service_health`）。
- **任务串行与幂等键**：`JobManager` 单工作线程串行执行，按 `(slug, chapterKey)` 去重防止同章重复并发写盘；取消排队只作用于 `queued`，绝不强杀 `running`。
- **路径与网络隔离**：静态文件与目录删除必须 `resolve().is_relative_to(OUTPUT_ROOT)`；添加漫画必须 `validate_manga_url()` 限定 `manga18.me/manga/<slug>`；`image-hanhua` 永不绑定非 `127.0.0.1` 地址。
- **状态原子落盘**：`config.json` 与 `state.json` 写入必须走 `_atomic_write_json`（临时文件 + `os.replace`）并持有 `CONFIG_LOCK` / `STATE_LOCK`。
- **口令免密边界**：`_is_direct_local_request()` 仅放行回环来源且**无任何代理头**（`X-Forwarded-For` / `CF-Connecting-IP` / `Forwarded` / `X-Real-IP`）且 `Host` 为回环的请求，防止公网隧道绕过。

## 数据与契约

| 实体 / 接口 | 存哪 | 谁写 | 谁读 | 契约位置（代码内） |
|---|---|---|---|---|
| 运行配置 `config.json` | 仓库根（gitignored） | `manga18_tool.save_config`（由 `webapp.py` 触发） | `manga18_tool.py`、`webapp.py` | `config.example.json`、`manga18_tool.py` `DEFAULT_CONFIG` |
| 章节与目录缓存 `state.json` (v2) | 仓库根（gitignored） | `manga18_tool.py`（`_record_chapter` / `update_manga_cache`）、`webapp.py`（删除章节时） | `manga18_tool.py`、`webapp.py` | `manga18_tool.py` `migrate_state_v1_to_v2` |
| 译文图 / 原图缓存 | `output/<slug>/<Chapter_N>/` 与 `.orig/` | `manga18_tool.run_chapter`；`webapp.py` 负责清理 | `webapp.py`（`/view/`、`/view-orig/`） | `manga18_tool.py` `discover_local_pages`、`webapp.py` `_handle_get_pages` |
| REST API（书架/更新/翻译/存储/鉴权） | 内存 + 文件系统 | `webapp.py` `Manga18Handler` | `web/index.html` | `webapp.py` `do_GET` / `do_POST` / `do_DELETE` |
| 前端设计 Token 与交互规范 | — | — | `web/index.html` | `docs/10-design/前端设计规范.md` |

## 已知的设计缺口

| 缺口 | 影响 | 类型 | 打算怎么办 |
|---|---|---|---|
| `manga18.me` 页面解析依赖正则（`CHAPTER_RE` / `IMG_RE`） | 上游改版时抓取或图片提取失效 | `[事实型]` | 撞上改版时再按新 HTML 调整正则 |
| 每日定时自动抓取未接 launchd | 需手动点击「检查更新」或跑 `daily-run.command` | `[价值型]` | 当前使用者选择先手动，需要时再补 plist |
| 译文图片按整页重编码、无页面级并发下载 | 单章耗时约 1–2 分钟（主要瓶颈在 OCR 与 AI） | `[涌现型]` | 实测速度可接受，暂不引入多线程复杂性 |
