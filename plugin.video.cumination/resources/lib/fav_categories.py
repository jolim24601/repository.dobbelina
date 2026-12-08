"""Automatic metadata-based categorization for Cumination favorites.

Extracts categories/tags from video page HTML (JSON-LD, OpenGraph video:tag,
rel="tag", /category/ & /tag/ links, meta keywords) with a fast title-based
fallback for Cloudflare-protected or non-HTML pages. Stores multi-category
mappings in favorites.db without requiring manual tagging.
"""

import datetime
import html as html_module
import json
import re
import sqlite3
import threading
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
MAX_READ_BYTES = 131072  # 128 KB covers <head> + video info/tags block
MAX_TAGS_PER_VIDEO = 10

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "cf_chl_opt",
    "just a moment...",
    "checking your browser",
    "attention required! | cloudflare",
    "ddos-guard",
    "verify you are human",
)

# Generic SEO / UI boilerplate words that should never become category folders
STOP_TAGS = frozenset((
    "porn", "porno", "pornhub", "xvideos", "xhamster", "xnxx", "redtube", "youporn",
    "spankbang", "eporner", "txxx", "tube", "tube8", "sex", "sex video", "sex videos",
    "porn video", "porn videos", "free porn", "free sex", "free", "free video",
    "free videos", "video", "videos", "xxx", "xxx video", "xxx videos", "adult",
    "adult video", "adult videos", "nsfw", "18+", "hd", "hd porn", "hd video",
    "hd videos", "full hd", "fhd", "4k", "uhd", "1080p", "720p", "480p", "60fps",
    "watch", "watch online", "online", "stream", "streaming", "download", "movies",
    "movie", "clip", "clips", "hot", "hot sex", "best", "top", "new", "latest",
    "popular", "trending", "featured", "recommended", "all", "all categories",
    "categories", "category", "tags", "tag", "home", "more", "login", "sign up",
    "register", "upload", "search", "channels", "models", "pornstars", "pornstar",
    "verified", "verified amateurs", "verified models", "verified couples",
    "community", "exclusive", "premium", "full video", "full movie", "scene",
    "episode", "part 1", "part 2", "uncensored", "erotic", "sexy", "nude",
    "naked", "girls", "girl", "woman", "women", "man", "men", "guy", "guys",
    "fuck", "fucking", "fucked", "dick", "cock", "pussy", "cum", "ass",
))

