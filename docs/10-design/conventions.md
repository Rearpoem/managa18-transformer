# 编码约定

> 最后回写：2026-12-08 ｜ 对应 commit：c61d8e0
> 当前态文档，**用到才建**。只收工具查不出来、写错会出事的仓库约定。
> 模块边界见 `10-design/architecture.md`「关键约束」；配置从哪来见 `00-context/environment.md`「配置来源」。
> 本文的 `##` 标题被 `CLAUDE.md` / 路由表按名引用，**不要改标题**。

**参照源**：无，基于本仓库现有实现提炼并按捕获规则积累。

## 基础设施接入

| 事项 | 标准写法 | 禁止 | 参考实现（代码位置） |
|---|---|---|---|
| 读写运行配置与状态 | 通过 `tool.load_config()` / `tool.save_config()` / `tool.load_state()` / `tool.save_state()`，底层走 `_atomic_write_json` + 锁 | 直接 `open("config.json", "w")` 或未加锁修改 `state.json` | `manga18_tool.py`（`_atomic_write_json`、`load_state`） |
| 调用 `image-hanhua` 服务 | 通过 `tool.service_post()` / `tool.wait_job()` / `tool.service_health()`，自动附带 `pairing-token.txt` | 手写裸请求跳过配对码或把 `17863` 地址硬编码进前端 | `manga18_tool.py`（`service_post`、`service_health`） |
| 托管或删除本地图片 | 拼出目标 `Path.resolve()` 后必须校验 `is_relative_to(OUTPUT_ROOT)`，原图匹配按文件名 stem（兼容 `.webp` 与 `.jpg`） | 直接拼接用户路径读写磁盘、或假设译文与 `.orig` 扩展名相同 | `webapp.py`（`_handle_view_file`、`_handle_get_pages`、`_handle_delete_chapters`） |
| 保存译文图片 | 读 `outputFormat`/`outputQuality`，WebP 需先判 `width <= 16383 and height <= 16383`（超限回退 JPEG），保存后清理同页旧扩展名文件 | 无条件写死 `.jpg` 或未检查 WebP 尺寸上限导致超大长图保存抛错 | `manga18_tool.py`（`run_chapter` 渲染循环） |
| 局域网 / 远程 IP 探测 | `detect_lan_hosts()` 过滤 `198.18.0.0/15`（代理 TUN）与 `100.64.0.0/10`（Tailscale）；Tailscale 地址走 `detect_remote_hosts()` | 把 Clash 假 IP `198.18.0.1` 当局域网地址展示给手机 | `webapp.py`（`detect_lan_hosts`、`detect_remote_hosts`） |

## 通用写法

| 事项 | 标准写法 | 禁止 | 参考实现（代码位置） |
|---|---|---|---|
| 前端开发与样式 | 全部写在 `web/index.html` 单文件内，用 `:root` / `[data-theme="dark"]` CSS 变量与内联 Lucide SVG，改动后验证桌面亮/暗与 375px 手机端 | 引入构建工具、第三方 CDN 脚本、Emoji 充当图标、或给 `.manga-card` 加 `overflow: hidden` 裁剪下拉菜单 | `web/index.html`、`docs/10-design/前端设计规范.md` |
| 章节与日期排序 | 章节序号走 `tool.chapter_sort_tuple()`，更新日期先经 `parse_chapter_date_iso()` 转 `YYYY-MM-DD` 再排 | 直接按英文日期字符串（如 `"04 Dec 2026"`）字典序排序 | `manga18_tool.py`（`chapter_sort_tuple`）、`webapp.py`（`parse_chapter_date_iso`） |
| 前端接口请求与鉴权 | 统一走 `api()` 包装，自动处理 `401 + authRequired` 弹出口令门禁并抛可读中文错误 | 散落裸 `fetch()` 绕过 401 口令拦截 | `web/index.html`（`api`、`renderAuthGate`） |
| 后台任务与队列清理 | 新任务经 `JOBS.enqueue()` 按 `(slug, chapterKey)` 去重；裁剪仅删已结束任务，不丢弃 `queued`/`running` | 无上限不清理或按总长度把正在排队的批量任务挤掉 | `webapp.py`（`JobManager`） |

## 这份文件怎么长

会话里 FHun 口头告诉 AI 一条**代码推不出来**的写法，会话结束前就落进这里（是"从哪来"的问题就写 `environment.md`）。
过滤噪音的判据只有一条：**能填出「禁止」那一列的才是约定**，填不出的只是一次回答，不登记。
