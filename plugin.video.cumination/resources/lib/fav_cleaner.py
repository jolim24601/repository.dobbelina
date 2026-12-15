"""Broken favorites scanner and cleaner for Cumination."""

import datetime
import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    requests = None

from urllib import error as urllib_error
from urllib import request as urllib_request

MAX_WORKERS = 6
MAX_PER_HOST = 2
REQUEST_TIMEOUT = 10
MAX_READ_BYTES = 32768
MAX_AUTO_BACKUPS = 5

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Cloudflare / anti-bot challenge markers -- treated as dead/unplayable.
CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "cf_chl_opt",
    "challenges.cloudflare.com",
    "just a moment...",
    "checking your browser",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "ddos-guard",
    "verify you are human",
)

# Unambiguous "video deleted" phrases in HTML body (case-insensitive).
SOFT_404_BODY_PHRASES = (
    "this video has been deleted",
    "this video has been removed",
    "video has been deleted",
    "video has been removed",
    "video was deleted",
    "video was removed",
    "video is no longer available",
    "this video is no longer available",
    "this video is unavailable",
    "video not found",
    "sorry, this video was deleted",
    "the video you are looking for is not found",
    "the requested video could not be found",
    "this media is no longer available",
)

# Unambiguous 404 phrases inside <title>...</title> (case-insensitive).
SOFT_404_TITLE_PHRASES = (
    "404 not found",
    "error 404",
    "404 error",
    "page not found",
    "video not found",
    "not found -",
    "404 -",
)

TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
TAG_RE = re.compile(r"\[/?(?:COLOR|B|I)[^\]]*\]", re.IGNORECASE)
DEAD_STATUS_CODES = (404, 410)
DEAD_REDIRECT_PATHS = ("/404", "/404.html", "/404.php", "/not-found", "/notfound", "/error/404")


def strip_kodi_tags(text):
    return TAG_RE.sub("", text or "").strip()


def _extract_title(html_text):
    match = TITLE_RE.search(html_text)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip().lower()


def analyze_html(html_text, final_url=""):
    """Inspect an HTTP 200 HTML snippet for dead / blocked / soft-404 signals.

    Returns (status, reason) where status is 'dead' or 'ok'.
    """
    lower = html_text.lower()
    for marker in CHALLENGE_MARKERS:
        if marker in lower:
            return "dead", "bot_challenge"

    final_path = urlparse(final_url).path.rstrip("/").lower() if final_url else ""
    if final_path in DEAD_REDIRECT_PATHS:
        return "dead", "redirect_404"

    title = _extract_title(html_text)
    if title:
        for phrase in SOFT_404_TITLE_PHRASES:
            if phrase in title:
                return "dead", "soft_404_title"

    for phrase in SOFT_404_BODY_PHRASES:
        if phrase in lower:
            return "dead", "soft_404_body"

    return "ok", "http_200"


def _fetch_url_requests(url, user_agent, timeout):
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    resp = None
    try:
        resp = requests.get(
            url,
            headers=headers,
            timeout=timeout,
            allow_redirects=True,
            stream=True,
        )
        code = resp.status_code
        final_url = resp.url or url
        content_type = (resp.headers.get("Content-Type") or "").lower()

        if code in DEAD_STATUS_CODES:
            return code, final_url, content_type, ""

        if code != 200:
            return code, final_url, content_type, ""

        if content_type and not any(
            t in content_type for t in ("text/html", "application/xhtml", "text/plain")
        ):
            return code, final_url, content_type, ""

        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=8192):
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total >= MAX_READ_BYTES:
                break
        body = b"".join(chunks).decode("utf-8", errors="ignore")
        return code, final_url, content_type, body
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


def _fetch_url_urllib(url, user_agent, timeout):
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    req = urllib_request.Request(url, headers=headers)
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            final_url = resp.geturl() or url
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if code != 200:
                return code, final_url, content_type, ""
            if content_type and not any(
                t in content_type for t in ("text/html", "application/xhtml", "text/plain")
            ):
                return code, final_url, content_type, ""
            body = resp.read(MAX_READ_BYTES).decode("utf-8", errors="ignore")
            return code, final_url, content_type, body
    except urllib_error.HTTPError as e:
        return e.code, url, "", ""


def fetch_url(url, user_agent=DEFAULT_USER_AGENT, timeout=REQUEST_TIMEOUT):
    if requests is not None:
        return _fetch_url_requests(url, user_agent, timeout)
    return _fetch_url_urllib(url, user_agent, timeout)


