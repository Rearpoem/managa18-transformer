#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""doc-kit status-lint：检查 docs/40-progress/STATUS.md 是否在预算内。只报告，不改文件。

用法
  python3 status-lint.py [STATUS.md 路径]   命令行：打印报告；有必须清的项时退出码 1
  python3 status-lint.py --hook             Claude Code PostToolUse hook：从 stdin 读 JSON，
                                            只在被改的文件是 40-progress/STATUS.md 时检查；
                                            有必须清的项 → 退出码 2 并把报告写到 stderr（Claude 会看到）；
                                            只有提醒 / 链接警告 → 以 additionalContext 提示，不打断

预算的单位是字符（Unicode 字符数），不是行：行数可以靠把一行写长来规避，字符数不能。
严重程度分两级：
  - 全文字符数是预算：超目标值提醒，超硬上限必须清；
  - 条数与每条 / 每格上限是超预算时的下刀顺序：全文在目标内时只提醒（△），超目标值后就是必须清的项（✗）。
    小而健康的 STATUS 不该被条数卡红。
预算数字在 BUDGET 里改；为什么这么定、超了往哪清，见项目 CLAUDE.md「文档与上下文规则」。
本脚本由 doc-kit skill 分发（assets/scripts/status-lint.py），升级时整体覆盖，不要在项目里改它。
"""
import json
import os
import re
import sys

BUDGET = {
    "total_target": 5000,   # 全文目标：低于它不用管
    "total_hard": 6000,     # 全文硬上限：超过必须清
    "sections": {
        # 键 = 节标题前缀，按 `## <前缀>` 匹配（容忍标题后面被加了说明文字）
        "当前焦点": {"kind": "table", "items": 2,  "cell_max": 120, "prose_max": 300},
        "已完成":   {"kind": "list",  "items": 8,  "item_max": 120},
        "下一步":   {"kind": "list",  "items": 5,  "item_max": 100},
        "未决项":   {"kind": "table", "items": 15, "cell_max": 80,  "prose_max": 200},
        "验证层级": {"kind": "table", "items": 5,  "cell_max": 120, "prose_max": 200},
    },
}
DETAIL_LIMIT = 12

ITEM_RE = re.compile(r"^(?:[-*]|\d+[.)])\s+(.*)$")
SEP_CELL_RE = re.compile(r":?-{2,}:?")
LINK_MD_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
LINK_TICK_RE = re.compile(r"`([^`\s]+?\.md)(?:[#「][^`]*)?`")


def split_sections(lines):
    """按 `## ` 切节，只保留 BUDGET 里定义的五节；返回 {节名: [行]}。"""
    sections = {}
    current = None
    for line in lines:
        if line.startswith("## "):
            title = line[3:].strip()
            current = None
            for key in BUDGET["sections"]:
                if title.startswith(key):
                    current = key
                    sections.setdefault(key, [])
                    break
            continue
        if current is not None:
            sections[current].append(line)
    return sections


def table_rows(section_lines):
    """数据行的格列表：跳过表头（紧接分隔行的那行）、分隔行、空模板行。"""
    raw = []
    for line in section_lines:
        s = line.strip()
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            is_sep = any(cells) and all(SEP_CELL_RE.fullmatch(c) for c in cells if c)
            raw.append((cells, is_sep))
    rows = []
    for i, (cells, is_sep) in enumerate(raw):
        if is_sep:
            continue
        if i + 1 < len(raw) and raw[i + 1][1]:
            continue  # 表头
        if not any(cells):
            continue  # 空模板行
        rows.append(cells)
    return rows


def list_items(section_lines):
    """条目列表；条目之后的非条目行一律算续行（缩进与否都算，避免靠不缩进逃过计数）。"""
    items = []
    for line in section_lines:
        s = line.strip()
        if not s or s.startswith("<!--") or s.startswith("|"):
            continue
        m = ITEM_RE.match(line)
        if m:
            items.append(m.group(1).strip())
        elif items:
            items[-1] += " " + s
    return [it for it in items if it]


def prose_chars(section_lines):
    """表格之外的正文字符数（段落、引用、模板提示都算）。"""
    total = 0
    for line in section_lines:
        s = line.strip()
        if not s or s.startswith("|") or s.startswith("<!--"):
            continue
        total += len(s)
    return total


def is_placeholder(path):
    base = os.path.basename(path)
    return "<" in path or "xxx" in path.lower() or base.startswith("MX")


def find_links(text, status_path):
    """失效链接（警告级）。相对路径依次按 40-progress/、docs/、仓库根解析；都找不到再按文件名在 docs 下搜。"""
    status_dir = os.path.dirname(os.path.abspath(status_path))
    docs_dir = os.path.dirname(status_dir)
    root_dir = os.path.dirname(docs_dir)
    bases = [status_dir, docs_dir, root_dir]
    notes, seen = [], set()
    for raw in LINK_MD_RE.findall(text) + LINK_TICK_RE.findall(text):
        path = raw.split("#")[0].split("「")[0]
        if not path or path in seen or is_placeholder(path) or path.startswith(("http://", "https://", "mailto:")):
            continue
        seen.add(path)
        if path.startswith("/"):
            if not os.path.exists(path):
                notes.append(f"`{path}` 不存在")
            continue
        if any(os.path.exists(os.path.join(b, path)) for b in bases):
            continue
        name = os.path.basename(path)
        hits = []
        for dirpath, dirnames, filenames in os.walk(docs_dir):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            if name in filenames:
                hits.append(os.path.relpath(os.path.join(dirpath, name), docs_dir))
        if hits:
            notes.append(f"`{path}` 按当前写法找不到；docs 下同名文件在 {', '.join(hits[:3])}，建议写全路径")
        else:
            notes.append(f"`{path}` 在 40-progress/、docs/、仓库根都找不到")
    return notes


def lint(status_path):
    with open(status_path, encoding="utf-8") as f:
        text = f.read()
    lines = text.splitlines()
    total = len(text)
    budget = BUDGET
    over_target = total > budget["total_target"]
    bad = "✗" if over_target else "△"
    errors, section_issues, details, summary = [], [], [], []

    if total > budget["total_hard"]:
        mark = "✗ 超硬上限，必须清"
        errors.append(f"全文 {total} 字，超硬上限 {budget['total_hard']}")
    elif over_target:
        mark = "△ 超目标值：下面标 ✗ 的项必须清"
    else:
        mark = "✓"
    summary.append(f"全文 {total} 字（目标 ≤{budget['total_target']}，硬上限 {budget['total_hard']}）  {mark}")

    sections = split_sections(lines)
    for key, cfg in budget["sections"].items():
        if key not in sections:
            errors.append(f"缺少「## {key}」一节（标题被改名或删掉了）")
            summary.append(f"{key}：缺失 ✗")
            continue
        body = sections[key]
        parts = []
        if cfg["kind"] == "table":
            rows = table_rows(body)
            n = len(rows)
            ok = n <= cfg["items"]
            parts.append(f"表 {n} 行（≤{cfg['items']}）{'✓' if ok else bad}")
            if not ok:
                section_issues.append(f"{key}：表 {n} 行，上限 {cfg['items']}")
            over, longest = 0, 0
            for r_i, cells in enumerate(rows, 1):
                for c_i, cell in enumerate(cells, 1):
                    longest = max(longest, len(cell))
                    if len(cell) > cfg["cell_max"]:
                        over += 1
                        details.append(f"{key} 第 {r_i} 行第 {c_i} 格 {len(cell)} 字（≤{cfg['cell_max']}）")
            parts.append(f"最长格 {longest} 字（≤{cfg['cell_max']}）{'✓' if over == 0 else bad}")
            if over:
                section_issues.append(f"{key}：{over} 格超 {cfg['cell_max']} 字")
            prose = prose_chars(body)
            ok = prose <= cfg["prose_max"]
            parts.append(f"表外文字 {prose} 字（≤{cfg['prose_max']}）{'✓' if ok else bad}")
            if not ok:
                section_issues.append(f"{key}：表外文字 {prose} 字，上限 {cfg['prose_max']}")
        else:
            items = list_items(body)
            n = len(items)
            ok = n <= cfg["items"]
            parts.append(f"{n} 条（≤{cfg['items']}）{'✓' if ok else bad}")
            if not ok:
                section_issues.append(f"{key}：{n} 条，上限 {cfg['items']}")
            over, longest = 0, 0
            for i_i, it in enumerate(items, 1):
                longest = max(longest, len(it))
                if len(it) > cfg["item_max"]:
                    over += 1
                    details.append(f"{key} 第 {i_i} 条 {len(it)} 字（≤{cfg['item_max']}）")
            parts.append(f"最长条 {longest} 字（≤{cfg['item_max']}）{'✓' if over == 0 else bad}")
            if over:
                section_issues.append(f"{key}：{over} 条超 {cfg['item_max']} 字")
        summary.append(f"{key}：" + "  ｜  ".join(parts))

    if over_target:
        errors.extend(section_issues)
        reminders = []
    else:
        reminders = section_issues
    warnings = find_links(text, status_path)
    return summary, details, errors, reminders, warnings


def render(label, summary, details, errors, reminders, warnings):
    out = [f"STATUS 预算检查  {label}"]
    out += ["  " + s for s in summary]
    if reminders:
        out.append("  全文在目标内，以上 △ 只是提醒；超目标值后它们会变成必须清的项。")
    if details:
        out.append("超格 / 超条明细：")
        out += ["  " + d for d in details[:DETAIL_LIMIT]]
        if len(details) > DETAIL_LIMIT:
            out.append(f"  …还有 {len(details) - DETAIL_LIMIT} 处")
    if warnings:
        out.append("链接检查（警告，不算超预算）：")
        out += ["  " + w for w in warnings]
    if errors:
        out.append(
            f"结论：{len(errors)} 类必须清。怎么清见 CLAUDE.md「会话结束前」；"
            "待裁决项、阻塞项、未验范围只缩不删；删掉的行在 git 历史里能找回。"
        )
    else:
        tail = []
        if reminders:
            tail.append(f"{len(reminders)} 条提醒")
        if warnings:
            tail.append(f"{len(warnings)} 条链接警告")
        out.append("结论：在预算内。" + ("、".join(tail) + "，顺手核对。" if tail else ""))
    return "\n".join(out)


def is_status_file(path):
    p = path.replace("\\", "/")
    return os.path.basename(p) == "STATUS.md" and "40-progress" in p


def main(argv):
    if "--hook" in argv:
        try:
            data = json.load(sys.stdin)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"status-lint --hook：读不到 stdin JSON（{e}）\n")
            return 2
        fp = str((data.get("tool_input") or {}).get("file_path") or "")
        if not fp or not is_status_file(fp):
            return 0
        cwd = data.get("cwd") or os.getcwd()
        path = fp if os.path.isabs(fp) else os.path.join(cwd, fp)
        if not os.path.exists(path):
            return 0
        try:
            summary, details, errors, reminders, warnings = lint(path)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"status-lint 自身出错：{e!r}（脚本在 {os.path.abspath(__file__)}）\n")
            return 2
        try:
            label = os.path.relpath(path, cwd)
        except ValueError:
            label = path
        report = render(label, summary, details, errors, reminders, warnings)
        if errors:
            sys.stderr.write(report + "\n")
            return 2
        if reminders or warnings:
            print(json.dumps(
                {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": report}},
                ensure_ascii=False,
            ))
        return 0

    path = next((a for a in argv if not a.startswith("--")), "docs/40-progress/STATUS.md")
    if not os.path.exists(path):
        sys.stderr.write(f"找不到 {path}\n")
        return 1
    summary, details, errors, reminders, warnings = lint(path)
    print(render(path, summary, details, errors, reminders, warnings))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
