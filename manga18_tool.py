#!/usr/bin/env python3
"""manga18 每日更新抓取 + 图片汉化（复用 image-hanhua 的本机服务）。

流程：
  1. 抓取漫画详情页的章节列表，与 state.json (v2) 对比找出新章节；
  2. 逐章下载章节页里的条漫图片（长图会按窗口切片，避免 OCR 缩小后看不清）；
  3. 每片先走 image-hanhua 服务 /jobs 做 Vision OCR（ocrOnly）；
  4. 全部文字框汇总后走 /ai/jobs 做上下文翻译（AI 接口）；
  5. 把译文按原位置画回图片（白底黑字），保存到 output/<漫画>/<章节>/。

用法：
  python3 manga18_tool.py run                           # 抓所有追踪漫画的新章节并翻译
  python3 manga18_tool.py run --manga <slug>            # 只处理指定漫画
  python3 manga18_tool.py run --all                     # 重抓全部章节（已完成的跳过）
  python3 manga18_tool.py run --chapter 133             # 只处理指定章节
  python3 manga18_tool.py retry                         # 重试全部失败章节
  python3 manga18_tool.py list                          # 只看更新情况，不翻译
  python3 manga18_tool.py status                        # 查看本地状态

配置在 config.json；服务地址与配对码见 config.example.json。
"""
from __future__ import annotations

import argparse
import base64
import html as html_lib
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
OUTPUT_ROOT = ROOT / "output"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

DEFAULT_MANGA_URL = "https://manga18.me/manga/wireless-onahole-raw"

DEFAULT_CONFIG = {
    "mangaList": [DEFAULT_MANGA_URL],
    "service": "http://127.0.0.1:17863",
    "pairingToken": "",
    "lanAccess": True,
    "webPin": "",
    "keepOriginal": True,
    "outputFormat": "webp",
    "outputQuality": 84,
    "sliceHeight": 1000,
    "sliceOverlap": 140,
    "maxPagesPerChapter": 80,
    "requestTimeout": 60,
    "jobTimeout": 300,
    "aiBatchWait": 90,
}

STATE_LOCK = threading.RLock()
CONFIG_LOCK = threading.RLock()

MANGA_PATH_RE = re.compile(r"^/manga/([a-zA-Z0-9][a-zA-Z0-9._-]{0,120})/?$")
CHAPTER_NUM_RE = re.compile(r"chapter-(\d+(?:[.-]\d+)?)", re.IGNORECASE)


# ---------------------------------------------------------------- helpers

def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def humanize_slug(slug: str) -> str:
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", slug.strip()) if part) or slug


def validate_manga_url(raw_url: str) -> tuple[str, str]:
    """校验并规范化 manga18.me 漫画详情页 URL，返回 (canonical_url, slug)。"""
    raw = (raw_url or "").strip()
    if not raw:
        raise ValueError("请输入漫画链接")
    if not raw.startswith(("http://", "https://")):
        if raw.startswith("manga18.me/") or raw.startswith("www.manga18.me/"):
            raw = "https://" + raw
        elif raw.startswith("/manga/"):
            raw = "https://manga18.me" + raw
        else:
            raise ValueError("链接必须指向 manga18.me/manga/<漫画名>")
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host not in ("manga18.me", "www.manga18.me"):
        raise ValueError("仅支持 manga18.me 域名下的漫画链接")
    match = MANGA_PATH_RE.match(parsed.path or "")
    if not match:
        raise ValueError("链接格式应为 https://manga18.me/manga/<漫画名>")
    slug = match.group(1)
    return f"https://manga18.me/manga/{slug}", slug


def manga_slug(manga_url: str) -> str:
    return manga_url.rstrip("/").rsplit("/", 1)[-1]


def chapter_key(href: str) -> str:
    return href.rstrip("/").rsplit("/", 1)[-1]


def chapter_sort_tuple(key: str) -> tuple[float, str]:
    """按章节数字排序，无法解析的放后面。"""
    match = CHAPTER_NUM_RE.search(key or "")
    if match:
        raw = match.group(1).replace("-", ".")
        try:
            return (float(raw), key)
        except ValueError:
            pass
    nums = re.findall(r"\d+", key or "")
    if nums:
        return (float(nums[-1]), key)
    return (-1.0, key or "")


# ---------------------------------------------------------------- config/state

def get_manga_urls(cfg: dict) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    candidates = list(cfg.get("mangaList") or [])
    if cfg.get("manga") and not candidates:
        candidates.append(cfg["manga"])
    elif cfg.get("manga"):
        candidates.append(cfg["manga"])
    for item in candidates:
        raw = item.get("url", "") if isinstance(item, dict) else str(item or "")
        raw = raw.strip()
        if not raw:
            continue
        try:
            canonical, _ = validate_manga_url(raw)
        except ValueError:
            canonical = raw.rstrip("/")
        if canonical not in seen:
            seen.add(canonical)
            urls.append(canonical)
    return urls


def load_config() -> dict:
    with CONFIG_LOCK:
        cfg = {**DEFAULT_CONFIG}
        if CONFIG_PATH.exists():
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            cfg.update(raw)
            if "mangaList" not in raw and raw.get("manga"):
                cfg["mangaList"] = [raw["manga"]]
        cfg["mangaList"] = get_manga_urls(cfg)
        if not cfg.get("pairingToken"):
            token_file = Path("/Users/fhun/Desktop/myfile/image-hanhua/runtime/pairing-token.txt")
            try:
                if token_file.exists():
                    cfg["pairingToken"] = token_file.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        return cfg


def save_config(cfg: dict) -> None:
    with CONFIG_LOCK:
        payload = {k: v for k, v in cfg.items() if k != "manga"}
        payload["mangaList"] = get_manga_urls(cfg)
        # 不把自动读取的 pairingToken 落盘（若原本未在 config.json 中显式设置）
        if CONFIG_PATH.exists():
            try:
                existing = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if not existing.get("pairingToken"):
                    payload["pairingToken"] = ""
            except (OSError, json.JSONDecodeError):
                pass
        else:
            payload["pairingToken"] = ""
        _atomic_write_json(CONFIG_PATH, payload)


def _new_manga_entry(slug: str, url: str, title: str = "", cover: str = "") -> dict:
    return {
        "slug": slug,
        "url": url,
        "title": title or humanize_slug(slug),
        "cover": cover or "",
        "lastChecked": "",
        "latestChapter": "",
        "latestDate": "",
        "remoteChapters": [],
        "chapters": {},
    }


def migrate_state_v1_to_v2(raw: dict) -> dict:
    """将 v1 state.json 自动迁移为 v2 多漫画结构（无损保留 chapters）。"""
    if raw.get("version") == 2 and isinstance(raw.get("manga"), dict):
        # 确保每个条目补齐新字段
        for slug, entry in list(raw["manga"].items()):
            if not isinstance(entry, dict):
                continue
            url = entry.get("url") or f"https://manga18.me/manga/{slug}"
            entry.setdefault("slug", slug)
            entry.setdefault("url", url)
            entry.setdefault("title", humanize_slug(slug))
            entry.setdefault("cover", "")
            entry.setdefault("lastChecked", "")
            entry.setdefault("latestChapter", "")
            entry.setdefault("latestDate", "")
            entry.setdefault("remoteChapters", [])
            entry.setdefault("chapters", {})
            for ch in entry["chapters"].values():
                if isinstance(ch, dict):
                    ch.setdefault("slug", slug)
        return raw

    v2 = {"version": 2, "manga": {}}
    old_url = (raw.get("manga") or "").strip() if isinstance(raw.get("manga"), str) else ""
    old_chapters = raw.get("chapters") if isinstance(raw.get("chapters"), dict) else {}
    if old_url or old_chapters:
        url = old_url or DEFAULT_MANGA_URL
        slug = manga_slug(url)
        entry = _new_manga_entry(slug, url)
        for key, rec in old_chapters.items():
            if isinstance(rec, dict):
                item = dict(rec)
                item["slug"] = slug
                entry["chapters"][key] = item
        if entry["chapters"]:
            latest_key = max(entry["chapters"].keys(), key=chapter_sort_tuple)
            latest_rec = entry["chapters"][latest_key]
            entry["latestChapter"] = latest_rec.get("name", latest_key)
            entry["latestDate"] = latest_rec.get("date", "")
        v2["manga"][slug] = entry
    return v2