def check_favorite(
    row,
    sites_by_name,
    all_custom_sites,
    host_semaphores,
    user_agent=DEFAULT_USER_AGENT,
    timeout=REQUEST_TIMEOUT,
    fetcher=None,
    cancel_event=None,
):
    """Check a single favorite row.

    row: dict with keys rowid, name, url, mode, image, duration, quality.
    Returns dict: {'row': row, 'status': 'ok'|'dead'|'skipped'|'uncertain', 'reason': str}
    """
    if cancel_event is not None and cancel_event.is_set():
        return {"row": row, "status": "skipped", "reason": "canceled"}

    mode = (row.get("mode") or "").strip()
    url = (row.get("url") or "").strip()
    site_name = mode.split(".")[0] if "." in mode else mode

    if not site_name:
        return {"row": row, "status": "skipped", "reason": "unknown_mode"}

    site_obj = sites_by_name.get(site_name)
    if site_obj is None:
        # Don't delete favorites belonging to installed (possibly disabled) custom sites
        if site_name in all_custom_sites:
            return {"row": row, "status": "skipped", "reason": "disabled_custom_site"}
        return {"row": row, "status": "dead", "reason": "removed_site"}

    if getattr(site_obj, "webcam", False):
        return {"row": row, "status": "skipped", "reason": "webcam_site"}

    if not url or not url.lower().startswith(("http://", "https://")):
        return {"row": row, "status": "skipped", "reason": "non_http_url"}

    if "$$" in url:
        return {"row": row, "status": "skipped", "reason": "compound_url"}

    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if not host:
        return {"row": row, "status": "skipped", "reason": "invalid_url"}

    sem = host_semaphores[host]
    fetch_fn = fetcher or fetch_url
    code = None
    final_url = url
    content_type = ""
    body = ""
    last_exc = None

    with sem:
        for attempt in range(2):
            if cancel_event is not None and cancel_event.is_set():
                return {"row": row, "status": "skipped", "reason": "canceled"}
            try:
                code, final_url, content_type, body = fetch_fn(url, user_agent, timeout)
                last_exc = None
                if code == 429 and attempt == 0:
                    time.sleep(1.5)
                    continue
                break
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.5)
                    continue

    if last_exc is not None:
        return {"row": row, "status": "dead", "reason": "network_error:{}".format(type(last_exc).__name__)}

    if code == 429:
        # Keep rate-limited items so scanning a big list from one live site doesn't wipe healthy videos
        return {"row": row, "status": "uncertain", "reason": "http_429"}

    if code == 200:
        if body:
            status, reason = analyze_html(body, final_url)
            return {"row": row, "status": status, "reason": reason}
        return {"row": row, "status": "ok", "reason": "http_200"}

    # Aggressive cleanup: 403 (Cloudflare/blocked), 404, 410, 451, 5xx, etc. -> remove
    return {"row": row, "status": "dead", "reason": "http_{}".format(code)}


def load_favorites(favoritesdb):
    conn = sqlite3.connect(favoritesdb)
    conn.text_factory = str
    c = conn.cursor()
    c.execute("SELECT rowid, name, url, mode, image, duration, quality FROM favorites ORDER BY rowid")
    rows = [
        {
            "rowid": r[0],
            "name": r[1],
            "url": r[2],
            "mode": r[3],
            "image": r[4],
            "duration": r[5] or "",
            "quality": r[6] or "",
        }
        for r in c.fetchall()
    ]
    custom_sites = set()
    try:
        c.execute("SELECT 'custom_' || name || '_by_' || author FROM custom_sites")
        custom_sites = {r[0] for r in c.fetchall()}
    except sqlite3.Error:
        pass
    conn.close()
    return rows, custom_sites


def save_auto_backup(rows, backup_dir, max_backups=MAX_AUTO_BACKUPS, categories_map=None):
    """Save an uncompressed JSON backup of all favorites before deleting anything."""
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    filename = "cumination-favorites_pre-clean_{}.bak".format(stamp)
    backup_path = os.path.join(backup_dir, filename)
    cat_map = categories_map or {}

    data = [
        {
            "name": r["name"],
            "url": r["url"],
            "mode": r["mode"],
            "img": r["image"],
            "duration": r["duration"],
            "quality": r["quality"],
            "categories": cat_map.get(r["url"], []),
        }
        for r in rows
    ]
    backup_content = {
        "meta": {"type": "cumination-favorites", "version": 1, "datetime": stamp},
        "data": data,
    }
    with open(backup_path, "w", encoding="utf-8") as fh:
        json.dump(backup_content, fh)

    # Prune oldest pre-clean backups beyond max_backups
    existing = sorted(
        f
        for f in os.listdir(backup_dir)
        if f.startswith("cumination-favorites_pre-clean_") and f.endswith(".bak")
    )
    while len(existing) > max_backups:
        oldest = existing.pop(0)
        try:
            os.remove(os.path.join(backup_dir, oldest))
        except OSError:
            pass

    return backup_path


