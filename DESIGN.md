# DESIGN.md · manga18 汉化站前端设计规范

本文档记录 `manga18` 本地网页端的设计决策与视觉 Token，所有界面实现均引用这里的定义。

## 1. 项目定位与密度

- **类型**：工具类（书架管理 + 章节调度）与沉浸式条漫阅读器（Webtoon Reader）的结合。
- **密度**：
  - 书架与详情页采用**工具类紧凑密度**：正文 `14px`（`0.875rem`），控件高度 `32px`，列表行高 `44px`，组内间距 `8px`（`--space-2`）、字段间距 `16px`（`--space-4`）、区块间距 `24px–32px`（`--space-6`/`--space-8`）。
  - 阅读器采用**沉浸黑底竖条流**：去除干扰边框与主按钮，顶部工具条可随滚动自动收起或点击切换。

## 2. 视觉 Token（四要素）

| 要素 | 选定值 | 理由 |
|---|---|---|
| 基础灰 | **Zinc**（中性冷灰） | 中性无色偏，亮/暗色切换自然，暗色下与漫画彩色画稿及纯黑阅读背景衔接不突兀 |
| 主色 | **Blue**（亮 `#2563eb` / 暗 `#3b82f6`） | 经典工具类主色，亮/暗色对比度均高于 4.5:1，克制且醒目 |
| 圆角 | **rounded-md**（`--radius: 8px`；内嵌 `4px`/`6px`，容器 `10px`） | 工具类平衡圆角，兼顾封面缩略图与紧凑控件 |
| 字体 | `Inter, system-ui, "PingFang SC", "Microsoft YaHei", sans-serif` | 英文与章节号清晰利落，中文回退符合 macOS 阅读习惯；表格与计数统一 `tabular-nums` |

### 色彩 Token

- **亮色模式**：
  - `--bg`: `#ffffff`，`--bg-subtle`: `#fafafa`，`--surface`: `#ffffff`，`--muted`: `#f4f4f5`
  - `--fg`: `#09090b`，`--fg-muted`: `#52525b`，`--fg-subtle`: `#71717a`
  - `--border`: `#e4e4e7`，`--border-strong`: `#d4d4d8`
  - `--primary`: `#2563eb`，`--primary-hover`: `#1d4ed8`，`--primary-fg`: `#ffffff`
  - `--success`: `#15803d`（点 `#22c55e`），`--warning`: `#b45309`（点 `#f59e0b`），`--destructive`: `#dc2626`（点 `#ef4444`）
- **暗色模式**：
  - `--bg`: `#09090b`，`--bg-subtle`: `#111113`，`--surface`: `#18181b`，`--muted`: `#27272a`
  - `--fg`: `#fafafa`，`--fg-muted`: `#a1a1aa`，`--fg-subtle`: `#71717a`
  - `--border`: `#27272a`，`--border-strong`: `#3f3f46`
  - `--primary`: `#3b82f6`，`--primary-hover`: `#2563eb`，`--primary-fg`: `#ffffff`
  - `--success`: `#4ade80`，`--warning`: `#fbbf24`，`--destructive`: `#f87171`
- **阅读器背景**：独立使用 `#09090b` 纯深底，确保漫画白边/深边过渡自然。

## 3. 每页唯一主操作（Single Primary CTA）

| 视图 | 唯一实心主按钮 | 次要操作 |
|---|---|---|
| 书架（Dashboard） | **检查更新** | 「添加漫画」使用 outline 按钮；卡片操作使用 outline/ghost；移除追踪放入 `···` 菜单并支持撤销 |
| 漫画详情（Detail） | **阅读最新 / 继续阅读**（最新章未翻时为「翻译最新话」） | 「刷新列表」使用 outline；章节行内操作使用 outline/ghost |
| 阅读器（Reader） | 阅读态无主按钮干扰；未翻译章节居中显示 **就地翻译此章** | 顶部工具条的上一话/下一话、宽度调节、目录返回均用 ghost |

## 4. 层次、动效与交互规范

- **层次**：页面内容用 `1px solid var(--border)` 分隔，不加阴影；仅浮层（Dialog、Popover、Dropdown、Toast）使用柔和阴影。章节列表使用 `divide-y` 分隔线而非每行卡片。
- **标签与状态**：状态标签统一为「中性描边 + 彩色圆点 + 语义文字」，不给每个标签铺彩色底；顶部系统状态汇总 `image-hanhua` 服务在线情况、运行中任务和失败章节。
- **图标**：纯内联 Lucide 风格 24×24 线条 SVG（`stroke-width="1.75"`），不使用 Emoji 充当图标。
- **动效**：统一 `180ms cubic-bezier(0.2, 0, 0, 1)`，仅作用于 `opacity`、`transform` 和 hover 背景/边框色；hover 不放大不上浮；遵守 `prefers-reduced-motion: reduce`。
- **交互**：移除追踪保留本地 `output/` 文件，直接执行并用 Toast 提供「撤销」按钮，不弹打断式确认框。
