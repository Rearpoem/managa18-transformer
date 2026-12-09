#!/usr/bin/env python3
"""manga18 本地网页服务（纯 Python 标准库，默认监听 127.0.0.1:17864）。

提供：
  - 前端单页应用：GET /
  - REST API：/api/health、/api/manga、/api/manga/<slug>/chapters、
              /api/chapters/<slug>/<key>、/api/jobs/<id>、/api/cover/<slug>
  - 汉化图片静态服务：/view/<slug>/<chapter>/<filename>（严格限制在 output/ 内）
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import uuid
from datetime import datetime, timedelta
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import manga18_tool as tool

ROOT = tool.ROOT
WEB_INDEX = ROOT / "web" / "index.html"
OUTPUT_ROOT = tool.OUTPUT_ROOT.resolve()
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
SERVER_INFO = {
    "host": "127.0.0.1",
    "port": 17864,
    "lanEnabled": False,
    "pinEnabled": False,
    "pin": "",
    "sessionSecret": secrets.token_hex(32),
}
SESSION_COOKIE_NAME = "manga18_session"
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
PROXY_BENCH_NET = ipaddress.ip_network("198.18.0.0/15")


def detect_lan_hosts() -> list[str]:
    """检测本机局域网 IPv4 地址（及 macOS .local 主机名），供同一 Wi-Fi 下手机访问。"""
    found: list[str] = []

    def _add_ip(candidate: str) -> None:
        c = (candidate or "").strip()
        if not c or c in found:
            return
        try:
            addr = ipaddress.ip_address(c)
            if (
                addr.version == 4
                and addr.is_private
                and not addr.is_loopback
                and not addr.is_link_local
                and addr not in PROXY_BENCH_NET
                and addr not in TAILSCALE_NET
            ):
                found.append(c)
        except ValueError:
            pass

    # macOS 优先用 ipconfig getifaddr（无需发包，直接读取网卡地址）
    for iface in ("en0", "en1", "en2", "bridge0"):
        try:
            out = subprocess.check_output(
                ["ipconfig", "getifaddr", iface],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
            _add_ip(out)
        except Exception:
            pass

    # 通用 UDP 路由表探测（不发送实际网络包）
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            _add_ip(s.getsockname()[0])
    except OSError:
        pass

    # macOS Bonjour .local 主机名（IP 变化时手机也可直接访问）
    try:
        local_name = subprocess.check_output(
            ["scutil", "--get", "LocalHostName"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip()
        if local_name and f"{local_name}.local" not in found:
            found.append(f"{local_name}.local")
    except Exception:
        pass

    return found


def detect_remote_hosts() -> list[str]:
    """检测本机 Tailscale 异地组网 IPv4（100.64.0.0/10），供跨局域网远程安全访问。"""
    found: list[str] = []

    def _add_ts(candidate: str) -> None:
        c = (candidate or "").strip()
        if not c or c in found:
            return
        try:
            addr = ipaddress.ip_address(c)
            if addr.version == 4 and addr in TAILSCALE_NET:
                found.append(c)
        except ValueError:
            pass

    for ts_bin in ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        try:
            out = subprocess.check_output(
                [ts_bin, "ip", "-4"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
            for line in out.splitlines():
                _add_ts(line)
            if found:
                return found
        except Exception:
            pass

    # 兜底：从 ifconfig utun 接口扫描 100.64.0.0/10（忽略 198.18.* 代理网卡）
    try:
        out = subprocess.check_output(["ifconfig"], stderr=subprocess.DEVNULL, text=True, timeout=1.5)
        in_utun = False
        for line in out.splitlines():
            if not line.startswith(("\t", " ")):
                in_utun = line.startswith("utun")
                continue
            if in_utun and "inet " in line:
                m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", line)
                if m:
                    _add_ts(m.group(1))
    except Exception:
        pass

    return found


def _expected_session_token() -> str:
    pin = str(SERVER_INFO.get("pin") or "")
    secret = str(SERVER_INFO.get("sessionSecret") or "")
    return hmac.new(secret.encode("utf-8"), f"manga18:{pin}".encode("utf-8"), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- job queue

class JobManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict] = {}
        self._order: list[str] = []
        self._queue: queue.Queue[str] = queue.Queue()
        self._worker = threading.Thread(target=self._run_loop, name="manga18-job-worker", daemon=True)
        self._worker.start()

    def enqueue(self, slug: str, manga_title: str, chapter: dict, force: bool = False) -> tuple[dict, bool]:
        """入队翻译任务；若该章节已在队列或执行中，返回已有任务 (job, False)。"""
        chapter_key = chapter["key"]
        with self._lock:
            for existing in self._jobs.values():
                if (
                    existing["slug"] == slug
                    and existing["chapterKey"] == chapter_key
                    and existing["state"] in ("queued", "running")
                ):
                    return dict(existing), False

            job_id = "job-" + uuid.uuid4().hex[:10]
            job = {
                "id": job_id,
                "slug": slug,
                "mangaTitle": manga_title,
                "chapterKey": chapter_key,
                "chapterName": chapter.get("name") or chapter_key,
                "chapter": dict(chapter),
                "force": bool(force),
                "state": "queued",
                "progress": {"phase": "queued", "current": 0, "total": 0, "message": "排队等待中…"},
                "error": "",
                "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
                "startedAt": "",
                "finishedAt": "",
            }
            self._jobs[job_id] = job
            self._order.append(job_id)
            self._prune_finished_locked()
            self._queue.put(job_id)
            return self._public_job(job), True

    def _prune_finished_locked(self) -> None:
        finished = [
            jid for jid in self._order
            if self._jobs.get(jid, {}).get("state") in ("done", "failed", "cancelled")
        ]
        if len(finished) <= 80:
            return
        to_drop = set(finished[: len(finished) - 80])
        self._order = [jid for jid in self._order if jid not in to_drop]
        for jid in to_drop:
            self._jobs.pop(jid, None)

    def cancel_queued(self, slug: str | None = None, job_id: str | None = None) -> int:
        """取消排队中（尚未开始执行）的任务；当前运行中的任务保持完成不强杀。"""
        cancelled = 0
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            for job in self._jobs.values():
                if job["state"] != "queued":
                    continue
                if job_id and job["id"] != job_id:
                    continue
                if slug and job["slug"] != slug:
                    continue
                job["state"] = "cancelled"
                job["finishedAt"] = now
                job["progress"] = {"phase": "cancelled", "current": 0, "total": 0, "message": "已取消排队"}
                cancelled += 1
        return cancelled

    def queued_count(self, slug: str | None = None) -> int:
        with self._lock:
            return sum(
                1
                for j in self._jobs.values()
                if j["state"] == "queued" and (not slug or j["slug"] == slug)
            )

    def _public_job(self, job: dict) -> dict:
        return {k: v for k, v in job.items() if k != "chapter"}

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._public_job(job) if job else None

    def list_jobs(self) -> list[dict]:
        with self._lock:
            return [self._public_job(self._jobs[jid]) for jid in reversed(self._order) if jid in self._jobs]

    def active_map(self) -> dict[tuple[str, str], dict]:
        with self._lock:
            result = {}
            for job in self._jobs.values():
                if job["state"] in ("queued", "running"):
                    result[(job["slug"], job["chapterKey"])] = self._public_job(job)
            return result

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j["state"] in ("queued", "running"))

    def _update(self, job_id: str, **fields) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.update(fields)

    def _update_progress(self, job_id: str, info: dict) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                prog = dict(job.get("progress") or {})
                prog.update(info)
                job["progress"] = prog

    def _run_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                with self._lock:
                    job = self._jobs.get(job_id)
                    if not job or job.get("state") != "queued":
                        continue
                    slug = job["slug"]
                    chapter = dict(job["chapter"])
                    force = job["force"]
                    job["state"] = "running"
                    job["startedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    job["progress"] = {"phase": "fetching", "current": 0, "total": 0, "message": "准备开始翻译…"}

                cfg = tool.load_config()
                state = tool.load_state(cfg)
                ok = tool.run_chapter(
                    cfg,
                    slug,
                    chapter,
                    state,
                    force=force,
                    progress_cb=lambda info, jid=job_id: self._update_progress(jid, info),
                )
                if ok:
                    self._update(
                        job_id,
                        state="done",
                        finishedAt=time.strftime("%Y-%m-%d %H:%M:%S"),
                    )
                else:
                    fresh_state = tool.load_state(cfg)
                    rec = fresh_state.get("manga", {}).get(slug, {}).get("chapters", {}).get(chapter["key"], {})
                    err = rec.get("error") or "翻译失败，请检查日志"
                    self._update(
                        job_id,
                        state="failed",
                        error=err,
                        finishedAt=time.strftime("%Y-%m-%d %H:%M:%S"),
                        progress={"phase": "failed", "current": 0, "total": 0, "message": err},
                    )
            except Exception as exc:
                self._update(
                    job_id,
                    state="failed",
                    error=str(exc)[:240],
                    finishedAt=time.strftime("%Y-%m-%d %H:%M:%S"),
                    progress={"phase": "failed", "current": 0, "total": 0, "message": str(exc)[:240]},
                )
            finally:
                self._queue.task_done()


JOBS = JobManager()


# ---------------------------------------------------------------- data builders

def _resolve_output_dir(slug: str, name: str, record: dict | None) -> Path | None:
    if record and record.get("output"):
        candidate = (ROOT / record["output"]).resolve()
        if candidate.is_relative_to(OUTPUT_ROOT) and candidate.is_dir():
            return candidate
    default_dir = tool.chapter_output_dir(slug, name).resolve()
    if default_dir.is_relative_to(OUTPUT_ROOT) and default_dir.is_dir():
        return default_dir
    return None


def build_chapters_list(slug: str, entry: dict) -> list[dict]:
    active = JOBS.active_map()
    by_key: dict[str, dict] = {}

    for remote in entry.get("remoteChapters") or []:
        key = remote.get("key") or tool.chapter_key(remote.get("href", ""))
        if not key:
            continue
        by_key[key] = {
            "key": key,
            "name": remote.get("name") or key,
            "date": remote.get("date") or "",
            "url": remote.get("url") or f"https://manga18.me/manga/{slug}/{key}",
            "href": remote.get("href") or f"/manga/{slug}/{key}",
        }

    local_chapters = entry.get("chapters") or {}
    for key, rec in local_chapters.items():
        base = by_key.setdefault(key, {
            "key": key,
            "name": rec.get("name") or key,
            "date": rec.get("date") or "",
            "url": rec.get("url") or f"https://manga18.me/manga/{slug}/{key}",
            "href": f"/manga/{slug}/{key}",
        })
        if rec.get("name"):
            base["name"] = rec["name"]
        if rec.get("date") and not base.get("date"):
            base["date"] = rec["date"]
        if rec.get("url"):
            base["url"] = rec["url"]

    # 扫描本地 output/<slug>/ 目录以发现未写入 state 的章节目录
    manga_out = OUTPUT_ROOT / slug
    if manga_out.is_dir():
        for sub in manga_out.iterdir():
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            pages = tool.discover_local_pages(sub)
            if not pages:
                continue
            guessed_key = sub.name.lower().replace("_", "-")
            if guessed_key not in by_key:
                # 若名字匹配现有任意章节的 output_dir，不重复添加
                already = any(
                    tool.chapter_output_dir(slug, item["name"]).name == sub.name
                    for item in by_key.values()
                )
                if not already:
                    by_key[guessed_key] = {
                        "key": guessed_key,
                        "name": sub.name.replace("_", " "),
                        "date": "",
                        "url": f"https://manga18.me/manga/{slug}/{guessed_key}",
                        "href": f"/manga/{slug}/{guessed_key}",
                    }

    items: list[dict] = []
    for key, base in by_key.items():
        rec = local_chapters.get(key) or {}
        out_dir = _resolve_output_dir(slug, base["name"], rec)
        local_pages = tool.discover_local_pages(out_dir) if out_dir else []
        job = active.get((slug, key))

        if job:
            status = job["state"]  # queued or running
        elif rec.get("status") == "done" and local_pages:
            status = "done"
        elif local_pages and rec.get("status") != "failed":
            status = "done"
        elif rec.get("status") == "failed":
            status = "failed"
        else:
            status = "pending"

        items.append({
            "key": key,
            "name": base["name"],
            "date": base.get("date", ""),
            "url": base["url"],
            "href": base["href"],
            "status": status,
            "pages": len(local_pages) if local_pages else rec.get("pages", 0),
            "boxes": rec.get("boxes", 0),
            "error": rec.get("error", "") if status == "failed" else "",
            "finishedAt": rec.get("finishedAt", ""),
            "outputFolder": out_dir.name if out_dir else "",
            "jobId": job["id"] if job else "",
            "jobProgress": job["progress"] if job else None,
        })

    items.sort(key=lambda item: tool.chapter_sort_tuple(item["key"]), reverse=True)
    return items


def build_manga_summary(slug: str, entry: dict) -> dict:
    chapters = build_chapters_list(slug, entry)
    done_count = sum(1 for c in chapters if c["status"] == "done")
    failed_count = sum(1 for c in chapters if c["status"] == "failed")
    running_count = sum(1 for c in chapters if c["status"] in ("running", "queued"))
    pending_count = sum(1 for c in chapters if c["status"] == "pending")

    latest = chapters[0] if chapters else None
    latest_done = next((c for c in chapters if c["status"] == "done"), None)

    has_cover = bool(_find_local_cover_file(slug, chapters) or entry.get("cover"))

    return {
        "slug": slug,
        "url": entry.get("url") or f"https://manga18.me/manga/{slug}",
        "title": entry.get("title") or tool.humanize_slug(slug),
        "coverUrl": f"/api/cover/{urllib.parse.quote(slug)}" if has_cover else "",
        "lastChecked": entry.get("lastChecked", ""),
        "latestChapter": latest["name"] if latest else entry.get("latestChapter", ""),
        "latestChapterKey": latest["key"] if latest else "",
        "latestChapterStatus": latest["status"] if latest else "pending",
        "latestDate": (latest["date"] if latest else "") or entry.get("latestDate", ""),
        "latestDoneKey": latest_done["key"] if latest_done else "",
        "latestDoneName": latest_done["name"] if latest_done else "",
        "counts": {
            "total": len(chapters),
            "done": done_count,
            "failed": failed_count,
            "pending": pending_count,
            "running": running_count,
        },
    }


def _find_local_cover_file(slug: str, chapters: list[dict] | None = None) -> Path | None:
    manga_dir = (OUTPUT_ROOT / slug).resolve()
    if not manga_dir.is_relative_to(OUTPUT_ROOT) or not manga_dir.is_dir():
        return None
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        cached = manga_dir / f".cover{ext}"
        if cached.is_file():
            return cached
    if chapters:
        for ch in chapters:
            if ch["status"] == "done" and ch.get("outputFolder"):
                ch_dir = manga_dir / ch["outputFolder"]
                pages = tool.discover_local_pages(ch_dir)
                if pages:
                    # 跳过 page-01（原站首页顶部常带站点横幅水印），优先取第 2 页作本地兜底封面
                    return ch_dir / (pages[1] if len(pages) >= 2 else pages[0])
    for sub in sorted(manga_dir.iterdir(), reverse=True):
        if sub.is_dir() and not sub.name.startswith("."):
            pages = tool.discover_local_pages(sub)
            if pages:
                return sub / (pages[1] if len(pages) >= 2 else pages[0])
    return None


def get_tracked_manga_summaries(cfg: dict, state: dict) -> list[dict]:
    tracked_slugs = [tool.manga_slug(u) for u in tool.get_manga_urls(cfg)]
    summaries = []
    for slug in tracked_slugs:
        entry = state.get("manga", {}).get(slug)
        if not entry:
            entry = tool.ensure_manga_state(state, f"https://manga18.me/manga/{slug}")
        summaries.append(build_manga_summary(slug, entry))
    return summaries


_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def parse_chapter_date_iso(raw: str) -> str:
    """将常见章节日期字符串（如 '06 Dec 2026'、'2026-12-06'、'2 days ago'）解析为 YYYY-MM-DD 便于排序。"""
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.match(r"^(\d{1,2})\s+([A-Za-z]{3})[A-Za-z]*\s+(\d{4})$", s)
    if m:
        mm = _MONTH_MAP.get(m.group(2).lower())
        if mm:
            return f"{int(m.group(3)):04d}-{mm:02d}-{int(m.group(1)):02d}"
    m = re.match(r"^([A-Za-z]{3})[A-Za-z]*\s+(\d{1,2}),?\s+(\d{4})$", s)
    if m:
        mm = _MONTH_MAP.get(m.group(1).lower())
        if mm:
            return f"{int(m.group(3)):04d}-{mm:02d}-{int(m.group(2)):02d}"
    low = s.lower()
    now = datetime.now()
    if "just now" in low or "min" in low or "hour" in low or "today" in low:
        return now.strftime("%Y-%m-%d")
    if "yesterday" in low:
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    m = re.match(r"^(\d+)\s+day", low)
    if m:
        return (now - timedelta(days=int(m.group(1)))).strftime("%Y-%m-%d")
    return ""


def build_recent_updates_payload(cfg: dict, state: dict, feed_limit: int = 80) -> dict:
    """构造「最近更新」页数据：按漫画最新一话列表（byManga）+ 全部漫画近期章节时间流（feed）。"""
    tracked_slugs = [tool.manga_slug(u) for u in tool.get_manga_urls(cfg)]
    by_manga: list[dict] = []
    feed: list[dict] = []

    for slug in tracked_slugs:
        entry = state.get("manga", {}).get(slug)
        if not entry:
            entry = tool.ensure_manga_state(state, f"https://manga18.me/manga/{slug}")
        chapters = build_chapters_list(slug, entry)
        summary = build_manga_summary(slug, entry)
        latest = chapters[0] if chapters else None

        if latest:
            latest_item = dict(latest)
            latest_item["dateIso"] = parse_chapter_date_iso(latest.get("date", ""))
        else:
            latest_item = None

        by_manga.append({
            "slug": slug,
            "title": summary["title"],
            "coverUrl": summary["coverUrl"],
            "mangaUrl": summary["url"],
            "lastChecked": summary["lastChecked"],
            "counts": summary["counts"],
            "chapter": latest_item,
            "latestDateIso": latest_item["dateIso"] if latest_item else parse_chapter_date_iso(summary.get("latestDate", "")),
        })

        # 每部漫画取最近 5 话汇入全局时间流
        for ch in chapters[:5]:
            ch_item = dict(ch)
            ch_item["dateIso"] = parse_chapter_date_iso(ch.get("date", ""))
            feed.append({
                "slug": slug,
                "title": summary["title"],
                "coverUrl": summary["coverUrl"],
                "mangaUrl": summary["url"],
                "counts": summary["counts"],
                "chapter": ch_item,
                "dateIso": ch_item["dateIso"],
            })

    by_manga.sort(
        key=lambda item: (
            item["latestDateIso"] or "0000-00-00",
            tool.chapter_sort_tuple((item["chapter"] or {}).get("key", "")),
            item["title"].lower(),
        ),
        reverse=True,
    )
    feed.sort(
        key=lambda item: (
            item["dateIso"] or "0000-00-00",
            tool.chapter_sort_tuple(item["chapter"]["key"]),
            item["title"].lower(),
        ),
        reverse=True,
    )
    cap = max(10, min(200, feed_limit))
    return {
        "byManga": by_manga,
        "feed": feed[:cap],
        "jobs": JOBS.list_jobs(),
        "health": build_health_payload(cfg, state),
    }


def _dir_size_and_files(path: Path) -> tuple[int, int]:
    total_bytes = 0
    total_files = 0
    if not path.is_dir():
        return 0, 0
    for root, _, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                total_bytes += fpath.stat().st_size
                total_files += 1
            except OSError:
                pass
    return total_bytes, total_files


def compute_storage_stats() -> dict:
    """统计 output/ 下译文图片与 .orig 原图缓存的磁盘占用。"""
    translated_bytes = 0
    translated_files = 0
    orig_bytes = 0
    orig_files = 0
    orig_chapters = 0

    if OUTPUT_ROOT.is_dir():
        for manga_dir in OUTPUT_ROOT.iterdir():
            if not manga_dir.is_dir() or manga_dir.name.startswith("."):
                continue
            for sub in manga_dir.iterdir():
                if sub.name == ".orig" and sub.is_dir():
                    b, f = _dir_size_and_files(sub)
                    orig_bytes += b
                    orig_files += f
                    orig_chapters += sum(1 for ch in sub.iterdir() if ch.is_dir())
                elif sub.is_dir() and not sub.name.startswith("."):
                    b, f = _dir_size_and_files(sub)
                    translated_bytes += b
                    translated_files += f

    return {
        "translatedBytes": translated_bytes,
        "translatedFiles": translated_files,
        "origBytes": orig_bytes,
        "origFiles": orig_files,
        "origChapters": orig_chapters,
        "totalBytes": translated_bytes + orig_bytes,
    }


def build_storage_settings(cfg: dict) -> dict:
    fmt = str(cfg.get("outputFormat") or "webp").strip().lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in ("webp", "jpeg"):
        fmt = "webp"
    try:
        quality = max(60, min(95, int(cfg.get("outputQuality", 84))))
    except (TypeError, ValueError):
        quality = 84
    return {
        "keepOriginal": bool(cfg.get("keepOriginal", True)),
        "outputFormat": fmt,
        "outputQuality": quality,
    }


def build_health_payload(cfg: dict, state: dict) -> dict:
    tracked_slugs = {tool.manga_slug(u) for u in tool.get_manga_urls(cfg)}
    failed_chapters = 0
    for slug in tracked_slugs:
        entry = state.get("manga", {}).get(slug, {})
        for rec in (entry.get("chapters") or {}).values():
            if rec.get("status") == "failed":
                failed_chapters += 1
    svc = tool.service_health(cfg, timeout=2)
    lan_enabled = bool(SERVER_INFO.get("lanEnabled"))
    port = int(SERVER_INFO.get("port") or 17864)
    lan_urls = [f"http://{h}:{port}" for h in detect_lan_hosts()] if lan_enabled else []
    remote_urls = [f"http://{h}:{port}" for h in detect_remote_hosts()] if lan_enabled else []
    return {
        "ok": True,
        "service": svc,
        "serviceUrl": cfg.get("service", "http://127.0.0.1:17863"),
        "activeJobs": JOBS.active_count(),
        "queuedJobs": JOBS.queued_count(),
        "failedChapters": failed_chapters,
        "trackedManga": len(tracked_slugs),
        "lan": {
            "enabled": lan_enabled,
            "urls": lan_urls,
            "remoteUrls": remote_urls,
        },
        "auth": {
            "pinEnabled": bool(SERVER_INFO.get("pinEnabled")),
        },
    }


# ---------------------------------------------------------------- HTTP handler

class Manga18Handler(BaseHTTPRequestHandler):
    server_version = "manga18-webapp/1.0"

    def log_message(self, fmt: str, *args) -> None:
        # 简洁日志，避免刷屏
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}", flush=True)

    def _send_json(self, payload: dict, status: int = HTTPStatus.OK, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _is_direct_local_request(self) -> bool:
        """仅当请求直接来自本机回环且未经过反向代理/公网隧道时免口令。"""
        client_ip = (self.client_address[0] if self.client_address else "") or ""
        if client_ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            return False
        for proxy_hdr in ("X-Forwarded-For", "CF-Connecting-IP", "Forwarded", "X-Real-IP"):
            if self.headers.get(proxy_hdr):
                return False
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        host_only = host_hdr.split(":")[0] if not host_hdr.startswith("[") else host_hdr.split("]")[0] + "]"
        return host_only in ("127.0.0.1", "localhost", "[::1]", "")

    def _is_authenticated(self) -> bool:
        if not SERVER_INFO.get("pinEnabled"):
            return True
        if self._is_direct_local_request():
            return True
        raw_cookie = self.headers.get("Cookie") or ""
        if raw_cookie:
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                jar = SimpleCookie()
            morsel = jar.get(SESSION_COOKIE_NAME)
            if morsel and hmac.compare_digest(morsel.value, _expected_session_token()):
                return True
        return False

    def _require_auth(self) -> bool:
        if self._is_authenticated():
            return True
        self._send_json({"error": "需要输入访问口令", "authRequired": True}, HTTPStatus.UNAUTHORIZED)
        return False

    def _send_bytes(self, data: bytes, content_type: str, status: int = HTTPStatus.OK, cache: str = "no-cache") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path: Path, cache: str = "public, max-age=300") -> None:
        ctype, _ = mimetypes.guess_type(str(path))
        data = path.read_bytes()
        self._send_bytes(data, ctype or "application/octet-stream", cache=cache)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 1_048_576:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    # ---- GET ----

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            if not WEB_INDEX.is_file():
                self._send_json({"error": "前端文件 web/index.html 缺失"}, HTTPStatus.NOT_FOUND)
                return
            self._send_file(WEB_INDEX, cache="no-cache")
            return

        if path == "/api/auth/status":
            self._send_json({
                "required": bool(SERVER_INFO.get("pinEnabled")),
                "authenticated": self._is_authenticated(),
                "localBypass": bool(SERVER_INFO.get("pinEnabled")) and self._is_direct_local_request(),
            })
            return

        if not self._require_auth():
            return

        if path == "/api/health":
            cfg = tool.load_config()
            state = tool.load_state(cfg)
            self._send_json(build_health_payload(cfg, state))
            return

        if path == "/api/storage":
            cfg = tool.load_config()
            self._send_json({
                "storage": compute_storage_stats(),
                "settings": build_storage_settings(cfg),
            })
            return

        if path == "/api/manga":
            cfg = tool.load_config()
            state = tool.load_state(cfg)
            self._send_json({
                "manga": get_tracked_manga_summaries(cfg, state),
                "jobs": JOBS.list_jobs(),
                "health": build_health_payload(cfg, state),
            })
            return

        if path == "/api/updates":
            cfg = tool.load_config()
            state = tool.load_state(cfg)
            try:
                limit = int(query.get("limit", ["80"])[0])
            except ValueError:
                limit = 80
            self._send_json(build_recent_updates_payload(cfg, state, feed_limit=limit))
            return

        if path == "/api/jobs":
            self._send_json({"jobs": JOBS.list_jobs()})
            return

        match = re.fullmatch(r"/api/jobs/([^/]+)", path)
        if match:
            job = JOBS.get(urllib.parse.unquote(match.group(1)))
            if not job:
                self._send_json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json({"job": job})
            return

        match = re.fullmatch(r"/api/manga/([^/]+)/chapters", path)
        if match:
            slug = urllib.parse.unquote(match.group(1))
            self._handle_get_chapters(slug, refresh=(query.get("refresh", ["0"])[0] == "1"))
            return

        match = re.fullmatch(r"/api/manga/([^/]+)/chapters/([^/]+)/pages", path)
        if match:
            slug = urllib.parse.unquote(match.group(1))
            ch_key = urllib.parse.unquote(match.group(2))
            self._handle_get_pages(slug, ch_key)
            return

        match = re.fullmatch(r"/api/cover/([^/]+)", path)
        if match:
            slug = urllib.parse.unquote(match.group(1))
            self._handle_get_cover(slug)
            return

        if path.startswith("/view/"):
            self._handle_view_file(path[len("/view/"):], orig=False)
            return

        if path.startswith("/view-orig/"):
            self._handle_view_file(path[len("/view-orig/"):], orig=True)
            return

        self._send_json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)

    # ---- POST ----

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json({"error": f"无效请求：{exc}"}, HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/auth/login":
            self._handle_auth_login(body)
            return

        if path == "/api/auth/logout":
            self._send_json(
                {"ok": True},
                extra_headers={"Set-Cookie": f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"},
            )
            return

        if not self._require_auth():
            return

        if path == "/api/jobs/cancel":
            self._handle_cancel_jobs(body)
            return

        if path == "/api/settings":
            self._handle_update_settings(body)
            return

        if path == "/api/storage/clear-orig":
            self._handle_clear_orig(body)
            return

        if path == "/api/storage/delete-chapters":
            self._handle_delete_chapters(body)
            return

        if path == "/api/manga":
            self._handle_add_manga(body)
            return

        if path == "/api/manga/restore":
            self._handle_restore_manga(body)
            return

        if path == "/api/manga/check":
            self._handle_check_updates(body.get("slug"))
            return

        match = re.fullmatch(r"/api/manga/([^/]+)/translate-all", path)
        if match:
            slug = urllib.parse.unquote(match.group(1))
            self._handle_translate_all(slug, body)
            return

        match = re.fullmatch(r"/api/manga/([^/]+)/retry-failed", path)
        if match:
            slug = urllib.parse.unquote(match.group(1))
            self._handle_retry_failed(slug)
            return

        match = re.fullmatch(r"/api/chapters/([^/]+)/([^/]+)", path)
        if match:
            slug = urllib.parse.unquote(match.group(1))
            ch_key = urllib.parse.unquote(match.group(2))
            self._handle_translate_chapter(slug, ch_key, force=bool(body.get("force")))
            return

        self._send_json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)

    # ---- DELETE ----

    def do_DELETE(self) -> None:
        if not self._require_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        match = re.fullmatch(r"/api/manga/([^/]+)", parsed.path)
        if match:
            slug = urllib.parse.unquote(match.group(1))
            self._handle_remove_manga(slug)
            return
        self._send_json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)

    # ---- Route implementations ----

    def _handle_get_chapters(self, slug: str, refresh: bool) -> None:
        cfg = tool.load_config()
        state = tool.load_state(cfg)
        entry = state.get("manga", {}).get(slug)
        if not entry:
            self._send_json({"error": f"未找到漫画 {slug}"}, HTTPStatus.NOT_FOUND)
            return
        refresh_error = ""
        if refresh:
            try:
                meta = tool.fetch_manga_meta(cfg, entry["url"])
                tool.update_manga_cache(state, meta)
                entry = state["manga"][slug]
            except Exception as exc:
                refresh_error = f"拉取远端章节失败：{exc}"
        chapters = build_chapters_list(slug, entry)
        summary = build_manga_summary(slug, entry)
        self._send_json({
            "manga": summary,
            "chapters": chapters,
            "refreshError": refresh_error,
        })

    def _handle_get_pages(self, slug: str, ch_key: str) -> None:
        cfg = tool.load_config()
        state = tool.load_state(cfg)
        entry = state.get("manga", {}).get(slug)
        if not entry:
            self._send_json({"error": f"未找到漫画 {slug}"}, HTTPStatus.NOT_FOUND)
            return
        chapters = build_chapters_list(slug, entry)
        idx = next((i for i, c in enumerate(chapters) if c["key"] == ch_key), -1)
        if idx == -1:
            self._send_json({"error": f"未找到章节 {ch_key}"}, HTTPStatus.NOT_FOUND)
            return
        chapter = chapters[idx]
        # 列表按最新在前排序：idx - 1 是下一话（更新），idx + 1 是上一话（更旧）
        next_ch = chapters[idx - 1] if idx > 0 else None
        prev_ch = chapters[idx + 1] if idx + 1 < len(chapters) else None

        pages = []
        has_orig = False
        if chapter["outputFolder"]:
            ch_dir = (OUTPUT_ROOT / slug / chapter["outputFolder"]).resolve()
            orig_dir = (OUTPUT_ROOT / slug / ".orig" / chapter["outputFolder"]).resolve()
            if ch_dir.is_relative_to(OUTPUT_ROOT) and ch_dir.is_dir():
                orig_by_stem: dict[str, str] = {}
                if orig_dir.is_relative_to(OUTPUT_ROOT) and orig_dir.is_dir():
                    for ofname in tool.discover_local_pages(orig_dir):
                        orig_by_stem[Path(ofname).stem] = ofname
                for i, fname in enumerate(tool.discover_local_pages(ch_dir), 1):
                    matched_orig = orig_by_stem.get(Path(fname).stem, "")
                    orig_url = ""
                    if matched_orig:
                        has_orig = True
                        orig_url = "/view-orig/" + "/".join(
                            urllib.parse.quote(part) for part in (slug, chapter["outputFolder"], matched_orig)
                        )
                    pages.append({
                        "index": i,
                        "filename": fname,
                        "url": "/view/" + "/".join(
                            urllib.parse.quote(part) for part in (slug, chapter["outputFolder"], fname)
                        ),
                        "origUrl": orig_url,
                    })

        active = JOBS.active_map().get((slug, ch_key))
        self._send_json({
            "manga": build_manga_summary(slug, entry),
            "chapter": chapter,
            "pages": pages,
            "hasOrig": has_orig,
            "prev": {"key": prev_ch["key"], "name": prev_ch["name"], "status": prev_ch["status"]} if prev_ch else None,
            "next": {"key": next_ch["key"], "name": next_ch["name"], "status": next_ch["status"]} if next_ch else None,
            "chapters": [
                {"key": c["key"], "name": c["name"], "status": c["status"], "date": c["date"]}
                for c in chapters
            ],
            "activeJob": active,
        })

    def _handle_get_cover(self, slug: str) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}", slug):
            self._send_json({"error": "非法 slug"}, HTTPStatus.BAD_REQUEST)
            return
        cfg = tool.load_config()
        state = tool.load_state(cfg)
        entry = state.get("manga", {}).get(slug, {})
        chapters = build_chapters_list(slug, entry) if entry else []
        local_cover = _find_local_cover_file(slug, chapters)
        if local_cover and local_cover.is_file():
            self._send_file(local_cover, cache="public, max-age=600")
            return
        remote_cover = entry.get("cover", "")
        if remote_cover:
            parsed = urllib.parse.urlparse(remote_cover)
            if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower().endswith("manga18.me"):
                try:
                    raw = tool.fetch_url(remote_cover, min(cfg["requestTimeout"], 15), binary=True)
                    ext = Path(parsed.path).suffix.lower()
                    if ext not in ALLOWED_IMAGE_EXTS:
                        ext = ".jpg"
                    target_dir = OUTPUT_ROOT / slug
                    target_dir.mkdir(parents=True, exist_ok=True)
                    cover_path = target_dir / f".cover{ext}"
                    cover_path.write_bytes(raw)
                    self._send_file(cover_path, cache="public, max-age=600")
                    return
                except Exception:
                    pass
        self._send_json({"error": "无封面图片"}, HTTPStatus.NOT_FOUND)

    def _handle_view_file(self, rel_raw: str, orig: bool = False) -> None:
        parts = [urllib.parse.unquote(p) for p in rel_raw.split("/") if p]
        if len(parts) != 3 or any(p in (".", "..") or "/" in p or "\\" in p for p in parts):
            self._send_json({"error": "非法路径"}, HTTPStatus.BAD_REQUEST)
            return
        if orig:
            target = (OUTPUT_ROOT / parts[0] / ".orig" / parts[1] / parts[2]).resolve()
        else:
            target = (OUTPUT_ROOT / parts[0] / parts[1] / parts[2]).resolve()
        if not target.is_relative_to(OUTPUT_ROOT):
            self._send_json({"error": "禁止越界访问"}, HTTPStatus.FORBIDDEN)
            return
        if not target.is_file() or target.suffix.lower() not in ALLOWED_IMAGE_EXTS:
            self._send_json({"error": "图片不存在"}, HTTPStatus.NOT_FOUND)
            return
        self._send_file(target, cache="public, max-age=300")

    def _handle_add_manga(self, body: dict) -> None:
        raw_url = (body.get("url") or "").strip()
        try:
            canonical_url, slug = tool.validate_manga_url(raw_url)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        cfg = tool.load_config()
        existing_urls = tool.get_manga_urls(cfg)
        if canonical_url in existing_urls:
            self._send_json({"error": "该漫画已在追踪列表中"}, HTTPStatus.CONFLICT)
            return

        try:
            meta = tool.fetch_manga_meta(cfg, canonical_url)
        except (urllib.error.URLError, OSError) as exc:
            self._send_json({"error": f"无法访问漫画详情页，请确认链接有效且网络可达：{exc}"}, HTTPStatus.BAD_GATEWAY)
            return

        if not meta.get("chapters"):
            self._send_json({"error": "详情页未解析到章节，请确认这是有效的 manga18.me 漫画主页链接"}, HTTPStatus.UNPROCESSABLE_ENTITY)
            return

        cfg["mangaList"] = existing_urls + [canonical_url]
        tool.save_config(cfg)
        state = tool.load_state(cfg)
        diff = tool.update_manga_cache(state, meta)
        summary = build_manga_summary(slug, state["manga"][slug])
        self._send_json({"manga": summary, "check": diff}, HTTPStatus.CREATED)

    def _handle_remove_manga(self, slug: str) -> None:
        cfg = tool.load_config()
        urls = tool.get_manga_urls(cfg)
        remaining = [u for u in urls if tool.manga_slug(u) != slug]
        if len(remaining) == len(urls):
            self._send_json({"error": f"未追踪漫画 {slug}"}, HTTPStatus.NOT_FOUND)
            return
        state = tool.load_state(cfg)
        snapshot = state.get("manga", {}).get(slug)
        cfg["mangaList"] = remaining
        tool.save_config(cfg)
        self._send_json({
            "removed": True,
            "slug": slug,
            "url": f"https://manga18.me/manga/{slug}",
            "title": (snapshot or {}).get("title") or tool.humanize_slug(slug),
        })

    def _handle_restore_manga(self, body: dict) -> None:
        raw_url = (body.get("url") or "").strip()
        try:
            canonical_url, slug = tool.validate_manga_url(raw_url)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        cfg = tool.load_config()
        urls = tool.get_manga_urls(cfg)
        if canonical_url not in urls:
            cfg["mangaList"] = urls + [canonical_url]
            tool.save_config(cfg)
        state = tool.load_state(cfg)
        entry = tool.ensure_manga_state(state, canonical_url)
        tool.save_state(state)
        self._send_json({"manga": build_manga_summary(slug, entry)})

    def _handle_check_updates(self, slug_filter: str | None) -> None:
        cfg = tool.load_config()
        state = tool.load_state(cfg)
        urls = tool.get_manga_urls(cfg)
        if slug_filter:
            urls = [u for u in urls if tool.manga_slug(u) == slug_filter]
            if not urls:
                self._send_json({"error": f"未追踪漫画 {slug_filter}"}, HTTPStatus.NOT_FOUND)
                return

        results = []
        errors = []
        total_new = 0
        for url in urls:
            slug = tool.manga_slug(url)
            try:
                meta = tool.fetch_manga_meta(cfg, url)
                diff = tool.update_manga_cache(state, meta)
                total_new += diff["newCount"]
                results.append(diff)
            except Exception as exc:
                errors.append({"slug": slug, "error": str(exc)[:200]})

        self._send_json({
            "results": results,
            "errors": errors,
            "totalNew": total_new,
            "manga": get_tracked_manga_summaries(cfg, state),
        })

    def _handle_translate_chapter(self, slug: str, ch_key: str, force: bool) -> None:
        cfg = tool.load_config()
        state = tool.load_state(cfg)
        entry = state.get("manga", {}).get(slug)
        if not entry:
            self._send_json({"error": f"未找到漫画 {slug}"}, HTTPStatus.NOT_FOUND)
            return
        chapters = build_chapters_list(slug, entry)
        target = next((c for c in chapters if c["key"] == ch_key), None)
        if not target:
            self._send_json({"error": f"未找到章节 {ch_key}"}, HTTPStatus.NOT_FOUND)
            return
        svc = tool.service_health(cfg, timeout=2)
        if not svc.get("ok"):
            self._send_json(
                {"error": "本机 image-hanhua 服务未启动（127.0.0.1:17863），请先启动服务后再翻译"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        job, created = JOBS.enqueue(
            slug=slug,
            manga_title=entry.get("title") or tool.humanize_slug(slug),
            chapter=target,
            force=force,
        )
        self._send_json({"job": job, "created": created}, HTTPStatus.ACCEPTED)

    def _handle_retry_failed(self, slug: str) -> None:
        cfg = tool.load_config()
        state = tool.load_state(cfg)
        entry = state.get("manga", {}).get(slug)
        if not entry:
            self._send_json({"error": f"未找到漫画 {slug}"}, HTTPStatus.NOT_FOUND)
            return
        svc = tool.service_health(cfg, timeout=2)
        if not svc.get("ok"):
            self._send_json(
                {"error": "本机 image-hanhua 服务未启动（127.0.0.1:17863），请先启动服务后再重试"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        chapters = build_chapters_list(slug, entry)
        failed = [c for c in chapters if c["status"] == "failed"]
        queued = []
        for ch in failed:
            job, _ = JOBS.enqueue(
                slug=slug,
                manga_title=entry.get("title") or tool.humanize_slug(slug),
                chapter=ch,
                force=True,
            )
            queued.append(job)
        self._send_json({"jobs": queued, "count": len(queued)}, HTTPStatus.ACCEPTED)

    def _handle_auth_login(self, body: dict) -> None:
        if not SERVER_INFO.get("pinEnabled"):
            self._send_json({"ok": True, "authenticated": True})
            return
        pin = str(body.get("pin") or "").strip()
        expected = str(SERVER_INFO.get("pin") or "")
        if not pin or not hmac.compare_digest(pin, expected):
            self._send_json({"error": "访问口令不正确", "authRequired": True}, HTTPStatus.UNAUTHORIZED)
            return
        token = _expected_session_token()
        self._send_json(
            {"ok": True, "authenticated": True},
            extra_headers={
                "Set-Cookie": f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000",
            },
        )

    def _handle_translate_all(self, slug: str, body: dict) -> None:
        cfg = tool.load_config()
        state = tool.load_state(cfg)
        entry = state.get("manga", {}).get(slug)
        if not entry:
            self._send_json({"error": f"未找到漫画 {slug}"}, HTTPStatus.NOT_FOUND)
            return
        svc = tool.service_health(cfg, timeout=2)
        if not svc.get("ok"):
            self._send_json(
                {"error": "本机 image-hanhua 服务未启动（127.0.0.1:17863），请先启动服务后再翻译"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return

        scope = str(body.get("scope") or "pending").strip().lower()
        order = str(body.get("order") or "newest").strip().lower()
        try:
            limit = int(body.get("limit") or 0)
        except (TypeError, ValueError):
            limit = 0

        chapters = build_chapters_list(slug, entry)
        if scope == "all":
            candidates = [c for c in chapters if c["status"] not in ("running", "queued")]
        else:
            candidates = [c for c in chapters if c["status"] in ("pending", "failed")]

        if order == "oldest":
            candidates = list(reversed(candidates))
        if limit > 0:
            candidates = candidates[:limit]

        title = entry.get("title") or tool.humanize_slug(slug)
        newly_queued = []
        already_queued = 0
        for ch in candidates:
            job, created = JOBS.enqueue(
                slug=slug,
                manga_title=title,
                chapter=ch,
                force=(scope == "all" or ch["status"] == "failed"),
            )
            if created:
                newly_queued.append(job)
            else:
                already_queued += 1

        self._send_json(
            {
                "queued": len(newly_queued),
                "alreadyQueued": already_queued,
                "totalSelected": len(candidates),
                "jobs": newly_queued[:20],
            },
            HTTPStatus.ACCEPTED,
        )

    def _handle_cancel_jobs(self, body: dict) -> None:
        slug = (body.get("slug") or "").strip() or None
        job_id = (body.get("jobId") or "").strip() or None
        cancelled = JOBS.cancel_queued(slug=slug, job_id=job_id)
        self._send_json({
            "cancelled": cancelled,
            "activeJobs": JOBS.active_count(),
            "queuedJobs": JOBS.queued_count(),
        })

    def _handle_update_settings(self, body: dict) -> None:
        cfg = tool.load_config()
        if "keepOriginal" in body:
            cfg["keepOriginal"] = bool(body["keepOriginal"])
        if "outputFormat" in body:
            fmt = str(body["outputFormat"] or "").strip().lower()
            if fmt == "jpg":
                fmt = "jpeg"
            if fmt not in ("webp", "jpeg"):
                self._send_json({"error": "outputFormat 仅支持 webp 或 jpeg"}, HTTPStatus.BAD_REQUEST)
                return
            cfg["outputFormat"] = fmt
        if "outputQuality" in body:
            try:
                q = int(body["outputQuality"])
            except (TypeError, ValueError):
                self._send_json({"error": "outputQuality 必须是整数"}, HTTPStatus.BAD_REQUEST)
                return
            cfg["outputQuality"] = max(60, min(95, q))
        tool.save_config(cfg)
        self._send_json({
            "settings": build_storage_settings(cfg),
            "storage": compute_storage_stats(),
        })

    def _handle_clear_orig(self, body: dict) -> None:
        slug = (body.get("slug") or "").strip()
        deleted_bytes = 0
        deleted_files = 0
        targets: list[Path] = []
        if slug:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}", slug):
                self._send_json({"error": "非法 slug"}, HTTPStatus.BAD_REQUEST)
                return
            targets.append((OUTPUT_ROOT / slug / ".orig").resolve())
        elif OUTPUT_ROOT.is_dir():
            for manga_dir in OUTPUT_ROOT.iterdir():
                if manga_dir.is_dir() and not manga_dir.name.startswith("."):
                    cand = (manga_dir / ".orig").resolve()
                    if cand.is_dir():
                        targets.append(cand)

        for target in targets:
            if not target.is_relative_to(OUTPUT_ROOT) or target.name != ".orig" or not target.is_dir():
                continue
            b, f = _dir_size_and_files(target)
            shutil.rmtree(target, ignore_errors=True)
            deleted_bytes += b
            deleted_files += f

        self._send_json({
            "deletedBytes": deleted_bytes,
            "deletedFiles": deleted_files,
            "storage": compute_storage_stats(),
        })

    def _handle_delete_chapters(self, body: dict) -> None:
        slug = (body.get("slug") or "").strip()
        keys = body.get("keys")
        if not slug or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}", slug):
            self._send_json({"error": "非法漫画标识"}, HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(keys, list) or not keys:
            self._send_json({"error": "请指定要清理的章节列表"}, HTTPStatus.BAD_REQUEST)
            return

        cfg = tool.load_config()
        state = tool.load_state(cfg)
        entry = state.get("manga", {}).get(slug)
        if not entry:
            self._send_json({"error": f"未找到漫画 {slug}"}, HTTPStatus.NOT_FOUND)
            return

        active = JOBS.active_map()
        chapters_by_key = {c["key"]: c for c in build_chapters_list(slug, entry)}
        deleted_chapters = 0
        deleted_bytes = 0
        skipped_active = 0

        with tool.STATE_LOCK:
            local_chapters = entry.setdefault("chapters", {})
            for raw_key in keys:
                ch_key = str(raw_key or "").strip()
                if not ch_key:
                    continue
                if (slug, ch_key) in active:
                    skipped_active += 1
                    continue
                ch_info = chapters_by_key.get(ch_key)
                rec = local_chapters.get(ch_key)
                ch_name = (ch_info or {}).get("name") or (rec or {}).get("name") or ch_key
                out_dir = _resolve_output_dir(slug, ch_name, rec)
                orig_dir = tool.chapter_orig_dir(slug, ch_name).resolve()
                removed_any = False

                if out_dir and out_dir.is_relative_to(OUTPUT_ROOT) and out_dir.is_dir():
                    b, _ = _dir_size_and_files(out_dir)
                    shutil.rmtree(out_dir, ignore_errors=True)
                    deleted_bytes += b
                    removed_any = True
                if orig_dir.is_relative_to(OUTPUT_ROOT) and orig_dir.is_dir():
                    b, _ = _dir_size_and_files(orig_dir)
                    shutil.rmtree(orig_dir, ignore_errors=True)
                    deleted_bytes += b
                    removed_any = True
                if ch_key in local_chapters:
                    local_chapters.pop(ch_key, None)
                    removed_any = True
                if removed_any:
                    deleted_chapters += 1

            tool.save_state(state)

        self._send_json({
            "deletedChapters": deleted_chapters,
            "deletedBytes": deleted_bytes,
            "skippedActive": skipped_active,
            "storage": compute_storage_stats(),
        })


def run_server(host: str = "0.0.0.0", port: int = 17864, pin: str = "") -> None:
    # 启动时确保 state.json 迁移完成
    cfg = tool.load_config()
    tool.load_state(cfg)
    lan_enabled = host in ("0.0.0.0", "::", "")
    clean_pin = (pin or "").strip()
    SERVER_INFO["host"] = host
    SERVER_INFO["port"] = port
    SERVER_INFO["lanEnabled"] = lan_enabled
    SERVER_INFO["pin"] = clean_pin
    SERVER_INFO["pinEnabled"] = bool(clean_pin)

    server = ThreadingHTTPServer((host, port), Manga18Handler)
    print("manga18 网页服务已启动：", flush=True)
    print(f"  本机访问：http://127.0.0.1:{port}", flush=True)
    if lan_enabled:
        hosts = detect_lan_hosts()
        if hosts:
            for item in hosts:
                print(f"  手机局域网访问：http://{item}:{port}", flush=True)
        else:
            print(f"  局域网已开放（监听 0.0.0.0:{port}，请在系统设置查看本机 Wi-Fi IP）", flush=True)
        ts_hosts = detect_remote_hosts()
        for item in ts_hosts:
            print(f"  跨网远程访问（Tailscale）：http://{item}:{port}", flush=True)
    if clean_pin:
        print("  访问保护：已开启远程访问口令（本机 127.0.0.1 免密，异地/公网需口令）", flush=True)
    print("按 Ctrl+C 停止服务。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务…")
    finally:
        server.server_close()


def main() -> None:
    cfg = tool.load_config()
    parser = argparse.ArgumentParser(description="manga18 本地网页服务（支持同局域网/跨网手机访问）")
    parser.add_argument("--host", default="", help="手动指定监听地址（覆盖 --lan / --local-only）")
    parser.add_argument("--lan", action="store_true", help="开放同一局域网访问（监听 0.0.0.0）")
    parser.add_argument("--local-only", action="store_true", help="仅允许本机访问（监听 127.0.0.1）")
    parser.add_argument("--port", type=int, default=17864, help="监听端口（默认 17864）")
    parser.add_argument("--pin", default="", help="可选远程访问口令（也可在 config.json 设 webPin 或环境变量 MANGA18_WEB_PIN）")
    args = parser.parse_args()

    if args.host:
        host = args.host
    elif args.local_only:
        host = "127.0.0.1"
    elif args.lan:
        host = "0.0.0.0"
    else:
        host = "0.0.0.0" if cfg.get("lanAccess", True) else "127.0.0.1"

    pin = args.pin or os.environ.get("MANGA18_WEB_PIN", "") or str(cfg.get("webPin") or "")
    run_server(host, args.port, pin=pin)


if __name__ == "__main__":
    main()