def delete_favorites_by_rowids(favoritesdb, rowids):
    if not rowids:
        return 0
    conn = sqlite3.connect(favoritesdb)
    c = conn.cursor()
    placeholders = ",".join("?" for _ in rowids)
    c.execute("SELECT url FROM favorites WHERE rowid IN ({})".format(placeholders), tuple(rowids))
    urls = [r[0] for r in c.fetchall()]
    c.execute("DELETE FROM favorites WHERE rowid IN ({})".format(placeholders), tuple(rowids))
    deleted = c.rowcount
    if urls:
        u_placeholders = ",".join("?" for _ in urls)
        try:
            c.execute("DELETE FROM favorite_categories WHERE url IN ({})".format(u_placeholders), tuple(urls))
            c.execute("DELETE FROM favorite_meta_sync WHERE url IN ({})".format(u_placeholders), tuple(urls))
        except sqlite3.Error:
            pass
    conn.commit()
    conn.close()
    return deleted


def scan_and_clean_favorites(
    favoritesdb,
    sites_by_name,
    backup_dir,
    user_agent=DEFAULT_USER_AGENT,
    timeout=REQUEST_TIMEOUT,
    max_workers=MAX_WORKERS,
    progress_cb=None,
    is_canceled_cb=None,
    fetcher=None,
):
    """Scan all favorites concurrently, save a backup, and remove clearly dead links.

    Returns a report dict:
      {
        'canceled': bool,
        'total': int,
        'checked': int,
        'ok': int,
        'removed': list[dict],
        'skipped': int,
        'uncertain': int,
        'backup_path': str | None,
      }
    """
    rows, all_custom_sites = load_favorites(favoritesdb)
    total = len(rows)
    report = {
        "canceled": False,
        "total": total,
        "checked": 0,
        "ok": 0,
        "removed": [],
        "skipped": 0,
        "uncertain": 0,
        "backup_path": None,
    }
    if total == 0:
        return report

    host_semaphores = defaultdict(lambda: threading.Semaphore(MAX_PER_HOST))
    cancel_event = threading.Event()
    dead_results = []
    canceled = False

    with ThreadPoolExecutor(max_workers=min(max_workers, max(1, total))) as pool:
        future_map = {
            pool.submit(
                check_favorite,
                row,
                sites_by_name,
                all_custom_sites,
                host_semaphores,
                user_agent,
                timeout,
                fetcher,
                cancel_event,
            ): row
            for row in rows
        }

        for future in as_completed(future_map):
            if is_canceled_cb and is_canceled_cb():
                canceled = True
                cancel_event.set()
                for pending in future_map:
                    pending.cancel()
                break

            res = future.result()
            report["checked"] += 1
            status = res["status"]
            if status == "dead":
                dead_results.append(res)
            elif status == "ok":
                report["ok"] += 1
            elif status == "skipped":
                report["skipped"] += 1
            else:
                report["uncertain"] += 1

            if progress_cb:
                progress_cb(report["checked"], total, len(dead_results))

    if canceled:
        report["canceled"] = True
        return report

    if dead_results:
        cat_map = {}
        try:
            from resources.lib import fav_categories
            cat_map = fav_categories.get_all_categories_map(favoritesdb)
        except Exception:
            pass
        report["backup_path"] = save_auto_backup(rows, backup_dir, categories_map=cat_map)
        rowids = [res["row"]["rowid"] for res in dead_results]
        delete_favorites_by_rowids(favoritesdb, rowids)
        report["removed"] = dead_results

    return report


def format_report_text(report):
    lines = [
        "Scanned: {} favorites".format(report["total"]),
        "Healthy: {}".format(report["ok"]),
        "Removed: {}".format(len(report["removed"])),
        "Skipped (webcams / non-HTTP / custom): {}".format(report["skipped"]),
        "Rate-limited / kept (HTTP 429): {}".format(report["uncertain"]),
    ]
    if report["backup_path"]:
        lines.append("")
        lines.append("Safety backup saved to:")
        lines.append(report["backup_path"])
        lines.append("(Restore anytime from Settings -> Favorites/Keywords -> Restore auto-backup)")

    if report["removed"]:
        lines.append("")
        lines.append("Removed favorites:")
        for item in report["removed"]:
            title = strip_kodi_tags(item["row"]["name"]) or item["row"]["url"]
            lines.append("- {} ({})".format(title, item["reason"]))
    else:
        lines.append("")
        lines.append("No clearly broken links were found.")

    return "[CR]".join(lines)