def load_state(cfg: dict | None = None) -> dict:
    with STATE_LOCK:
        if STATE_PATH.exists():
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            was_v1 = raw.get("version") != 2
            state = migrate_state_v1_to_v2(raw)
        else:
            was_v1 = False
            state = {"version": 2, "manga": {}}

        # 确保 config.json 里配置的漫画都在 state["manga"] 中有条目
        if cfg is not None:
            changed = False
            for url in get_manga_urls(cfg):
                slug = manga_slug(url)
                if slug not in state["manga"]:
                    state["manga"][slug] = _new_manga_entry(slug, url)
                    changed = True
            if was_v1 or changed:
                _atomic_write_json(STATE_PATH, state)
        elif was_v1:
            _atomic_write_json(STATE_PATH, state)
        return state


def save_state(state: dict) -> None:
    with STATE_LOCK:
        state["version"] = 2
        _atomic_write_json(STATE_PATH, state)


def ensure_manga_state(state: dict, url: str, title: str = "", cover: str = "") -> dict:
    slug = manga_slug(url)
    entry = state.setdefault("manga", {}).get(slug)
    if not entry:
        entry = _new_manga_entry(slug, url, title=title, cover=cover)
        state["manga"][slug] = entry
    else:
        entry["url"] = url
        if title:
            entry["title"] = title
        if cover:
            entry["cover"] = cover
    return entry


# ---------------------------------------------------------------- http helpers

def fetch_url(url: str, timeout: int, binary: bool = False):
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read()
    return data if binary else data.decode("utf-8", errors="replace")


