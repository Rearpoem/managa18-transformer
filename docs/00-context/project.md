# 项目概览

> 最后回写：2026-12-08 ｜ 对应 commit：c61d8e0
> 当前态文档。目标或边界变化时改写本文，不要在文末追加"更新记录"。
> 本文的 `##` 标题被 `CLAUDE.md` / 路由表按名引用，**不要改标题**。

## 这个项目解决什么问题

对 [manga18.me](https://manga18.me) 上追踪的多部条漫提供一站式本地更新追踪、自动图片汉化与跨设备阅读：自动解析章节更新，下载竖长条漫并复用本机 `image-hanhua` 服务完成 OCR（英/韩/西）与 AI 漫画口语化翻译，经气泡感知擦除与自适应字号排版后落盘，并通过本地网页端供 Mac、同局域网及 Tailscale 跨网设备（iPhone / Windows）随时看漫和触发批量翻译。

## 谁在用 / 谁受影响

- **使用者**：个人自用（Mac 本机浏览器、iPhone Safari/主屏幕 PWA、Windows 浏览器，经同 Wi-Fi 或 Tailscale 私有组网访问）。
- **外部依赖方**：本机配套翻译服务 `image-hanhua`（`/Users/fhun/Desktop/myfile/image-hanhua`，监听 `127.0.0.1:17863`）与上游站点 `manga18.me`。

## 边界

**做**：

- 多漫画追踪（添加/移除/撤销）、更新检查与「最近更新」聚合列表；
- 长条漫切片 OCR、气泡连通域识别与精准文字擦除、自适应字号与均衡换行排版、WebP/JPEG 压缩落盘；
- 串行后台翻译队列（单话翻译、单本漫画一键批量翻译、失败重试、取消排队）；
- 零构建单文件沉浸式条漫阅读器（译文/原图即时切换、栏宽与留白控制、未翻章节就地翻译）；
- 本地磁盘占用统计、保留原图开关、原图缓存及章节图片一键清理；
- 局域网与 Tailscale 异地访问、可选远程访问口令门禁。

**明确不做**（非目标）：

- 不自带 OCR / 翻译模型栈——统一复用本机 `image-hanhua` 服务；
- 不引入前端打包工具链（Node/Vite/npm）——保持 `web/index.html` 单文件零构建，改完刷新即生效；
- 不做多用户账号体系或公网多租户部署——仅面向单人自用，公网隧道场景通过单一可选 `webPin` 保护；
- 不将本机漫画图片（`output/`）、个人追踪列表（`config.json`）、本地状态（`state.json`）或任何密钥提交进 Git 仓库。

## 硬约束

> 本节前 ≤10 条镜像在项目根 `CLAUDE.md` 顶部的「硬约束（镜像）」，**改这里必须同步改那边**。

- `image-hanhua` 翻译服务严格仅监听 `127.0.0.1:17863`，绝不对外网或局域网暴露。
- 静态文件接口 `/view/` 与 `/view-orig/` 及存储清理操作必须通过 `Path.resolve().is_relative_to(OUTPUT_ROOT)` 严格防越界，绝不读写 `output/` 之外的文件。
- 添加漫画接口必须经 `validate_manga_url()` 严格校验为 `manga18.me/manga/<slug>`，防止 SSRF。
- `output/`、`config.json`、`state.json`、`*.log` 与任何 API Key / 配对码 / `webPin` 严禁进入 Git 提交。
- 运行 `manga18_tool.py` / `webapp.py` 必须使用 `image-hanhua/runtime/venv/bin/python`（Python 3.12 含 Pillow），禁止直接假设系统 `python3` 有依赖；CLI 调试必须加 `--manga <slug>`，避免误跑全部追踪漫画。
- 前端保持零构建单文件 `web/index.html` 与 `docs/10-design/前端设计规范.md`（Zinc + Blue、`rounded-md`、每页唯一实心主按钮、桌面与 375px 手机端零横向溢出）。
- 开启 `webPin` 后，经反向代理/公网隧道（带 `X-Forwarded-For` / `CF-Connecting-IP` / 非回环 `Host`）的请求严禁命中本机免密逻辑。

## 术语与口径

| 术语 / 指标 / 状态 | 精确定义（含计算方式、允许的流转） | 不是什么 |
|---|---|---|
| 章节状态 `done`（已翻译） | `output/<slug>/<Chapter_N>/` 存在有效图片文件且未处于失败/运行态；重翻时可转 `queued`/`running`，清理本地图片后回到 `pending` | 不是仅凭 `state.json` 标记而本地无图 |
| 章节状态 `pending`（待翻译） | 远端目录存在、本地无译文图片且不在队列/失败态；入队后转 `queued` → `running` → `done`/`failed` | 不是"已跳过"或"已删除远端章节" |
| 章节状态 `queued` / `running` | 处于 `JobManager` 串行队列中等待执行（可被 `cancel_queued` 转为 `cancelled`）或正在执行（不强杀，跑完当前话） | 不是多进程并发执行 |
| 原图缓存（`.orig/`） | `output/<slug>/.orig/<Chapter_N>/page-NN.jpg`，受 `keepOriginal` 控制；供阅读器 `译文/原图` 切换与重翻免重下 | 不是必须持久保留的主产物 |
| 增量抓取 | CLI `run` 仅处理章节号大于 `state.json` 中已记录最大章节号的章节；空 state 首次仅抓最新 1 章 | 不是把所有 `pending` 历史章节全量补翻 |

## 现在到哪一步了

核心抓取、气泡感知汉化（英/韩/西）、零构建网页阅读站、一键批量翻译、最近更新页、WebP 存储压缩管理及 Tailscale 异地访问均已落地运行并推至 GitHub；下一步按日常使用反馈继续微调。详细进度看 `40-progress/STATUS.md`。

## 关联

- 代码仓库 / 分支：https://github.com/Rearpoem/managa18-transformer （`main`）
- 配套本机服务：`/Users/fhun/Desktop/myfile/image-hanhua`（v0.4.1，Vision OCR + 离线英/韩/西 + DeepSeek AI）