# Canonical display names & common synonym/plural normalization
CANONICAL_MAP = {
    "milf": "MILF",
    "milfs": "MILF",
    "pov": "POV",
    "bbw": "BBW",
    "bbc": "BBC",
    "bwc": "BWC",
    "bdsm": "BDSM",
    "dp": "DP",
    "jav": "JAV",
    "vr": "VR",
    "asmr": "ASMR",
    "joi": "JOI",
    "celeb": "Celebrity",
    "celebrities": "Celebrity",
    "amateurs": "Amateur",
    "asians": "Asian",
    "latinas": "Latina",
    "ebony": "Ebony",
    "blondes": "Blonde",
    "brunettes": "Brunette",
    "redheads": "Redhead",
    "ginger": "Redhead",
    "teens": "Teen",
    "matures": "Mature",
    "cougars": "Cougar",
    "lesbians": "Lesbian",
    "threesomes": "Threesome",
    "foursomes": "Foursome",
    "orgies": "Orgy",
    "gangbangs": "Gangbang",
    "creampies": "Creampie",
    "cream pie": "Creampie",
    "blowjobs": "Blowjob",
    "bj": "Blowjob",
    "handjobs": "Handjob",
    "footjobs": "Footjob",
    "titjobs": "Titjob",
    "titfuck": "Titjob",
    "deepthroats": "Deepthroat",
    "deep throat": "Deepthroat",
    "facials": "Facial",
    "cumshots": "Cumshot",
    "cum shot": "Cumshot",
    "big boobs": "Big Tits",
    "big breasts": "Big Tits",
    "huge tits": "Big Tits",
    "huge boobs": "Big Tits",
    "busty": "Big Tits",
    "small boobs": "Small Tits",
    "tiny tits": "Small Tits",
    "big butt": "Big Ass",
    "big booty": "Big Ass",
    "pawg": "Big Ass",
    "anal sex": "Anal",
    "double penetration": "DP",
    "interracial": "Interracial",
    "compilations": "Compilation",
    "homemade": "Homemade",
    "solo female": "Solo",
    "masturbation": "Solo",
    "squirt": "Squirting",
    "squirting": "Squirting",
    "cosplay": "Cosplay",
    "hentai": "Hentai",
    "anime": "Hentai",
    "cartoon": "Cartoon",
    "massage": "Massage",
    "public": "Public",
    "outdoor": "Outdoor",
    "outdoors": "Outdoor",
    "lingerie": "Lingerie",
    "stockings": "Stockings",
    "fetish": "Fetish",
    "feet": "Feet",
    "foot fetish": "Feet",
    "roleplay": "Roleplay",
    "stepmom": "Stepmom",
    "step mom": "Stepmom",
    "stepsister": "Stepsister",
    "step sister": "Stepsister",
    "casting": "Casting",
    "audition": "Casting",
    "rough": "Rough",
    "hardcore": "Hardcore",
    "softcore": "Softcore",
    "romantic": "Romantic",
    "sensual": "Romantic",
    "babes": "Babe",
    "petite": "Petite",
    "curvy": "Curvy",
    "chubby": "Curvy",
    "pregnant": "Pregnant",
    "tattoo": "Tattooed",
    "tattoos": "Tattooed",
    "webcam": "Webcam",
    "webcams": "Webcam",
    "cam": "Webcam",
    "vintage": "Vintage",
    "classic": "Vintage",
    "japanese": "Japanese",
    "korean": "Korean",
    "indian": "Indian",
    "russian": "Russian",
    "german": "German",
    "french": "French",
    "italian": "Italian",
    "british": "British",
    "brazilian": "Brazilian",
    "czech": "Czech",
    "spanish": "Spanish",
    "arab": "Arab",
    "college": "College",
    "office": "Office",
    "nurse": "Nurse",
    "teacher": "Teacher",
    "maid": "Maid",
    "uniform": "Uniform",
    "latex": "Latex",
    "leather": "Leather",
    "bondage": "BDSM",
    "femdom": "Femdom",
    "cuckold": "Cuckold",
    "swinger": "Swingers",
    "swingers": "Swingers",
    "babe": "Babe",
    "blonde": "Blonde",
    "brunette": "Brunette",
    "redhead": "Redhead",
    "asian": "Asian",
    "latina": "Latina",
    "amateur": "Amateur",
    "mature": "Mature",
    "lesbian": "Lesbian",
    "threesome": "Threesome",
    "orgy": "Orgy",
    "gangbang": "Gangbang",
    "creampie": "Creampie",
    "blowjob": "Blowjob",
    "handjob": "Handjob",
    "footjob": "Footjob",
    "titjob": "Titjob",
    "deepthroat": "Deepthroat",
    "facial": "Facial",
    "cumshot": "Cumshot",
    "big tits": "Big Tits",
    "small tits": "Small Tits",
    "big ass": "Big Ass",
    "anal": "Anal",
    "compilation": "Compilation",
    "solo": "Solo",
    "cougar": "Cougar",
    "teen": "Teen",
}

# Precompile title fallback patterns from CANONICAL_MAP (word-boundary matched)
_TITLE_KEYWORDS = sorted(CANONICAL_MAP.keys(), key=len, reverse=True)
_TITLE_PATTERNS = [
    (re.compile(r"\b" + re.escape(kw) + r"\b", re.IGNORECASE), CANONICAL_MAP[kw])
    for kw in _TITLE_KEYWORDS
    if len(kw) >= 3
]

_KODI_TAG_RE = re.compile(r"\[/?(?:COLOR|B|I)[^\]]*\]", re.IGNORECASE)
_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_META_TAG_RE = re.compile(r"<meta\b[^>]+>", re.IGNORECASE)
_ATTR_RE = re.compile(r'([a-zA-Z_:.-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_TAG_LINK_RE = re.compile(
    r'<a\b[^>]*?(?:rel=["\'][^"\']*\btag\b[^"\']*["\']|href=["\'][^"\']*/(?:categor(?:y|ies)|tags?|genres?)/[^"\']+["\'])[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_STRIP_HTML_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_VALID_TAG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9 &'+\-/]{1,28}$")


