# 文档导航

> 本文件是这个项目所有文档的**唯一入口**，只做路由。不在下表里的文件，不要主动通读。
> 文档分类、写作与收尾规矩在项目根 `CLAUDE.md` 的「文档与上下文规则」一节，这里不重复。

## 我要……

| 场景 | 按顺序读 |
|---|---|
| 接续被交接的任务 | `40-progress/STATUS.md` → `40-progress/handoffs/` 最新一份（用到才建） → 按交接件内的引用读 |
| 接手这个项目 | `00-context/project.md` → `10-design/architecture.md` → `40-progress/STATUS.md` → `20-decisions/` 最近 3 个（用到才建） |
| 开发新功能 | `40-progress/STATUS.md` → `10-design/architecture.md` → `10-design/前端设计规范.md`（改前端时） |
| 修 bug | `40-progress/STATUS.md` → `10-design/architecture.md`「模块地图」 → `00-context/runbook.md` |
| 改接口 / 数据结构 | `10-design/architecture.md`「数据与契约」表所指的代码内契约文件 → 相关 ADR（用到才建） → `architecture.md`「模块地图」的"谁依赖它"列 |
| 读配置、接入新配置项 / 外部依赖 | `00-context/environment.md`「配置来源」 → `10-design/conventions.md` 对应行 → `10-design/architecture.md`「关键约束」 |
| 调整网页界面 / 交互 | `10-design/前端设计规范.md` → `web/index.html` |
| 部署 / 排障 / 手机远程访问 | `00-context/environment.md` → `00-context/runbook.md` |
| 收口一个里程碑 | `40-progress/STATUS.md` → 写计划旁的 `MX验收记录.md`（用到才建） → 回写 `10-design/`、`00-context/` 里被本里程碑改动的节 → 计划头部标"已完成 + 日期" |
| 查"为什么当初这么做" | `20-decisions/` 按标题检索（用到才建），别翻计划和交接记录 |
| 查"这个坑修没修 / 有没有人登记过" | `40-progress/known-issues.md` 按分组检索（**不要通读**；用到才建） |

改接口时**先改契约，再改代码**。配置模板与状态结构跟代码走，本目录不放副本。

## 仓库目录地图（冷启动必看）

| 目录 / 文件 | 是什么 | 改它意味着 |
|---|---|---|
| `manga18_tool.py` | 核心抓取、切片 OCR、气泡排版合成与 CLI 入口 | 改抓取正则、翻译/排版质量、落盘格式或 `state.json` v2 结构 |
| `webapp.py` | 纯标准库 HTTP 网页服务、异步队列、存储清理与口令鉴权 | 改 REST API、队列调度、局域网/Tailscale 探测或安全边界 |
| `web/index.html` | 零构建单文件 SPA 前端（书架、最近更新、详情、条漫阅读器） | 改界面、路由、交互与移动端适配（无需打包，刷新即生效） |
| `config.example.json` | 配置文件结构模板（**配置字段契约**） | 增删配置项时同步更新默认值与说明 |
| `start-web.command` / `daily-run.command` | macOS 双击启动网页端 / 增量抓取脚本 | 改启动参数或本机环境拉起逻辑 |
| `docs/` | 当前态文档与唯一进度源 | 按本路由表按需读取，代码变动同步回写 |
| `CLAUDE.md` / `AGENTS.md` | Agent 规则权威与跨工具指针 | 改规则只改 `CLAUDE.md` |
| `output/` | 本机译文图片与 `.orig/` 原图缓存（gitignored） | **本机产物，不是代码，不要遍历或提交** |
| `config.json` / `state.json` | 本机追踪列表、口令配置与已处理章节状态（gitignored） | 本机运行态数据，不进版本库 |
| `*.log` / `__pycache__/` | 本机服务日志（`webapp.log`、`service.log`、`run.log`）与字节码（gitignored） | 排障只读日志，不进版本库 |

**全仓搜索时默认排除**：`output/`、`__pycache__/`、`*.log`、`state.json`。
`output/` 内含大量图片与隐藏 `.orig/` 目录，`state.json` 含十余部漫画上千条章节缓存，会淹没代码检索结果。

## 目录约定

- `30-plans/`（用到才建）超过 3～4 份按主线分子目录：一份 `设计.md` + N 份 `MX开发计划.md`；里程碑收口时在计划旁写 `MX验收记录.md`（过程档案，冻结），STATUS 只留指针；
- `40-progress/status-lint.py` 是 STATUS 字符预算检查脚本（doc-kit 分发，升级时整体覆盖），预算与清理规则见 `CLAUDE.md`「会话结束前」；
- `50-explainers/`（用到才建）放对外讲解页，与实现冲突就更新或删，并在对应当前态文档登记出处；
- `90-archive/`（用到才建）只收失效的交接件，任何场景都不读；
- 当前态 / 过程档案的分类与各自的改写规矩见 `CLAUDE.md`，这里不重复。