def service_health(cfg: dict, timeout: int = 3) -> dict:
    try:
        request = urllib.request.Request(
            cfg["service"].rstrip("/") + "/health",
            headers={"Host": "127.0.0.1:17863"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                data = {"raw": body}
            return {"ok": True, "status": response.status, "detail": data}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def service_post(cfg: dict, path: str, payload: dict, timeout: int) -> dict:
    body = json.dumps(payload).encode()
    request = urllib.request.Request(
        cfg["service"].rstrip("/") + path,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cfg["pairingToken"],
            "Host": "127.0.0.1:17863",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def service_get(cfg: dict, path: str, timeout: int) -> dict:
    request = urllib.request.Request(
        cfg["service"].rstrip("/") + path,
        headers={"Authorization": "Bearer " + cfg["pairingToken"], "Host": "127.0.0.1:17863"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def wait_job(cfg: dict, job_id: str, timeout: int, phase_cb: Callable[[str], None] | None = None) -> dict:
    deadline = time.time() + timeout
    last_phase = ""
    while time.time() < deadline:
        job = service_get(cfg, f"/jobs/{job_id}", cfg["requestTimeout"])
        state = job.get("state")
        if state == "done":
            return job.get("result") or {}
        if state == "failed":
            raise RuntimeError(job.get("error") or "本地任务失败")
        phase = (job.get("progress") or {}).get("phase", "")
        if phase and phase != last_phase:
            last_phase = phase
            print(f"    · {phase}", flush=True)
            if phase_cb:
                phase_cb(phase)
        time.sleep(1.5)
    raise RuntimeError(f"任务 {job_id} 等待超时")


# ---------------------------------------------------------------- scraping

CHAPTER_RE = re.compile(
    r"<a\s+class=[\"']chapter-name[^\"']*[\"']\s+href=[\"'](?P<href>/manga/[^\"']+/chapter-[^\"']+)[\"'][^>]*>"
    r"(?P<name>[^<]*)</a>\s*(?:<span\s+class=[\"']chapter-time[^\"']*[\"']>(?P<date>[^<]*)</span>)?",
    re.IGNORECASE,
)
IMG_RE = re.compile(r"<img[^>]+(?:data-src|src)=[\"'](?P<src>https://img-[^\"']+)[\"']", re.IGNORECASE)
OG_TITLE_RE = re.compile(
    r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"'](?P<val>[^\"']+)[\"']", re.IGNORECASE
)
H1_RE = re.compile(r"<h1[^>]*>(?P<val>.*?)</h1>", re.IGNORECASE | re.DOTALL)
OG_IMAGE_RE = re.compile(
    r"<meta[^>]+property=[\"']og:image[\"'][^>]+content=[\"'](?P<val>https?://[^\"']+)[\"']", re.IGNORECASE
)
COVER_IMG_RE = re.compile(
    r"<div[^>]+class=[\"'][^\"']*(?:detail_avatar|story-info-left|info-image|cover)[^\"']*[\"'][^>]*>.*?<img[^>]+(?:data-src|src)=[\"'](?P<val>https?://[^\"']+)[\"']",
    re.IGNORECASE | re.DOTALL,
)


def parse_chapters_from_html(html: str) -> list[dict]:
    chapters = []
    seen = set()
    for match in CHAPTER_RE.finditer(html):
        href = match.group("href")
        if href in seen:
            continue
        seen.add(href)
        name = html_lib.unescape(match.group("name") or "").strip()
        date = html_lib.unescape(match.group("date") or "").strip()
        chapters.append({
            "key": chapter_key(href),
            "href": href,
            "url": "https://manga18.me" + href,
            "name": name or chapter_key(href),
            "date": date,
        })
    return chapters


def parse_manga_meta(html: str, manga_url: str) -> dict:
    slug = manga_slug(manga_url)
    title = ""
    h1 = H1_RE.search(html)
    if h1:
        title = re.sub(r"<[^>]+>", "", h1.group("val")).strip()
    if not title:
        og = OG_TITLE_RE.search(html)
        if og:
            title = og.group("val").strip()
    if title:
        title = html_lib.unescape(title)
        title = re.sub(r"\s*[-|–]\s*Manga18.*$", "", title, flags=re.IGNORECASE).strip()
    if not title:
        title = humanize_slug(slug)

    cover = ""
    for pattern in (COVER_IMG_RE, OG_IMAGE_RE):
        match = pattern.search(html)
        if match:
            candidate = html_lib.unescape(match.group("val").strip())
            parsed = urllib.parse.urlparse(candidate)
            if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower().endswith("manga18.me"):
                cover = candidate
                break

    chapters = parse_chapters_from_html(html)
    return {
        "slug": slug,
        "url": manga_url,
        "title": title,
        "cover": cover,
        "chapters": chapters,
    }


def fetch_manga_meta(cfg: dict, manga_url: str) -> dict:
    html = fetch_url(manga_url, cfg["requestTimeout"])
    return parse_manga_meta(html, manga_url)


def fetch_chapters(cfg: dict, manga_url: str) -> list[dict]:
    return fetch_manga_meta(cfg, manga_url)["chapters"]


def fetch_page_images(cfg: dict, chapter_url: str) -> list[str]:
    html = fetch_url(chapter_url, cfg["requestTimeout"])
    urls, seen = [], set()
    for match in IMG_RE.finditer(html):
        src = match.group("src")
        if src not in seen:
            seen.add(src)
            urls.append(src)
    return urls[: cfg["maxPagesPerChapter"]]


def update_manga_cache(state: dict, meta: dict) -> dict:
    """将远端抓取的元数据与章节列表缓存到 state.json，返回变更摘要。"""
    entry = ensure_manga_state(state, meta["url"], title=meta.get("title", ""), cover=meta.get("cover", ""))
    old_keys = {c.get("key") for c in entry.get("remoteChapters", [])}
    old_keys.update(entry.get("chapters", {}).keys())
    chapters = meta.get("chapters") or []
    new_chapters = [c for c in chapters if c["key"] not in old_keys]
    entry["remoteChapters"] = chapters
    entry["lastChecked"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if chapters:
        entry["latestChapter"] = chapters[0]["name"]
        entry["latestDate"] = chapters[0].get("date", "")
    save_state(state)
    return {
        "slug": entry["slug"],
        "title": entry["title"],
        "totalChapters": len(chapters),
        "newCount": len(new_chapters),
        "newChapters": new_chapters[:10],
        "latestChapter": entry["latestChapter"],
        "latestDate": entry["latestDate"],
        "lastChecked": entry["lastChecked"],
    }


def discover_local_pages(out_dir: Path) -> list[str]:
    if not out_dir.exists() or not out_dir.is_dir():
        return []
    files = [
        p.name
        for p in out_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
    ]
    def _page_key(name: str):
        nums = re.findall(r"\d+", name)
        return (int(nums[0]) if nums else 0, name)
    return sorted(files, key=_page_key)


# ---------------------------------------------------------------- slicing & rendering

def slice_image(raw: bytes, slice_height: int, overlap: int):
    """把长条图切成带重叠的窗口，返回 [(top, pil_image)]；短图不切。"""
    from PIL import Image
    image = Image.open(io.BytesIO(raw)).convert("RGB")
    width, height = image.size
    if height <= slice_height:
        return [(0, image)]
    slices = []
    top = 0
    while top < height:
        bottom = min(top + slice_height, height)
        slices.append((top, image.crop((0, top, width, bottom))))
        if bottom >= height:
            break
        top = bottom - overlap
    return slices


FONT_CANDIDATES = [
    ("/System/Library/Fonts/STHeiti Medium.ttc", 1),        # Heiti SC Medium
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 2),      # Hiragino Sans GB W6
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),      # Hiragino Sans GB W3
    ("/System/Library/Fonts/PingFang.ttc", 0),
    ("/Library/Fonts/Arial Unicode.ttf", 0),
    ("/System/Library/Fonts/STHeiti Light.ttc", 0),
]


def load_font(size: int):
    from PIL import ImageFont
    for path, idx in FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size, index=idx)
            except OSError:
                continue
    return ImageFont.load_default(size)


NO_LINE_START_CHARS = set("，。！？、：；…,.!?:;”’）】》」』")
CJK_RE = re.compile(r"[\u3400-\u9fff]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
SPANISH_CHAR_RE = re.compile(r"[¿¡ñÑáéíóúüÁÉÍÓÚÜ]")
PROMO_BANNER_RE = re.compile(
    r"manga18\.me|read\s+(?:english\s+)?manga|manhwa\s+and\s+manhua|online\s+for\s+free|free\s+online",
    re.IGNORECASE,
)


def wrap_text(text: str, font, max_width: int, draw) -> list[str]:
    """中文优先自动换行，避免标点符号孤立在行首。"""
    lines: list[str] = []
    current = ""
    for char in text:
        if char == "\n":
            if current:
                lines.append(current)
                current = ""
            continue
        candidate = current + char
        if draw.textlength(candidate, font=font) <= max_width or not current:
            current = candidate
        else:
            if char in NO_LINE_START_CHARS and len(current) >= 2:
                # 若只是单个标点略超宽，允许稍微贴边；否则把前一个字带到下一行，防止孤立标点
                if draw.textlength(candidate, font=font) <= max_width * 1.12:
                    current = candidate
                else:
                    lines.append(current[:-1])
                    current = current[-1] + char
            else:
                lines.append(current)
                current = char
    if current:
        lines.append(current)
    return lines or [text]


def wrap_balanced(text: str, font, max_width: int, draw) -> list[str]:
    """均衡换行：在最少行数前提下收窄行宽使各行字数匀称，更贴合椭圆气泡。"""
    base = wrap_text(text, font, max_width, draw)
    if len(base) <= 1:
        return base
    target_n = len(base)
    lo = max(24, int(max_width * 0.52))
    hi = int(max_width)
    best = base
    for _ in range(7):
        if lo > hi:
            break
        mid = (lo + hi) // 2
        cand = wrap_text(text, font, mid, draw)
        if len(cand) <= target_n:
            best = cand
            hi = mid - 1
        else:
            lo = mid + 1
    return best


def _box_overlap_metrics(a: dict, b: dict) -> tuple[float, float]:
    ax0, ay0 = a["x"], a["y"]
    ax1, ay1 = ax0 + a["width"], ay0 + a["height"]
    bx0, by0 = b["x"], b["y"]
    bx1, by1 = bx0 + b["width"], by0 + b["height"]
    iw = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    ih = max(0.0, min(ay1, by1) - max(ay0, by0))
    inter = iw * ih
    if inter <= 0:
        return 0.0, 0.0
    area_a = max(a["width"] * a["height"], 1e-9)
    area_b = max(b["width"] * b["height"], 1e-9)
    iou = inter / (area_a + area_b - inter)
    contain = inter / min(area_a, area_b)
    return iou, contain


def dedupe_slice_boxes(boxes: list[dict]) -> list[dict]:
    """跨切片重叠区去重（NMS），优先保留离切片切缝更远、文字更完整的检测框。"""
    ranked = sorted(
        boxes,
        key=lambda b: (
            b.get("_edge_dist", 0.0),
            len((b.get("original") or "").strip()),
            b["width"] * b["height"],
        ),
        reverse=True,
    )
    kept: list[dict] = []
    for cand in ranked:
        duplicate = False
        for prev in kept:
            iou, contain = _box_overlap_metrics(cand, prev)
            if iou > 0.30 or contain > 0.55:
                duplicate = True
                break
        if not duplicate:
            kept.append(cand)
    kept.sort(key=lambda b: (b["y"], b["x"]))
    return kept


def _pixel_lum(rgb: tuple[int, int, int]) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _has_dark_divider(image, x0_px: float, y0_px: float, x1_px: float, y1_px: float) -> bool:
    """判断两个垂直相邻文字框之间的缝隙中是否存在深色分镜线或气泡黑框。"""
    w, h = image.size
    left = max(0, min(w - 1, int(x0_px)))
    right = max(left + 1, min(w, int(x1_px)))
    top = max(0, min(h - 1, int(y0_px)))
    bottom = max(top + 1, min(h, int(y1_px)))
    if bottom - top <= 1 or right - left <= 1:
        return False
    px = image.load()
    y_steps = max(1, (bottom - top) // 16)
    x_steps = max(1, (right - left) // 24)
    for yy in range(top, bottom, y_steps):
        dark = 0
        total = 0
        lum_sum = 0.0
        for xx in range(left, right, x_steps):
            lum = _pixel_lum(px[xx, yy])
            lum_sum += lum
            if lum < 110:
                dark += 1
            total += 1
        if total and (lum_sum / total < 155 or dark / total > 0.28):
            return True
    return False


def _is_white_bubble(image, box: dict) -> bool:
    """判断文字框四周是否位于纯白电子气泡/白底旁白内（区别于带明暗阴影的白色衣物印花）。"""
    w, h = image.size
    x0 = max(0, int(box["x"] * w))
    y0 = max(0, int(box["y"] * h))
    x1 = min(w - 1, int((box["x"] + box["width"]) * w))
    y1 = min(h - 1, int((box["y"] + box["height"]) * h))
    pad = 4
    px = image.load()
    samples = []
    for frac in (0.15, 0.35, 0.5, 0.65, 0.85):
        sx = min(w - 1, max(0, int(x0 + (x1 - x0) * frac)))
        sy = min(h - 1, max(0, int(y0 + (y1 - y0) * frac)))
        samples.append(px[sx, max(0, y0 - pad)])
        samples.append(px[sx, min(h - 1, y1 + pad)])
        samples.append(px[max(0, x0 - pad), sy])
        samples.append(px[min(w - 1, x1 + pad), sy])
    if not samples:
        return True
    pure_white = sum(1 for rgb in samples if min(rgb) >= 240)
    return pure_white / len(samples) >= 0.68


def _sample_uniform_tint(image, box: dict) -> tuple[int, int, int] | None:
    """检测文字框四周是否为纯色浅底旁白框（非纯白但色差极小且明亮）。"""
    w, h = image.size
    x0 = max(0, int(box["x"] * w))
    y0 = max(0, int(box["y"] * h))
    x1 = min(w - 1, int((box["x"] + box["width"]) * w))
    y1 = min(h - 1, int((box["y"] + box["height"]) * h))
    pad = 4
    px = image.load()
    samples = []
    for frac in (0.2, 0.4, 0.6, 0.8):
        sx = min(w - 1, max(0, int(x0 + (x1 - x0) * frac)))
        sy = min(h - 1, max(0, int(y0 + (y1 - y0) * frac)))
        samples.append(px[sx, max(0, y0 - pad)])
        samples.append(px[sx, min(h - 1, y1 + pad)])
        samples.append(px[max(0, x0 - pad), sy])
        samples.append(px[min(w - 1, x1 + pad), sy])
    if not samples:
        return None
    rs = sorted(p[0] for p in samples)
    gs = sorted(p[1] for p in samples)
    bs = sorted(p[2] for p in samples)
    mid = len(samples) // 2
    med = (rs[mid], gs[mid], bs[mid])
    if _pixel_lum(med) < 175:
        return None
    close = sum(
        1 for r, g, b in samples
        if abs(r - med[0]) <= 14 and abs(g - med[1]) <= 14 and abs(b - med[2]) <= 14
    )
    return med if close / len(samples) >= 0.80 else None


def detect_bubble_region(image, box: dict) -> dict:
    """用有界 Flood-Fill 精确提取对话气泡内部形状，保护椭圆黑边与气泡内小表情。

    返回 dict:
      - kind: 'closed_bubble' | 'open_white' | 'tinted_box' | 'artwork'
      - closed_bubble 时包含 bbox, row_spans {y: (safe_l, safe_r)}, free_y (y0, y1), area
      - tinted_box 时包含 bg_color
    """
    W, H = image.size
    bx0 = max(0, int(box["x"] * W))
    by0 = max(0, int(box["y"] * H))
    bx1 = min(W - 1, max(bx0 + 1, int((box["x"] + box["width"]) * W)))
    by1 = min(H - 1, max(by0 + 1, int((box["y"] + box["height"]) * H)))

    margin = 220
    rx0 = max(0, bx0 - margin)
    ry0 = max(0, by0 - margin)
    rx1 = min(W, bx1 + margin + 1)
    ry1 = min(H, by1 + margin + 1)
    rw, rh = rx1 - rx0, ry1 - ry0

    roi_bytes = image.crop((rx0, ry0, rx1, ry1)).tobytes()
    total_px = rw * rh
    # 近纯白中性像素（无色偏且高亮）：碰到气泡黑边、彩色背景、阴影衣物都会停住
    is_near_white = bytearray(total_px)
    is_pure_white = bytearray(total_px)
    for i in range(total_px):
        off = i * 3
        r, g, b = roi_bytes[off], roi_bytes[off + 1], roi_bytes[off + 2]
        mn = r if r < g else g
        if b < mn:
            mn = b
        mx = r if r > g else g
        if b > mx:
            mx = b
        if mn >= 224 and (mx - mn) <= 22:
            is_near_white[i] = 1
            if mn >= 242 and (mx - mn) <= 12:
                is_pure_white[i] = 1

    # 在 OCR 框内找纯白种子点
    lbx0, lby0 = bx0 - rx0, by0 - ry0
    lbx1, lby1 = bx1 - rx0, by1 - ry0
    box_total = 0
    pure_count = 0
    seeds: list[int] = []
    for y in range(max(0, lby0), min(rh, lby1 + 1)):
        row_off = y * rw
        for x in range(max(0, lbx0), min(rw, lbx1 + 1)):
            idx = row_off + x
            box_total += 1
            if is_pure_white[idx]:
                pure_count += 1
                seeds.append(idx)

    if box_total == 0 or pure_count / box_total < 0.18:
        tint = _sample_uniform_tint(image, box)
        if tint is not None:
            return {"kind": "tinted_box", "bg_color": tint}
        return {"kind": "artwork"}

    # 4 邻域有界泛洪填充
    visited = bytearray(total_px)
    q = deque()
    for idx in seeds:
        if not visited[idx]:
            visited[idx] = 1
            q.append(idx)

    touched_border = False
    min_x, max_x = rw, 0
    min_y, max_y = rh, 0
    area = 0
    while q:
        cur = q.popleft()
        y, x = divmod(cur, rw)
        area += 1
        if x < min_x:
            min_x = x
        if x > max_x:
            max_x = x
        if y < min_y:
            min_y = y
        if y > max_y:
            max_y = y
        if x == 0 or x == rw - 1 or y == 0 or y == rh - 1:
            touched_border = True
            # 若已经碰到 ROI 边界，提前结束即可（属于开放白底或星芒思考框）
            if area > 12000:
                break
        if x > 0:
            n = cur - 1
            if not visited[n] and is_near_white[n]:
                visited[n] = 1
                q.append(n)
        if x + 1 < rw:
            n = cur + 1
            if not visited[n] and is_near_white[n]:
                visited[n] = 1
                q.append(n)
        if y > 0:
            n = cur - rw
            if not visited[n] and is_near_white[n]:
                visited[n] = 1
                q.append(n)
        if y + 1 < rh:
            n = cur + rw
            if not visited[n] and is_near_white[n]:
                visited[n] = 1
                q.append(n)

    if not touched_border and area >= 400:
        # 封闭气泡：按行提取安全内接区间（向内缩 3px 保护黑边）
        raw_spans: dict[int, tuple[int, int]] = {}
        for y in range(min_y, max_y + 1):
            row_off = y * rw
            left_x = -1
            right_x = -1
            for x in range(min_x, max_x + 1):
                if visited[row_off + x]:
                    if left_x == -1:
                        left_x = x
                    right_x = x
            if left_x != -1 and right_x - left_x >= 10:
                raw_spans[y] = (left_x, right_x)

        inset = 3
        row_spans: dict[int, tuple[int, int]] = {}
        ys_sorted = sorted(raw_spans.keys())
        if len(ys_sorted) > inset * 2 + 4:
            top_cut = ys_sorted[0] + inset
            bot_cut = ys_sorted[-1] - inset
        else:
            top_cut = ys_sorted[0] if ys_sorted else min_y
            bot_cut = ys_sorted[-1] if ys_sorted else max_y

        for y, (lx, rx) in raw_spans.items():
            if top_cut <= y <= bot_cut and (rx - lx) > inset * 2 + 4:
                row_spans[ry0 + y] = (rx0 + lx + inset, rx0 + rx - inset)

        if not row_spans:
            return {"kind": "open_white"}

        # 保护气泡内部文字区以外的独立小插画（如气泡底部的 Q 版笑脸表情）
        def _row_has_nonwhite(local_y: int) -> bool:
            span = raw_spans.get(local_y)
            if not span:
                return True
            lx, rx = span[0] + 6, span[1] - 6
            if rx <= lx:
                return True
            row_off = local_y * rw
            dark = 0
            for x in range(lx, rx + 1):
                if not is_near_white[row_off + x]:
                    dark += 1
                    if dark >= 4:
                        return True
            return False

        # 从原始文字框上下边缘向外扩展，遇到气泡边界或小表情插画即停止
        free_top = max(top_cut, lby0)
        for y in range(lby0 - 4, top_cut - 1, -1):
            if _row_has_nonwhite(y):
                break
            free_top = y
        free_bot = min(bot_cut, lby1)
        for y in range(lby1 + 4, bot_cut + 1):
            if _row_has_nonwhite(y):
                break
            free_bot = y

        return {
            "kind": "closed_bubble",
            "bbox": (rx0 + min_x, ry0 + min_y, rx0 + max_x, ry0 + max_y),
            "row_spans": row_spans,
            "free_y": (ry0 + free_top, ry0 + free_bot),
            "area": area,
        }

    # 开放白底（星芒思考框或分镜纯白留白区）：二次确认框边纯白比例，剔除白色 T 恤阴影
    if _is_white_bubble(image, box):
        return {"kind": "open_white"}
    tint = _sample_uniform_tint(image, box)
    if tint is not None:
        return {"kind": "tinted_box", "bg_color": tint}
    return {"kind": "artwork"}


def _bbox_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    iw = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    ih = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = iw * ih
    if inter <= 0:
        return 0.0
    aa = max((a[2] - a[0]) * (a[3] - a[1]), 1)
    ab = max((b[2] - b[0]) * (b[3] - b[1]), 1)
    return inter / (aa + ab - inter)


def merge_bubble_boxes(image, boxes: list[dict]) -> list[dict]:
    """在整页坐标系上将同一气泡内垂直相邻的行合并为一个整体气泡框（支持同连通域自动归并）。"""
    if not boxes:
        return boxes
    w, h = image.size
    enriched = []
    for box in sorted(boxes, key=lambda b: (b["y"], b["x"])):
        item = dict(box)
        item["_region"] = detect_bubble_region(image, item)
        enriched.append(item)

    groups: list[dict] = []
    for box in enriched:
        b_lh = box.get("line_height", box["height"])
        b_lh_px = max(b_lh * h, 8.0)
        b_cx = (box["x"] + box["width"] * 0.5) * w
        b_x0 = box["x"] * w
        b_x1 = (box["x"] + box["width"]) * w
        b_y0 = box["y"] * h
        b_reg = box["_region"]
        target = None
        for g in reversed(groups):
            last = g["_last"]
            l_lh_px = max(last.get("line_height", last["height"]) * h, 8.0)
            l_cx = (last["x"] + last["width"] * 0.5) * w
            l_x0 = last["x"] * w
            l_x1 = (last["x"] + last["width"]) * w
            l_y0 = last["y"] * h
            l_y1 = (last["y"] + last["height"]) * h
            max_lh = max(l_lh_px, b_lh_px)
            gap_px = b_y0 - l_y1

            # 1) 若两框位于同一个封闭气泡连通域内（如顶行大字 ¡SI, / GRACIAS, / Y + 正文），直接归并
            g_reg = g.get("_region") or {}
            same_closed = (
                b_reg.get("kind") == "closed_bubble"
                and g_reg.get("kind") == "closed_bubble"
                and _bbox_iou(b_reg["bbox"], g_reg["bbox"]) >= 0.72
                and -0.65 * max_lh <= gap_px <= 2.8 * max_lh
                and b_y0 >= l_y0 + 0.15 * l_lh_px
            )
            if same_closed:
                target = g
                break

            # 2) 开放白底/星芒框/旁白框的几何对齐合并（不跨封闭气泡与外部文字合并）
            if b_reg.get("kind") != g_reg.get("kind"):
                continue
            if not (-0.65 * max_lh <= gap_px <= 1.15 * max_lh):
                continue
            if b_y0 < l_y0 + 0.20 * l_lh_px:
                continue
            ratio = l_lh_px / max(b_lh_px, 1.0)
            if not (0.55 <= ratio <= 1.85):
                continue
            overlap_x = min(l_x1, b_x1) - max(l_x0, b_x0)
            min_w = max(min(l_x1 - l_x0, b_x1 - b_x0), 1.0)
            left_aligned = abs(l_x0 - b_x0) <= max_lh * 1.1 and overlap_x > min_w * 0.45
            center_aligned = abs(l_cx - b_cx) <= max(max_lh * 1.8, min_w * 0.60) and overlap_x > min_w * 0.20
            if not (left_aligned or center_aligned):
                continue
            ix0 = max(l_x0, b_x0)
            ix1 = min(l_x1, b_x1)
            if gap_px > 2 and _has_dark_divider(image, ix0, l_y1, ix1, b_y0):
                continue
            target = g
            break

        if target:
            right = max(target["x"] + target["width"], box["x"] + box["width"])
            bottom = max(target["y"] + target["height"], box["y"] + box["height"])
            target["x"] = min(target["x"], box["x"])
            target["y"] = min(target["y"], box["y"])
            target["width"] = right - target["x"]
            target["height"] = bottom - target["y"]
            target["original"] = (target.get("original", "").strip() + " " + (box.get("original") or "").strip()).strip()
            target["confidence"] = max(target.get("confidence", 0.5), box.get("confidence", 0.5))
            target["_last"] = box
            target["_line_heights"].append(b_lh)
            hs = sorted(target["_line_heights"])
            target["line_height"] = hs[len(hs) // 2]
        else:
            item = dict(box)
            item["_last"] = box
            item["_line_heights"] = [b_lh]
            groups.append(item)

    for g in groups:
        g.pop("_last", None)
        g.pop("_line_heights", None)
        g.pop("_edge_dist", None)
        # 合并后重新提取完整气泡遮罩，确保 free_y 与 row_spans 覆盖整个合并后的文本
        g["_region"] = detect_bubble_region(image, g)
    return groups


def filter_noise_boxes(image, boxes: list[dict], page_index: int) -> list[dict]:
    """只保留对话气泡/旁白框内有效文字，自动过滤衣物印花、招牌、彩图标题与背景杂字。"""
    _, h = image.size
    cleaned: list[dict] = []
    for box in boxes:
        text = (box.get("original") or "").strip()
        if not text:
            continue
        top_px = box["y"] * h
        conf = float(box.get("confidence", 0.5))
        # 过滤第 1 页顶部的 manga18.me 站点广告横幅
        if page_index == 1 and top_px < 520 and PROMO_BANNER_RE.search(text):
            continue

        reg = box.get("_region") or detect_bubble_region(image, box)
        box["_region"] = reg
        kind = reg.get("kind", "artwork")

        if kind == "artwork":
            # 直接印在衣物、招牌、商品、彩色大标题或人物身上的非气泡文字：跳过不破坏原画
            continue
        if kind == "tinted_box":
            # 纯色浅底旁白框：要求是完整句子且置信度较高
            if conf < 0.45 or (len(text) < 5 and not SPANISH_CHAR_RE.search(text)):
                continue
        if kind == "open_white":
            # 开放白底区域（星芒思考框/纯白留白区）：过滤彩色大标题或低置信度单碎片
            box_h_px = box["height"] * h
            if box_h_px < 18 and not SPANISH_CHAR_RE.search(text):
                continue
            if conf < 0.35 and not SPANISH_CHAR_RE.search(text):
                continue
            # 过滤非西语/非对话的孤立韩文拟声短词（如压在彩图边缘漏到白边的单字）
            if HANGUL_RE.search(text) and len(text) <= 2 and conf < 0.5:
                continue
        cleaned.append(box)
    return cleaned


def _erase_closed_bubble_text(image, box: dict, reg: dict) -> None:
    """仅在封闭气泡内部安全遮罩（不触碰黑边与内部小插画）擦除原文。"""
    from PIL import ImageDraw
    W, H = image.size
    bx0 = max(0, int(box["x"] * W) - 10)
    by0 = max(0, int(box["y"] * H) - 8)
    bx1 = min(W - 1, int((box["x"] + box["width"]) * W) + 10)
    by1 = min(H - 1, int((box["y"] + box["height"]) * H) + 8)
    free_y0, free_y1 = reg["free_y"]
    ey0 = max(free_y0, by0)
    ey1 = min(free_y1, by1)
    row_spans = reg["row_spans"]
    draw = ImageDraw.Draw(image)
    for y in range(ey0, ey1 + 1):
        span = row_spans.get(y)
        if not span:
            continue
        lx = max(span[0], bx0)
        rx = min(span[1], bx1)
        if rx >= lx:
            draw.line([(lx, y), (rx, y)], fill=(255, 255, 255))


def _fit_in_closed_bubble(draw, translation: str, reg: dict, box: dict, image_size: tuple[int, int]):
    """基于封闭气泡真实内接形状与译文长度，自适应求解最舒适字号与居中排版。"""
    W, H = image_size
    row_spans = reg["row_spans"]
    free_y0, free_y1 = reg["free_y"]
    avail_h = max(free_y1 - free_y0 - 8, 24)
    # 估算气泡中部 60% 高度范围内的可用宽度
    mid_y0 = free_y0 + int(avail_h * 0.22)
    mid_y1 = free_y1 - int(avail_h * 0.22)
    widths = [
        (row_spans[y][1] - row_spans[y][0] - 14)
        for y in range(mid_y0, mid_y1 + 1)
        if y in row_spans and (row_spans[y][1] - row_spans[y][0] > 24)
    ]
    if not widths:
        widths = [max(40, int(box["width"] * W))]
    widths.sort()
    ref_w = max(44, widths[len(widths) // 2])

    # 根据气泡面积与译文字数计算理想起步字号：大泡短字放大，小泡长句收紧
    char_n = max(len(translation), 2)
    area_based = int(((ref_w * avail_h) / char_n) ** 0.5 * 0.58)
    max_cap = 28 if char_n <= 8 else 25
    start_size = max(14, min(max_cap, area_based))

    # 居中垂直锚点：偏向原文字区中心，避免在超大留白气泡里跑偏
    orig_cy = (box["y"] + box["height"] * 0.5) * H
    free_cy = (free_y0 + free_y1) * 0.5
    target_cy = free_cy * 0.65 + orig_cy * 0.35

    best_layout = None
    for size in range(start_size, 10, -1):
        font = load_font(size)
        line_h = int(size * 1.24)
        lines = wrap_balanced(translation, font, ref_w, draw)
        total_h = len(lines) * line_h
        if total_h > avail_h:
            continue
        top_y = int(target_cy - total_h / 2)
        top_y = max(free_y0 + 4, min(free_y1 - total_h - 4, top_y))

        # 逐行校验每行文字是否完整落在椭圆该高度对应的安全宽度内
        fits = True
        placements = []
        for idx, line in enumerate(lines):
            ly = top_y + idx * line_h
            sample_ys = [ly + 2, ly + line_h // 2, ly + line_h - 2]
            span_l = max((row_spans[sy][0] for sy in sample_ys if sy in row_spans), default=None)
            span_r = min((row_spans[sy][1] for sy in sample_ys if sy in row_spans), default=None)
            if span_l is None or span_r is None:
                fits = False
                break
            safe_w = (span_r - span_l) - 10
            lw = draw.textlength(line, font=font)
            if lw > safe_w:
                fits = False
                break
            cx = span_l + ((span_r - span_l) - lw) / 2
            placements.append((cx, ly, line))

        if fits:
            best_layout = (font, placements)
            break

    if best_layout is None:
        # 兜底：最小字号居中排在气泡中心
        font = load_font(11)
        line_h = int(11 * 1.22)
        lines = wrap_balanced(translation, font, max(ref_w, 36), draw)
        total_h = len(lines) * line_h
        top_y = max(free_y0 + 2, int(free_cy - total_h / 2))
        placements = []
        for idx, line in enumerate(lines):
            ly = top_y + idx * line_h
            span = row_spans.get(min(free_y1, max(free_y0, ly + line_h // 2)))
            if span:
                lw = draw.textlength(line, font=font)
                cx = span[0] + ((span[1] - span[0]) - lw) / 2
            else:
                lw = draw.textlength(line, font=font)
                cx = box["x"] * W + (box["width"] * W - lw) / 2
            placements.append((cx, ly, line))
        best_layout = (font, placements)

    return best_layout


def _erase_isolated_text_strokes(image, box: dict, bg_fill: tuple[int, int, int] = (255, 255, 255)) -> tuple[int, int, int, int]:
    """针对带缺口的开放气泡/星芒框：只擦除完全落在文字区内部、不连通到外部边框或彩图的文字笔画。

    这样即使气泡轮廓有缺口或紧贴彩图背景，也绝不会擦断气泡黑边或把白块涂到背景画上。
    返回实际安全排版区域 (safe_left, safe_top, safe_width, safe_height)。
    """
    W, H = image.size
    bx0 = max(0, int(box["x"] * W))
    by0 = max(0, int(box["y"] * H))
    bx1 = min(W - 1, max(bx0 + 1, int((box["x"] + box["width"]) * W)))
    by1 = min(H - 1, max(by0 + 1, int((box["y"] + box["height"]) * H)))

    # 检测窗口比 OCR 框略宽，用来判定非白连通块是否属于“延伸到框外”的气泡边线/彩图背景
    pad = 14
    rx0 = max(0, bx0 - pad)
    ry0 = max(0, by0 - pad)
    rx1 = min(W, bx1 + pad + 1)
    ry1 = min(H, by1 + pad + 1)
    rw, rh = rx1 - rx0, ry1 - ry0

    roi = image.crop((rx0, ry0, rx1, ry1))
    buf = roi.tobytes()
    total = rw * rh
    bg_r, bg_g, bg_b = bg_fill

    # 深色墨迹像素（文字笔画与气泡黑边；用亮度阈值避免白描边文字粘连到浅灰背景）
    is_fg = bytearray(total)
    for i in range(total):
        off = i * 3
        r, g, b = buf[off], buf[off + 1], buf[off + 2]
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        if lum < 175:
            is_fg[i] = 1

    # 找出每个非背景连通块：仅擦除“不触碰 ROI 外边界”且“大部分像素落在 OCR 框内”的文字笔画
    visited = bytearray(total)
    to_erase = bytearray(total)
    lbx0, lby0 = max(0, bx0 - rx0 - 3), max(0, by0 - ry0 - 3)
    lbx1, lby1 = min(rw - 1, bx1 - rx0 + 3), min(rh - 1, by1 - ry0 + 3)

    for start in range(total):
        if not is_fg[start] or visited[start]:
            continue
        q = deque([start])
        visited[start] = 1
        comp = []
        touches_edge = False
        in_box = 0
        colorful = 0
        while q:
            cur = q.popleft()
            comp.append(cur)
            y, x = divmod(cur, rw)
            if x == 0 or x == rw - 1 or y == 0 or y == rh - 1:
                touches_edge = True
            if lbx0 <= x <= lbx1 and lby0 <= y <= lby1:
                in_box += 1
            off = cur * 3
            r, g, b = buf[off], buf[off + 1], buf[off + 2]
            if max(r, g, b) - min(r, g, b) > 55:
                colorful += 1
            # 8 邻域搜索避免斜体笔画断裂
            for dy in (-1, 0, 1):
                ny = y + dy
                if 0 <= ny < rh:
                    row_off = ny * rw
                    for dx in (-1, 0, 1):
                        nx = x + dx
                        if 0 <= nx < rw:
                            n = row_off + nx
                            if not visited[n] and is_fg[n]:
                                visited[n] = 1
                                q.append(n)
        # 仅当连通块未逃出边界、主要在文字框内、且非大块彩色插画时擦除
        if not touches_edge and in_box >= max(1, int(len(comp) * 0.45)) and colorful <= len(comp) * 0.5:
            for idx in comp:
                to_erase[idx] = 1

    # 对擦除像素向外扩张 1px，清除 JPEG 压缩导致的灰边残留（但不覆盖保留的边框像素）
    px = image.load()
    for i in range(total):
        if not to_erase[i]:
            continue
        y, x = divmod(i, rw)
        for dy in (-1, 0, 1):
            ny = y + dy
            if 0 <= ny < rh:
                for dx in (-1, 0, 1):
                    nx = x + dx
                    if 0 <= nx < rw:
                        n = ny * rw + nx
                        if to_erase[n] or not is_fg[n]:
                            px[rx0 + nx, ry0 + ny] = bg_fill

    # 排版安全区取原始 OCR 框范围（天然位于气泡黑边内侧）
    return bx0, by0, max(bx1 - bx0, 16), max(by1 - by0, 16)


def draw_translations(image, boxes: list[dict]) -> None:
    """在图片上按气泡精确遮罩画回中文：不破气泡黑边、自适应字号、均衡换行。"""
    from PIL import ImageDraw
    draw = ImageDraw.Draw(image)
    for box in boxes:
        translation = (box.get("translation") or "").strip()
        original = (box.get("original") or "").strip()
        if not translation:
            continue
        if not CJK_RE.search(translation) and translation.casefold() == original.casefold():
            continue

        reg = box.get("_region") or detect_bubble_region(image, box)
        kind = reg.get("kind", "open_white")

        if kind == "closed_bubble" and reg.get("row_spans"):
            _erase_closed_bubble_text(image, box, reg)
            font, placements = _fit_in_closed_bubble(draw, translation, reg, box, image.size)
            for cx, cy, line in placements:
                draw.text((cx, cy), line, font=font, fill=(21, 30, 49))
            continue

        # 开放白底（带缺口气泡 / 星芒思考框 / 留白区）或纯色浅底旁白框：
        # 仅擦除孤立文字笔画，绝不破坏气泡曲线黑边与背景彩图
        bg_fill = reg.get("bg_color", (255, 255, 255)) if kind == "tinted_box" else (255, 255, 255)
        left, top, width, height = _erase_isolated_text_strokes(image, box, bg_fill=bg_fill)

        char_n = max(len(translation), 2)
        base_size = int(box.get("line_height", 0.003) * image.height * 0.90)
        area_size = int(((width * height) / char_n) ** 0.5 * 0.58)
        max_cap = 26 if char_n <= 8 else 24
        size = max(14, min(max_cap, max(base_size, area_size)))
        font = load_font(size)
        lines = wrap_balanced(translation, font, max(int(width), 24), draw)
        while size > 11:
            lines = wrap_balanced(translation, font, max(int(width), 24), draw)
            line_h = int(size * 1.24)
            if len(lines) * line_h <= height + 6:
                break
            size -= 1
            font = load_font(size)

        line_h = int(size * 1.24)
        total = len(lines) * line_h
        cursor_y = top + (height - total) / 2
        for line in lines:
            lw = draw.textlength(line, font=font)
            cursor_x = left + (width - lw) / 2
            draw.text((cursor_x, cursor_y), line, font=font, fill=(21, 30, 49))
            cursor_y += line_h


# ---------------------------------------------------------------- pipeline

@dataclass
class PageResult:
    index: int
    url: str
    image: object = None
    boxes: list[dict] = field(default_factory=list)
    error: str = ""


def ocr_slice(cfg: dict, raw: bytes) -> dict:
    encoded = base64.b64encode(raw).decode()
    job = service_post(cfg, "/jobs", {"image": encoded, "ocrOnly": True}, cfg["requestTimeout"])
    return wait_job(cfg, job["id"], cfg["jobTimeout"])


def chapter_orig_dir(slug: str, name: str) -> Path:
    safe = re.sub(r"[^\w.\-]+", "_", name).strip("_")
    return OUTPUT_ROOT / slug / ".orig" / safe


def process_page(cfg: dict, index: int, url: str, orig_dir: Path | None = None, save_orig: bool = True) -> PageResult:
    result = PageResult(index=index, url=url)
    raw = None
    orig_file = (orig_dir / f"page-{index:02d}.jpg") if orig_dir is not None else None
    if orig_file and orig_file.is_file() and orig_file.stat().st_size > 1024:
        try:
            raw = orig_file.read_bytes()
        except OSError:
            raw = None
    if raw is None:
        try:
            raw = fetch_url(url, cfg["requestTimeout"], binary=True)
        except (urllib.error.URLError, OSError) as exc:
            result.error = f"下载失败：{exc}"
            return result
        if save_orig and orig_file is not None:
            try:
                orig_file.parent.mkdir(parents=True, exist_ok=True)
                orig_file.write_bytes(raw)
            except OSError:
                pass
    from PIL import Image
    slices = slice_image(raw, cfg["sliceHeight"], cfg["sliceOverlap"])
    page_image = Image.open(io.BytesIO(raw)).convert("RGB")
    result.image = page_image
    all_boxes = []
    for slice_idx, (top, piece) in enumerate(slices):
        buffer = io.BytesIO()
        piece.save(buffer, format="PNG")
        try:
            output = ocr_slice(cfg, buffer.getvalue())
        except (urllib.error.URLError, RuntimeError, json.JSONDecodeError) as exc:
            result.error = f"第 {top} 行切片 OCR 失败：{exc}"
            return result
        is_first = slice_idx == 0
        is_last = slice_idx == len(slices) - 1
        for box in output.get("boxes", []):
            box = dict(box)
            raw_y_px = box["y"] * piece.height
            raw_h_px = box["height"] * piece.height
            dist_top = 99999.0 if is_first else raw_y_px
            dist_bottom = 99999.0 if is_last else (piece.height - (raw_y_px + raw_h_px))
            box["_edge_dist"] = min(dist_top, dist_bottom)
            box["y"] = (top + raw_y_px) / page_image.height
            box["height"] = raw_h_px / page_image.height
            if "line_height" in box:
                box["line_height"] = box["line_height"] * piece.height / page_image.height
            all_boxes.append(box)
    deduped = dedupe_slice_boxes(all_boxes)
    merged = merge_bubble_boxes(page_image, deduped)
    result.boxes = filter_noise_boxes(page_image, merged, index)
    return result


def _run_ai_batch(cfg: dict, blocks: list[dict], title: str, progress_cb: Callable[[dict], None] | None = None) -> tuple[dict[str, str], list[dict]]:
    payload = {
        "blocks": [{"id": b["id"], "text": b["text"]} for b in blocks],
        "context": {"title": title, "text": "", "previous": ""},
    }
    job = service_post(cfg, "/ai/jobs", payload, cfg["requestTimeout"])
    result = wait_job(
        cfg,
        job["id"],
        timeout=max(cfg["jobTimeout"], cfg["aiBatchWait"] * (len(blocks) // 12 + 1)),
        phase_cb=(lambda p: progress_cb({"phase": "translating", "message": f"AI 翻译：{p}"})) if progress_cb else None,
    )
    translated = {item["id"]: item["text"] for item in result.get("translations", [])}
    failures = result.get("failures") or []
    return translated, failures


def translate_pages(
    cfg: dict,
    pages: list[PageResult],
    title: str,
    progress_cb: Callable[[dict], None] | None = None,
) -> None:
    blocks = []
    for page in pages:
        for box in page.boxes:
            text = (box.get("original") or "").strip()
            if text:
                blocks.append({"id": str(len(blocks) + 1), "text": text[:1600], "_box": box})
    if not blocks:
        print("    未发现文字，跳过翻译")
        return
    print(f"    共 {len(blocks)} 个气泡框，提交 AI 翻译…", flush=True)
    if progress_cb:
        progress_cb({"phase": "translating", "message": f"AI 正在翻译 {len(blocks)} 个气泡框…"})
    translated, failures = _run_ai_batch(cfg, blocks, title, progress_cb=progress_cb)
    for failure in failures:
        print(f"    ! 气泡 {failure.get('id')}：{failure.get('error')}", flush=True)

    # 若有少量漏翻/失败框，自动补翻 1 次
    missing = [b for b in blocks if not (translated.get(b["id"]) or "").strip()]
    if missing and len(missing) < len(blocks):
        print(f"    有 {len(missing)} 个气泡未返回译文，自动重试补翻…", flush=True)
        retry_map, retry_failures = _run_ai_batch(cfg, missing, title, progress_cb=progress_cb)
        translated.update(retry_map)
        for failure in retry_failures:
            print(f"    ! 补翻仍失败 {failure.get('id')}：{failure.get('error')}", flush=True)

    for block in blocks:
        block["_box"]["translation"] = translated.get(block["id"], "")
    ok = sum(1 for b in blocks if b["_box"]["translation"])
    print(f"    翻译完成：{ok}/{len(blocks)} 框", flush=True)


def chapter_output_dir(slug: str, name: str) -> Path:
    safe = re.sub(r"[^\w.\-]+", "_", name).strip("_")
    return OUTPUT_ROOT / slug / safe


def _record_chapter(state: dict, slug: str, key: str, record: dict) -> None:
    with STATE_LOCK:
        entry = state.setdefault("manga", {}).setdefault(slug, _new_manga_entry(slug, f"https://manga18.me/manga/{slug}"))
        record["slug"] = slug
        entry.setdefault("chapters", {})[key] = record
        save_state(state)


def run_chapter(
    cfg: dict,
    slug: str,
    chapter: dict,
    state: dict,
    force: bool,
    progress_cb: Callable[[dict], None] | None = None,
) -> bool:
    key = chapter.get("key") or chapter_key(chapter["href"])
    entry = state.get("manga", {}).get(slug, {})
    record = entry.get("chapters", {}).get(key, {})
    out_dir = chapter_output_dir(slug, chapter["name"])
    if record.get("status") == "done" and not force:
        print(f"  跳过 {chapter['name']}（已完成）")
        if progress_cb:
            progress_cb({"phase": "done", "current": record.get("pages", 0), "total": record.get("pages", 0), "message": "已完成"})
        return True
    print(f"▶ [{slug}] {chapter['name']}  {chapter.get('date', '')}")
    if progress_cb:
        progress_cb({"phase": "fetching", "current": 0, "total": 0, "message": "正在抓取章节图片列表…"})
    try:
        urls = fetch_page_images(cfg, chapter["url"])
    except (urllib.error.URLError, OSError) as exc:
        print(f"  ✗ 章节页抓取失败：{exc}")
        _record_chapter(state, slug, key, {
            "status": "failed",
            "error": str(exc)[:200],
            "name": chapter["name"],
            "date": chapter.get("date", ""),
            "url": chapter["url"],
        })
        return False
    if not urls:
        print("  ✗ 章节页未发现图片")
        _record_chapter(state, slug, key, {
            "status": "failed",
            "error": "未发现图片",
            "name": chapter["name"],
            "date": chapter.get("date", ""),
            "url": chapter["url"],
        })
        return False
    total = len(urls)
    keep_orig = bool(cfg.get("keepOriginal", True))
    orig_dir = chapter_orig_dir(slug, chapter["name"])
    print(f"  {total} 页，开始逐页 OCR…")
    pages = []
    for index, url in enumerate(urls, 1):
        if progress_cb:
            progress_cb({"phase": "ocr", "current": index, "total": total, "message": f"正在识别第 {index}/{total} 页…"})
        page = process_page(cfg, index, url, orig_dir=orig_dir, save_orig=keep_orig)
        pages.append(page)
        status = f"{len(page.boxes)} 框" if not page.error else page.error
        print(f"  [{index}/{total}] {status}", flush=True)
        if page.error and not page.boxes:
            continue
    good = [p for p in pages if p.image is not None]
    if not good:
        print("  ✗ 全部页面处理失败")
        _record_chapter(state, slug, key, {
            "status": "failed",
            "error": "全部页面失败",
            "name": chapter["name"],
            "date": chapter.get("date", ""),
            "url": chapter["url"],
        })
        return False
    title = f"{slug} {chapter['name']}"
    try:
        translate_pages(cfg, good, title, progress_cb=progress_cb)
    except (urllib.error.URLError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"  ✗ AI 翻译失败：{exc}")
        _record_chapter(state, slug, key, {
            "status": "failed",
            "error": str(exc)[:200],
            "name": chapter["name"],
            "date": chapter.get("date", ""),
            "url": chapter["url"],
        })
        return False
    out_dir.mkdir(parents=True, exist_ok=True)
    out_fmt = str(cfg.get("outputFormat") or "webp").strip().lower()
    if out_fmt not in ("webp", "jpeg", "jpg"):
        out_fmt = "webp"
    try:
        out_quality = max(60, min(95, int(cfg.get("outputQuality", 84))))
    except (TypeError, ValueError):
        out_quality = 84

    rendered = 0
    for idx, page in enumerate(good, 1):
        if progress_cb:
            progress_cb({"phase": "rendering", "current": idx, "total": len(good), "message": f"正在合成第 {idx}/{len(good)} 页…"})
        try:
            draw_translations(page.image, page.boxes)
            stem = f"page-{page.index:02d}"
            # WebP 规范单边上限 16383px，超大条图自动回退 JPEG
            use_webp = (
                out_fmt == "webp"
                and page.image.width <= 16383
                and page.image.height <= 16383
            )
            if use_webp:
                path = out_dir / f"{stem}.webp"
                page.image.save(path, format="WEBP", quality=out_quality, method=4)
            else:
                path = out_dir / f"{stem}.jpg"
                page.image.save(path, format="JPEG", quality=out_quality, optimize=True)
            # 清理同页旧格式残留（例如从 jpg 切到 webp 重翻时避免重复页）
            for old_ext in (".jpg", ".jpeg", ".png", ".webp"):
                old_path = out_dir / f"{stem}{old_ext}"
                if old_path != path and old_path.is_file():
                    try:
                        old_path.unlink()
                    except OSError:
                        pass
            rendered += 1
        except OSError as exc:
            print(f"  ! 第 {page.index} 页保存失败：{exc}")
    translated_boxes = sum(1 for p in good for b in p.boxes if b.get("translation"))
    _record_chapter(state, slug, key, {
        "status": "done",
        "name": chapter["name"],
        "date": chapter.get("date", ""),
        "url": chapter["url"],
        "pages": rendered,
        "boxes": translated_boxes,
        "output": str(out_dir.relative_to(ROOT)),
        "finishedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    if progress_cb:
        progress_cb({"phase": "done", "current": rendered, "total": rendered, "message": f"完成 {rendered} 页"})
    print(f"  ✓ 完成 {rendered} 页 → {out_dir.relative_to(ROOT)}")
    return True


# ---------------------------------------------------------------- commands

def _select_target_urls(cfg: dict, manga_filter: str | None) -> list[str]:
    urls = get_manga_urls(cfg)
    if not manga_filter:
        return urls
    needle = manga_filter.lower()
    matched = [u for u in urls if needle in manga_slug(u).lower() or needle in u.lower()]
    if not matched:
        print(f"✗ 未在配置中找到匹配 {manga_filter} 的漫画")
        sys.exit(1)
    return matched


def cmd_run(args) -> None:
    cfg = load_config()
    state = load_state(cfg)
    urls = _select_target_urls(cfg, getattr(args, "manga", None))
    total_ok = total_fail = 0
    for manga_url in urls:
        slug = manga_slug(manga_url)
        meta = fetch_manga_meta(cfg, manga_url)
        update_manga_cache(state, meta)
        chapters = meta["chapters"]
        if not chapters:
            print(f"✗ [{slug}] 详情页没有解析到章节，检查页面是否改版")
            continue
        entry = state["manga"][slug]
        if args.chapter:
            wanted = [
                c for c in chapters
                if args.chapter.lower() in c["key"].lower() or args.chapter in c["name"]
            ]
            if not wanted:
                print(f"✗ [{slug}] 没找到章节 {args.chapter}")
                continue
        elif args.all:
            wanted = chapters
        else:
            seen_max = 0.0
            for key in entry.get("chapters", {}):
                num, _ = chapter_sort_tuple(key)
                if num > seen_max:
                    seen_max = num
            if seen_max > 0:
                wanted = [c for c in chapters if chapter_sort_tuple(c["key"])[0] > seen_max]
            else:
                wanted = chapters[:1]
            if not wanted:
                print(f"[{slug}] 没有新章节（最新：{chapters[0]['name']} {chapters[0]['date']}）")
                continue
        print(f"[{slug}] 待处理 {len(wanted)} 章：{', '.join(c['name'] for c in wanted[:5])}{'…' if len(wanted) > 5 else ''}")
        for chapter in wanted:
            try:
                done = run_chapter(cfg, slug, chapter, state, force=args.all or bool(args.chapter))
            except KeyboardInterrupt:
                print("\n已中断，进度保存在 state.json")
                raise
            total_ok += done
            total_fail += not done
    print(f"\n本轮完成 {total_ok} 章，失败 {total_fail} 章。输出目录：{OUTPUT_ROOT}")


def cmd_retry(args) -> None:
    cfg = load_config()
    state = load_state(cfg)
    urls = _select_target_urls(cfg, getattr(args, "manga", None))
    ok = fail = 0
    for manga_url in urls:
        slug = manga_slug(manga_url)
        entry = state.get("manga", {}).get(slug, {})
        failed = [
            (key, rec)
            for key, rec in entry.get("chapters", {}).items()
            if rec.get("status") == "failed"
        ]
        if not failed:
            print(f"[{slug}] 没有失败章节")
            continue
        print(f"[{slug}] 重试 {len(failed)} 个失败章节…")
        for key, rec in failed:
            chapter = {
                "key": key,
                "href": f"/manga/{slug}/{key}",
                "url": rec.get("url") or f"https://manga18.me/manga/{slug}/{key}",
                "name": rec.get("name") or key,
                "date": rec.get("date") or "",
            }
            done = run_chapter(cfg, slug, chapter, state, force=True)
            ok += done
            fail += not done
    print(f"\n重试完成 {ok} 章，失败 {fail} 章。")


def cmd_list(args) -> None:
    cfg = load_config()
    state = load_state(cfg)
    urls = _select_target_urls(cfg, getattr(args, "manga", None))
    for manga_url in urls:
        slug = manga_slug(manga_url)
        meta = fetch_manga_meta(cfg, manga_url)
        update_manga_cache(state, meta)
        chapters = meta["chapters"]
        entry = state["manga"][slug]
        print(f"\n[{meta['title']}] 共 {len(chapters)} 章，最新在前：")
        for chapter in chapters[:15]:
            key = chapter["key"]
            record = entry.get("chapters", {}).get(key)
            mark = {"done": "✓ 已翻译", "failed": "✗ 失败"}.get(record.get("status", ""), "· 未处理") if record else "· 未处理"
            print(f"  {chapter['name']:<14} {chapter['date']:<14} {mark}")


def cmd_status(_args) -> None:
    cfg = load_config()
    state = load_state(cfg)
    manga_map = state.get("manga", {})
    if not manga_map:
        print("尚未追踪任何漫画")
        return
    for slug, entry in manga_map.items():
        chapters = entry.get("chapters", {})
        done = [k for k, v in chapters.items() if v.get("status") == "done"]
        failed = [k for k, v in chapters.items() if v.get("status") == "failed"]
        print(f"漫画：{entry.get('title', slug)} ({entry.get('url', '')})")
        print(f"  已翻译 {len(done)} 章，失败 {len(failed)} 章")
        for key in sorted(failed)[-5:]:
            record = chapters[key]
            print(f"  失败：{record.get('name', key)} — {record.get('error', '')[:120]}")


def main() -> None:
    parser = argparse.ArgumentParser(description="manga18 更新抓取 + 图片汉化")
    sub = parser.add_subparsers(dest="command")
    run_parser = sub.add_parser("run", help="抓新章节并翻译")
    run_parser.add_argument("--all", action="store_true", help="重抓全部章节")
    run_parser.add_argument("--chapter", help="只处理指定章节（章节名或 chapter-N）")
    run_parser.add_argument("--manga", help="只处理指定漫画 slug")
    retry_parser = sub.add_parser("retry", help="重试全部失败章节")
    retry_parser.add_argument("--manga", help="只重试指定漫画 slug")
    list_parser = sub.add_parser("list", help="列出章节更新情况")
    list_parser.add_argument("--manga", help="只查看指定漫画 slug")
    sub.add_parser("status", help="查看本地状态")
    args = parser.parse_args()
    if args.command == "run":
        cmd_run(args)
    elif args.command == "retry":
        cmd_retry(args)
    elif args.command == "list":
        cmd_list(args)
    elif args.command == "status":
        cmd_status(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