def ensure_tables(favoritesdb):
    conn = sqlite3.connect(favoritesdb)
    c = conn.cursor()
    try:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS favorite_categories (
                url TEXT NOT NULL,
                category TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'auto',
                PRIMARY KEY (url, category)
            );
            CREATE INDEX IF NOT EXISTS idx_fav_cat_category ON favorite_categories (category);
            CREATE TABLE IF NOT EXISTS favorite_meta_sync (
                url TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                synced_at TEXT NOT NULL
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def normalize_tag(raw, site_host=""):
    if not raw:
        return None
    text = html_module.unescape(str(raw))
    text = _STRIP_HTML_RE.sub(" ", text)
    text = text.strip().strip("#").strip()
    text = _SPACE_RE.sub(" ", text)
    if not text or len(text) < 2 or len(text) > 30:
        return None
    if text.isdigit():
        return None

    low = text.lower()
    if low in STOP_TAGS:
        return None
    if site_host:
        host_base = site_host.lower().replace("www.", "").split(".")[0]
        if host_base and (low == host_base or host_base in low and len(low) <= len(host_base) + 5):
            return None

    if low in CANONICAL_MAP:
        return CANONICAL_MAP[low]

    if not _VALID_TAG_RE.match(text):
        return None

    # Ignore 4+ word SEO phrases (real categories are 1-3 words)
    if len(text.split()) > 3:
        return None

    # Preserve intentional acronyms (2-4 uppercase chars like BBC/POV), else Title Case
    if text.isupper() and 2 <= len(text) <= 4:
        return text
    return " ".join(
        w if (w.isupper() and 2 <= len(w) <= 4) else w.capitalize()
        for w in text.split()
    )


def extract_tags_from_title(title):
    clean = _KODI_TAG_RE.sub("", title or "")
    tags = []
    seen = set()
    for pat, canonical in _TITLE_PATTERNS:
        if pat.search(clean) and canonical not in seen:
            seen.add(canonical)
            tags.append(canonical)
            if len(tags) >= MAX_TAGS_PER_VIDEO:
                break
    return tags


def _parse_meta_attrs(tag_html):
    attrs = {}
    for m in _ATTR_RE.finditer(tag_html):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else m.group(3)
        attrs[key] = val
    return attrs


def _collect_jsonld_items(obj, out_genres, out_keywords):
    if isinstance(obj, list):
        for item in obj:
            _collect_jsonld_items(item, out_genres, out_keywords)
        return
    if not isinstance(obj, dict):
        return
    if "@graph" in obj:
        _collect_jsonld_items(obj["@graph"], out_genres, out_keywords)
    for key, target in (("genre", out_genres), ("keywords", out_keywords)):
        val = obj.get(key)
        if isinstance(val, str):
            target.extend(part.strip() for part in val.split(",") if part.strip())
        elif isinstance(val, list):
            for entry in val:
                if isinstance(entry, str) and entry.strip():
                    target.append(entry.strip())


def extract_tags_from_html(html_text, url="", title=""):
    """Extract clean normalized categories from video HTML.

    Returns (tags: list[str], blocked: bool).
    """
    lower = (html_text or "").lower()
    for marker in CHALLENGE_MARKERS:
        if marker in lower:
            return extract_tags_from_title(title), True

    host = urlparse(url).netloc if url else ""
    tier1_raw = []  # High-signal structured tags (video:tag, JSON-LD genre, rel="tag", category links)
    tier2_raw = []  # Fallback keywords (JSON-LD keywords, meta keywords)

    # 1. JSON-LD VideoObject
    for match in _JSONLD_RE.finditer(html_text):
        blob = match.group(1).strip()
        if not blob:
            continue
        try:
            data = json.loads(blob)
            _collect_jsonld_items(data, tier1_raw, tier2_raw)
        except Exception:
            pass

    # 2. <meta> tags
    for match in _META_TAG_RE.finditer(html_text):
        attrs = _parse_meta_attrs(match.group(0))
        prop = (attrs.get("property") or attrs.get("name") or "").lower()
        content = attrs.get("content") or ""
        if not content:
            continue
        if prop in ("video:tag", "article:tag", "article:section", "og:video:tag"):
            tier1_raw.extend(part.strip() for part in content.split(",") if part.strip())
        elif prop == "keywords":
            tier2_raw.extend(part.strip() for part in content.split(",") if part.strip())

    # 3. Category / tag anchor links (cap raw scan so nav bars don't flood)
    link_hits = []
    for match in _TAG_LINK_RE.finditer(html_text):
        inner = _STRIP_HTML_RE.sub(" ", match.group(1))
        inner = _SPACE_RE.sub(" ", html_module.unescape(inner)).strip()
        if inner and len(inner) <= 30:
            link_hits.append(inner)
    # If there are > 35 links matched, it's probably a giant site-wide nav menu; skip nav noise
    if len(link_hits) <= 35:
        tier1_raw.extend(link_hits)

    tags = []
    seen = set()

    def _add_raw(raw_list):
        for item in raw_list:
            norm = normalize_tag(item, host)
            if norm and norm not in seen:
                seen.add(norm)
                tags.append(norm)
                if len(tags) >= MAX_TAGS_PER_VIDEO:
                    return True
        return False

    _add_raw(tier1_raw)
    if len(tags) < 3:
        _add_raw(tier2_raw)
    if not tags and title:
        _add_raw(extract_tags_from_title(title))

    return tags, False


def _fetch_html(url, user_agent=DEFAULT_USER_AGENT, timeout=REQUEST_TIMEOUT):
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if requests is not None:
        resp = None
        try:
            resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True, stream=True)
            code = resp.status_code
            if code != 200:
                return code, ""
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and not any(t in ctype for t in ("text/html", "application/xhtml")):
                return code, ""
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=8192):
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total >= MAX_READ_BYTES:
                    break
            return code, b"".join(chunks).decode("utf-8", errors="ignore")
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
    else:
        req = urllib_request.Request(url, headers=headers)
        try:
            with urllib_request.urlopen(req, timeout=timeout) as resp:
                code = getattr(resp, "status", None) or resp.getcode()
                if code != 200:
                    return code, ""
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype and not any(t in ctype for t in ("text/html", "application/xhtml")):
                    return code, ""
                return code, resp.read(MAX_READ_BYTES).decode("utf-8", errors="ignore")
        except urllib_error.HTTPError as e:
            return e.code, ""


