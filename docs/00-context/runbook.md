# 运行手册

> 最后回写：2026-12-08 ｜ 对应 commit：c61d8e0
> 当前态文档。目标：**别人（或三个月后的你）照着这份文档，能把关键结果重跑一遍。**
> 本文的 `##` 标题被 `CLAUDE.md` / 路由表按名引用，**不要改标题**。

## 跑起来

```zsh
PY=/Users/fhun/Desktop/myfile/image-hanhua/runtime/venv/bin/python

# 1. 启动/重启 image-hanhua 本机翻译服务（127.0.0.1:17863）
(lsof -ti :17863 | xargs kill 2>/dev/null || true) && sleep 1
nohup $PY /Users/fhun/Desktop/myfile/image-hanhua/service/server.py > /Users/fhun/Desktop/myfile/manga18/service.log 2>&1 < /dev/null &

# 2. 启动/重启 manga18 网页服务（0.0.0.0:17864，含局域网与 Tailscale）
(lsof -ti :17864 | xargs kill 2>/dev/null || true) && sleep 1
nohup $PY /Users/fhun/Desktop/myfile/manga18/webapp.py --lan > /Users/fhun/Desktop/myfile/manga18/webapp.log 2>&1 < /dev/null &

# 3. CLI 单本单章翻译验证（务必加 --manga，避免触发全部追踪漫画）
$PY manga18_tool.py run --manga wireless-onahole-raw --chapter 133 --force

# 4. Mac 外出防休眠（需要异地用手机/Windows 连回时）
caffeinate -i
```

## 关键验证

| 要验证什么 | 命令 / 操作 | 预期结果 | 大概耗时 |
|---|---|---|---|
| 语法与导入冒烟 | `$PY -m py_compile manga18_tool.py webapp.py` | 退出码 0，无输出 | 1 秒 |
| 服务健康与网络地址 | `curl -s http://127.0.0.1:17864/api/health` | `ok: true`、`service.ok: true`、`sources: ["en","ko","es"]`、`lan.urls` 无 `198.18.0.1`、含 Tailscale IP | 1 秒 |
| 最近更新接口 | `curl -s http://127.0.0.1:17864/api/updates` | 返回按日期倒序的 `byManga` 与 `feed` 列表 | 1 秒 |
| 存储统计与压缩设置 | `curl -s http://127.0.0.1:17864/api/storage` | 返回 `translatedBytes`/`origBytes`/`totalBytes` 与 `keepOriginal`/`outputFormat` | 1 秒 |
| 单章汉化与排版端到端 | `$PY manga18_tool.py run --manga wireless-onahole-raw --chapter 133 --force` | 15 页全部完成、无报错、译文图落盘且 WebP 体积较 JPEG 90 降约 50% | 1–2 分钟 |
| 桌面与 375px 移动端 UI | 打开 `http://127.0.0.1:17864/` 与 `#/updates`、`#/manga/<slug>`、`#/read/<slug>/<key>` | 亮/暗主题与 375px 均 0 console 报错、0 横向溢出，抽屉/下拉菜单无裁剪 | 1 分钟 |

## 数据准备

- 测试数据由本机 `config.json`（追踪漫画 URL）与 `state.json`（章节元数据缓存）驱动，均已 gitignore，不污染仓库。
- 重翻测试优先使用已有 `.orig/` 缓存的章节（如 `wireless-onahole-raw` `Chapter 133`），无需重复下载原图。
- 清理测试产物可通过网页抽屉「清理全部原图缓存」或章节菜单「删除本地图片」，不会取消漫画追踪。

## 出问题时看哪

| 症状 | 先看什么 | 常见原因 |
|---|---|---|
| 网页打开空白或 `curl` 返回空响应（exit 52） | `lsof -iTCP:17864 -sTCP:LISTEN` 与 `webapp.log` | 旧 `webapp.py` 挂在已关闭 PTY 上阻塞；按「跑起来」第 2 步 kill 并用 `nohup` 重启 |
| 翻译提示 `image-hanhua` 未连接（503） | `curl -s http://127.0.0.1:17863/health` 与 `service.log` | 本机翻译服务未启动或端口未监听 |
| 手机同 Wi-Fi 或 4G/5G 连不上 `17864` | `curl -s http://127.0.0.1:17864/api/health` 查看 `lan` 段 | 未加 `--lan`；或 Tailscale 开启了 DNS 与 Clash TUN 冲突；或 Mac 已休眠 |
| 某话翻译报错/漏翻气泡 | `state.json` 对应章节 `error` 字段与 `service.log` | DeepSeek API 超时/限流，或 `manga18.me` 图片域名变更导致 `IMG_RE` 失配 |
| 远程访问弹口令框且本机也弹 | 检查请求是否经反向代理带 `X-Forwarded-For` 或非 `127.0.0.1` Host | `config.json` 设了 `webPin` 或启动传了 `--pin` |

## 回滚

| 场景 | 怎么退 | 数据要不要处理 | 演练过吗 |
|---|---|---|---|
| 代码改动导致网页或排版异常 | `git checkout <上一稳定 commit>` 并按「跑起来」重启 `webapp.py` | `state.json` / `output/` 向下兼容（`.jpg`/`.webp` 均支持），无需迁移 | 没有 |
| 误点大批量一键翻译 | 网页顶部进度条 / 抽屉点「取消排队」或 `POST /api/jobs/cancel` | 仅取消 `queued` 任务，正在跑的当前话自然完成不损状态 | 测过（单测 + 接口验证） |
| 误移除漫画追踪 | 立即点 Toast「撤销」，或重新添加同一漫画 URL | `output/` 图片与历史章节记录未删除，恢复即原样接回 | 测过（页面验证） |
