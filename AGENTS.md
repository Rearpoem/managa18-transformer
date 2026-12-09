<!-- doc-kit AGENTS 指针 2026-09-06 ｜ 本文件只做指针，规则权威在 CLAUDE.md。不要把规则抄到这里 -->
# AGENTS.md

本项目的开发与文档规则对**所有 agent 生效**（Claude Code / Codex / Cursor / 其他），
权威只有一份：仓库根目录的 `CLAUDE.md`。

**动手前先完整读一遍 `CLAUDE.md`**，重点是「文档与上下文规则」一节。

## 最低限度（镜像，权威在 CLAUDE.md）

只读到本文件、没打开 `CLAUDE.md` 时，至少守住这两条；与 `CLAUDE.md` 冲突以 `CLAUDE.md` 为准：

- **会话开场只读两个文件**：`docs/README.md`（路由表）和 `docs/40-progress/STATUS.md`，
  其余按路由表的场景**按需**读，不要通读 `docs/`；
- **进度只写 `docs/40-progress/STATUS.md`**，`docs/30-plans/` 里的计划定稿即冻结，不要回去打勾或补进度。

## 没有 hook 的 agent

`docs/40-progress/status-lint.py` 在 Claude Code 里由 PostToolUse hook 自动跑；其他 agent 没有这个机制。
改完 `STATUS.md` 后自己跑一次 `python3 docs/40-progress/status-lint.py`，红了当场清到绿。

规则要改就改 `CLAUDE.md`，本文件保持指针形态——两份规则一定会漂移。