def _sync_one(row, sites_by_name, host_semaphores, user_agent, timeout, fetcher, cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        return None

    url = (row["url"] or "").strip()
    name = row["name"] or ""
    mode = (row["mode"] or "").strip()
    site_name = mode.split(".")[0] if "." in mode else mode
    site_obj = sites_by_name.get(site_name)

    # Webcam sites get a clean "Webcam" category + title tags without scraping live rooms
    if site_obj is not None and getattr(site_obj, "webcam", False):
        tags = ["Webcam"] + [t for t in extract_tags_from_title(name) if t != "Webcam"]
        return {"url": url, "tags": tags[:MAX_TAGS_PER_VIDEO], "status": "webcam"}

    if not url or not url.lower().startswith(("http://", "https://")) or "$$" in url:
        return {"url": url, "tags": extract_tags_from_title(name), "status": "title_only"}

    host = (urlparse(url).netloc or "").lower()
    if not host:
        return {"url": url, "tags": extract_tags_from_title(name), "status": "title_only"}

    fetch_fn = fetcher or _fetch_html
    with host_semaphores[host]:
        try:
            code, html_text = fetch_fn(url, user_agent, timeout)
        except Exception:
            return {"url": url, "tags": extract_tags_from_title(name), "status": "fallback_error"}

    if code == 200 and html_text:
        tags, blocked = extract_tags_from_html(html_text, url=url, title=name)
        status = "fallback_challenge" if blocked else "ok"
        return {"url": url, "tags": tags, "status": status}

    return {"url": url, "tags": extract_tags_from_title(name), "status": "fallback_http_{}".format(code)}


def sync_favorite_categories(
    favoritesdb,
    sites_by_name,
    resync_all=False,
    user_agent=DEFAULT_USER_AGENT,
    timeout=REQUEST_TIMEOUT,
    max_workers=MAX_WORKERS,
    progress_cb=None,
    is_canceled_cb=None,
    fetcher=None,
):
    """Fetch site metadata for unsynced (or all) favorites and store categories in SQLite."""
    ensure_tables(favoritesdb)

    conn = sqlite3.connect(favoritesdb)
    conn.text_factory = str
    c = conn.cursor()
    c.execute("SELECT rowid, name, url, mode FROM favorites ORDER BY rowid")
    all_rows = [
        {"rowid": r[0], "name": r[1], "url": r[2], "mode": r[3]}
        for r in c.fetchall()
    ]
    already_synced = set()
    if not resync_all:
        c.execute("SELECT url FROM favorite_meta_sync")
        already_synced = {r[0] for r in c.fetchall()}
    conn.close()

    targets = [r for r in all_rows if r["url"] not in already_synced]
    report = {
        "canceled": False,
        "total_favorites": len(all_rows),
        "to_sync": len(targets),
        "synced": 0,
        "tagged_videos": 0,
        "from_site": 0,
        "from_fallback": 0,
        "categories_found": set(),
    }
    if not targets:
        return report

    host_semaphores = defaultdict(lambda: threading.Semaphore(MAX_PER_HOST))
    cancel_event = threading.Event()
    results = []

    with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(targets)))) as pool:
        future_map = {
            pool.submit(
                _sync_one,
                row,
                sites_by_name,
                host_semaphores,
                user_agent,
                timeout,
                fetcher,
                cancel_event,
            ): row
            for row in targets
        }
        for future in as_completed(future_map):
            if is_canceled_cb and is_canceled_cb():
                report["canceled"] = True
                cancel_event.set()
                for pending in future_map:
                    pending.cancel()
                break
            res = future.result()
            if res is None:
                continue
            results.append(res)
            report["synced"] += 1
            if res["tags"]:
                report["tagged_videos"] += 1
                report["categories_found"].update(res["tags"])
            if res["status"] == "ok":
                report["from_site"] += 1
            else:
                report["from_fallback"] += 1
            if progress_cb:
                progress_cb(report["synced"], len(targets), len(report["categories_found"]))

    # Save completed results even if partially synced (unless cancelled with 0 results)
    if results:
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(favoritesdb)
        c = conn.cursor()
        try:
            for res in results:
                url = res["url"]
                # Replace auto tags while preserving any manual tags
                c.execute(
                    "DELETE FROM favorite_categories WHERE url = ? AND source = 'auto'",
                    (url,),
                )
                for tag in res["tags"]:
                    c.execute(
                        "INSERT OR IGNORE INTO favorite_categories (url, category, source) VALUES (?, ?, 'auto')",
                        (url, tag),
                    )
                c.execute(
                    "INSERT OR REPLACE INTO favorite_meta_sync (url, status, synced_at) VALUES (?, ?, ?)",
                    (url, res["status"], now),
                )
            conn.commit()
        finally:
            conn.close()

    return report


def quick_tag_from_title(favoritesdb, url, name):
    """Instantly attach title-derived categories when a user adds a favorite (0 network delay)."""
    tags = extract_tags_from_title(name)
    if not tags:
        return []
    ensure_tables(favoritesdb)
    conn = sqlite3.connect(favoritesdb)
    c = conn.cursor()
    try:
        for tag in tags:
            c.execute(
                "INSERT OR IGNORE INTO favorite_categories (url, category, source) VALUES (?, ?, 'auto')",
                (url, tag),
            )
        conn.commit()
    finally:
        conn.close()
    return tags


def get_category_counts(favoritesdb, custom_sites_enabled=False, sort_by="name"):
    """Return (categories: list[(category, count)], uncategorized_count: int).

    sort_by: 'name' (A-Z, default) or 'count' (most favorites first).
    """
    ensure_tables(favoritesdb)
    conn = sqlite3.connect(favoritesdb)
    conn.text_factory = str
    c = conn.cursor()
    try:
        if custom_sites_enabled:
            vis_filter = (
                "substr(f.mode, 1, instr(f.mode, '.') - 1) NOT IN "
                "(SELECT 'custom_' || cs.name || '_by_' || cs.author FROM custom_sites cs WHERE IFNULL(cs.enabled, 1) != 1)"
            )
        else:
            vis_filter = "f.mode NOT LIKE 'custom_%'"

        if sort_by == "count":
            order_clause = "cnt DESC, fc.category COLLATE NOCASE ASC"
        else:
            order_clause = "fc.category COLLATE NOCASE ASC"

        c.execute(
            """
            SELECT fc.category, COUNT(DISTINCT f.url) AS cnt
            FROM favorite_categories fc
            JOIN favorites f ON f.url = fc.url
            WHERE {}
            GROUP BY fc.category
            ORDER BY {}
            """.format(vis_filter, order_clause)
        )
        categories = c.fetchall()

        c.execute(
            """
            SELECT COUNT(*)
            FROM favorites f
            WHERE {}
              AND NOT EXISTS (SELECT 1 FROM favorite_categories fc WHERE fc.url = f.url)
            """.format(vis_filter)
        )
        uncategorized = c.fetchone()[0]
        return categories, uncategorized
    finally:
        conn.close()


def get_categories_for_url(favoritesdb, url):
    ensure_tables(favoritesdb)
    conn = sqlite3.connect(favoritesdb)
    conn.text_factory = str
    c = conn.cursor()
    try:
        c.execute(
            "SELECT category FROM favorite_categories WHERE url = ? ORDER BY category COLLATE NOCASE",
            (url,),
        )
        return [r[0] for r in c.fetchall()]
    finally:
        conn.close()


def set_categories_for_url(favoritesdb, url, categories):
    ensure_tables(favoritesdb)
    conn = sqlite3.connect(favoritesdb)
    c = conn.cursor()
    try:
        c.execute("DELETE FROM favorite_categories WHERE url = ?", (url,))
        for cat in categories:
            cat = cat.strip()
            if cat:
                c.execute(
                    "INSERT OR IGNORE INTO favorite_categories (url, category, source) VALUES (?, ?, 'manual')",
                    (url, cat),
                )
        conn.commit()
    finally:
        conn.close()


def get_all_categories_map(favoritesdb):
    """Return {url: [category, ...]} for backup serialization."""
    ensure_tables(favoritesdb)
    conn = sqlite3.connect(favoritesdb)
    conn.text_factory = str
    c = conn.cursor()
    try:
        c.execute("SELECT url, category FROM favorite_categories ORDER BY category COLLATE NOCASE")
        mapping = defaultdict(list)
        for url, cat in c.fetchall():
            mapping[url].append(cat)
        return dict(mapping)
    finally:
        conn.close()


def delete_categories_for_urls(favoritesdb, urls):
    if not urls:
        return
    ensure_tables(favoritesdb)
    conn = sqlite3.connect(favoritesdb)
    c = conn.cursor()
    try:
        placeholders = ",".join("?" for _ in urls)
        c.execute("DELETE FROM favorite_categories WHERE url IN ({})".format(placeholders), tuple(urls))
        c.execute("DELETE FROM favorite_meta_sync WHERE url IN ({})".format(placeholders), tuple(urls))
        conn.commit()
    finally:
        conn.close()


def format_sync_report(report):
    lines = [
        "Total favorites: {}".format(report["total_favorites"]),
        "Scanned this run: {}".format(report["synced"]),
        "Videos categorized: {}".format(report["tagged_videos"]),
        "  - From site metadata: {}".format(report["from_site"]),
        "  - From title/webcam fallback: {}".format(report["from_fallback"]),
        "Distinct categories found: {}".format(len(report["categories_found"])),
    ]
    if report["canceled"]:
        lines.append("")
        lines.append("Cancelled early (progress so far was saved).")
    return "[CR]".join(lines)
