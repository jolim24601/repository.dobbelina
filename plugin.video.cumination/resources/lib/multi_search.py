"""Parallel Multi-Site Search across major Cumination sites.

Invokes each selected site's existing Search(url, keyword) inside a thread-local
capture buffer so we never duplicate site scrapers and automatically inherit
every site's parser, Min Video Length filter, Favorites, Recently Played, and
double-tap Next/Previous video skipping.
"""

import html as html_module
import json
import queue
import re
import threading
import time
from urllib.parse import quote_plus, urlparse

from kodi_six import xbmc

from resources.lib import basics, fav_categories, site_loader, utils
from resources.lib.url_dispatcher import URL_Dispatcher

url_dispatcher = URL_Dispatcher("multisearch")

MAX_WORKERS = 8
MAX_RESULTS_PER_SITE = 20
SEARCH_DEADLINE = 8.0

# Ordered list of (site_id, display_name, search_mode, search_base_url)
SEARCH_SITES = (
    ("pornhub", "PornHub", "pornhub.Search", "https://www.pornhub.com/video/search?search="),
    ("xvideos", "xVideos", "xvideos.Search", "https://www.xvideos.com/?typef=straight&k="),
    ("xhamster", "xHamster", "xhamster.Search", "https://xhamster.com/search/"),
    ("spankbang", "SpankBang", "spankbang.Search", "https://spankbang.party/s/"),
    ("eporner", "Eporner", "eporner.Search", "https://www.eporner.com/search/"),
    ("porntrex", "PornTrex", "porntrex.PTSearch", "https://www.porntrex.com/search/"),
    ("xnxx", "XNXX", "xnxx.Search", "https://www.xnxx.com/search/"),
    ("tnaflix", "T'nAflix", "tnaflix.Search", "https://www.tnaflix.com/search.php?what="),
    ("hqporner", "HQPorner", "hqporner.Search", "https://hqporner.com/?q="),
    ("txxx", "TXXX", "txxx.Search", "https://txxx.com/search."),
    ("missav", "MissAV", "missav.Search", "https://missav123.com/en/search/"),
    ("javguru", "JavGuru", "javguru.Search", "https://jav.guru/?s="),
    ("blackedjav", "BlackedJAV", "blackedjav.Search", "https://blackedjav.com/?s="),
    ("ltxjav", "LtxJav", "ltxjav.Search", "https://ltxjav.com/search?q="),
)

SEARCH_SITES_BY_ID = {entry[0]: entry for entry in SEARCH_SITES}


DEFAULT_SITE_IDS = (
    "pornhub", "xvideos", "xhamster", "spankbang", "eporner",
    "porntrex", "xnxx", "tnaflix", "hqporner", "txxx", "missav",
)


def get_selected_site_ids():
    raw = (basics.get_setting("multi_search_sites") or "").strip()
    if not raw:
        return list(DEFAULT_SITE_IDS)
    chosen = [sid for sid in raw.split(",") if sid in SEARCH_SITES_BY_ID]
    return chosen if chosen else list(DEFAULT_SITE_IDS)


def interleave_site_results(per_site_items, max_per_site=MAX_RESULTS_PER_SITE):
    """Interleave results round-robin across sites, deduplicating by URL."""
    trimmed = [
        (site_title, items[:max_per_site])
        for site_title, items in per_site_items
        if items
    ]
    if not trimmed:
        return []

    merged = []
    seen_urls = set()
    max_len = max(len(items) for _, items in trimmed)
    for idx in range(max_len):
        for site_title, items in trimmed:
            if idx < len(items):
                item = items[idx]
                url = item.get("url")
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    merged.append((site_title, item))
    return merged


def _search_single_site(entry, keyword):
    site_id, site_title, search_mode, base_url = entry
    basics.start_capture()
    try:
        URL_Dispatcher.dispatch(search_mode, {"url": base_url, "keyword": keyword})
        items = basics.stop_capture()
        return site_id, site_title, items, None
    except Exception as exc:
        basics.stop_capture()
        return site_id, site_title, [], str(exc)


def run_parallel_search(
    keyword,
    site_ids=None,
    progress_cb=None,
    is_canceled_cb=None,
    runner=None,
    deadline_sec=SEARCH_DEADLINE,
):
    """Search across all selected sites concurrently with a hard non-blocking deadline."""
    selected_ids = site_ids if site_ids is not None else get_selected_site_ids()
    entries = [SEARCH_SITES_BY_ID[sid] for sid in selected_ids if sid in SEARCH_SITES_BY_ID]
    if not entries:
        return [], 0, 0

    # Pre-load selected site modules on main thread before fanning out threads
    if runner is None:
        for _, _, search_mode, _ in entries:
            try:
                site_loader.ensure_mode_loaded(search_mode)
            except Exception:
                pass

    exec_fn = runner or _search_single_site
    results_by_id = {}
    completed = 0
    total = len(entries)
    deadline = time.monotonic() + deadline_sec

    work_q = queue.Queue()
    done_q = queue.Queue()
    cancel_evt = threading.Event()
    for entry in entries:
        work_q.put(entry)

    def _worker():
        while not cancel_evt.is_set():
            try:
                entry = work_q.get_nowait()
            except queue.Empty:
                return
            try:
                res = exec_fn(entry, keyword)
            except Exception as exc:
                res = (entry[0], entry[1], [], str(exc))
            done_q.put(res)

    num_workers = min(MAX_WORKERS, max(1, total))
    for _ in range(num_workers):
        t = threading.Thread(target=_worker, daemon=True)
        t.start()

    while completed < total:
        if is_canceled_cb and is_canceled_cb():
            cancel_evt.set()
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            cancel_evt.set()
            break
        try:
            site_id, site_title, items, err = done_q.get(timeout=min(0.2, remaining))
        except queue.Empty:
            continue
        completed += 1
        results_by_id[site_id] = (site_title, items)
        if progress_cb:
            progress_cb(completed, total, site_title, len(items))

    cancel_evt.set()

    # Preserve configured site ordering before interleaving
    ordered = [
        results_by_id[entry[0]]
        for entry in entries
        if entry[0] in results_by_id
    ]
    sites_with_hits = sum(1 for _, items in ordered if items)
    merged = interleave_site_results(ordered)
    return merged, sites_with_hits, len(entries)


MAX_SUGGESTIONS = 18
SUGGEST_FETCH_TIMEOUT = 4

_JAV_CODE_RE = re.compile(r"\b(?:FC2-?PPV-?\d{5,8}|[A-Z]{2,6}-\d{3,5})\b", re.IGNORECASE)
_BADGE_PREFIX_RE = re.compile(r"^\s*\[[^\]]+\]\s*")
_DURATION_TAIL_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_QUALITY_TOKEN_RE = re.compile(r"\b(?:4k|8k|uhd|fhd|hd|sd|2160p|1440p|1080p|720p|480p|360p|60fps)\b", re.IGNORECASE)
_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_MODEL_LINK_RE = re.compile(
    r'<a\b[^>]*?href=["\'][^"\']*/(?:pornstars?|models?|actress(?:es)?|stars?)/[^"\']+["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_STUDIO_LINK_RE = re.compile(
    r'<a\b[^>]*?href=["\'][^"\']*/(?:channels?|studios?|makers?|producers?)/[^"\']+["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_STRIP_HTML_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")

_TITLE_STOPWORDS = frozenset((
    "a", "an", "the", "and", "or", "of", "in", "on", "at", "to", "for", "with", "by",
    "from", "my", "her", "his", "she", "he", "her", "him", "its", "this", "that",
    "gets", "get", "got", "is", "are", "was", "be", "been", "has", "have", "had",
    "very", "real", "best", "top", "new", "hot", "sexy", "cute", "nice", "good",
    "great", "amazing", "awesome", "super", "ultra", "full", "video", "videos",
    "movie", "movies", "clip", "clips", "scene", "part", "vol", "episode", "free",
    "watch", "online", "porn", "sex", "xxx", "nude", "naked", "girl", "girls",
    "woman", "women", "guy", "guys", "man", "men", "fuck", "fucks", "fucked",
    "fucking", "dick", "cock", "pussy", "ass", "cum", "cums", "all", "more",
    "models", "model", "pornstars", "pornstar", "actress", "actresses", "channels",
    "channel", "studios", "studio", "stars", "star", "categories", "tags", "home",
    "view", "views", "trending", "popular", "featured", "verified", "official",
))


def _clean_title_for_terms(raw_name):
    text = fav_categories._KODI_TAG_RE.sub("", raw_name or "")
    text = html_module.unescape(text)
    text = _BADGE_PREFIX_RE.sub("", text)
    text = _DURATION_TAIL_RE.sub(" ", text)
    text = _QUALITY_TOKEN_RE.sub(" ", text)
    return _SPACE_RE.sub(" ", text).strip()


def _clean_entity_name(raw, site_host=""):
    if not raw:
        return None
    text = html_module.unescape(_STRIP_HTML_RE.sub(" ", str(raw)))
    text = _SPACE_RE.sub(" ", text).strip().strip("#").strip()
    if not text or len(text) < 2 or len(text) > 32 or text.isdigit():
        return None
    low = text.lower()
    if low in _TITLE_STOPWORDS or low in fav_categories.STOP_TAGS:
        return None
    if len(text.split()) > 4:
        return None
    if site_host:
        host_base = site_host.lower().replace("www.", "").split(".")[0]
        if host_base and low == host_base:
            return None
    return text


def _extract_jsonld_entities(html_text, site_host=""):
    actors = []
    studios = []

    def _walk(obj):
        if isinstance(obj, list):
            for entry in obj:
                _walk(entry)
            return
        if not isinstance(obj, dict):
            return
        if "@graph" in obj:
            _walk(obj["@graph"])
        for key in ("actor", "actors", "performer", "performers"):
            val = obj.get(key)
            for item in (val if isinstance(val, list) else [val]):
                name = item.get("name") if isinstance(item, dict) else item
                cleaned = _clean_entity_name(name, site_host)
                if cleaned:
                    actors.append(cleaned)
        for key in ("creator", "publisher", "author"):
            val = obj.get(key)
            for item in (val if isinstance(val, list) else [val]):
                name = item.get("name") if isinstance(item, dict) else item
                cleaned = _clean_entity_name(name, site_host)
                if cleaned:
                    studios.append(cleaned)

    for match in _JSONLD_RE.finditer(html_text or ""):
        blob = match.group(1).strip()
        if not blob:
            continue
        try:
            _walk(json.loads(blob))
        except Exception:
            pass
    return actors, studios


def _extract_links_entities(pattern, html_text, site_host="", max_hits=12):
    raw_hits = []
    for match in pattern.finditer(html_text or ""):
        cleaned = _clean_entity_name(match.group(1), site_host)
        if cleaned:
            raw_hits.append(cleaned)
    # Skip if too many matches (likely a site-wide nav/sidebar list)
    if len(raw_hits) > max_hits:
        return []
    return raw_hits


def _extract_title_phrases(clean_title):
    """Extract clean capitalized 2-word names and distinctive keywords from a title."""
    phrases = []
    # 1. Capitalized 2-word sequences (often performer/studio names like "Yua Mikami")
    for m in re.finditer(r"\b([A-Z][a-z]{2,15}\s+[A-Z][a-z]{2,15})\b", clean_title):
        cand = m.group(1)
        words = cand.lower().split()
        if all(w not in _TITLE_STOPWORDS for w in words):
            phrases.append(cand)

    # 2. Meaningful individual words (length >= 4, not generic filler)
    words = re.findall(r"[A-Za-z][A-Za-z0-9'-]{3,20}", clean_title)
    for w in words:
        if w.lower() not in _TITLE_STOPWORDS and w.lower() not in fav_categories.STOP_TAGS:
            phrases.append(w)

    return phrases


def suggest_terms_for_video(url="", name="", favoritesdb=None, fetcher=None):
    """Return ordered list of (display_label, query_term) suggestions for a video."""
    suggestions = []
    seen = set()

    def _add(prefix, term):
        if not term:
            return
        key = term.strip().lower()
        if not key or key in seen:
            return
        seen.add(key)
        suggestions.append(("[COLOR deepskyblue][{}][/COLOR] {}".format(prefix, term), term.strip()))

    clean_title = _clean_title_for_terms(name)

    # 1. JAV code from title or URL (highest specificity)
    for source_text in (clean_title, url or ""):
        for m in _JAV_CODE_RE.finditer(source_text):
            _add("Code", m.group(0).upper())

    # 2. Fast optional page metadata fetch (models, studios, site tags)
    html_text = ""
    site_host = urlparse(url).netloc if url and url.lower().startswith(("http://", "https://")) else ""
    if site_host and "$$" not in url:
        fetch_fn = fetcher or fav_categories._fetch_html
        try:
            code, body = fetch_fn(url, utils.USER_AGENT, SUGGEST_FETCH_TIMEOUT)
            if code == 200 and body:
                html_text = body
        except Exception:
            html_text = ""

    if html_text:
        lower_html = html_text.lower()
        is_challenge = any(m in lower_html for m in fav_categories.CHALLENGE_MARKERS)
        if not is_challenge:
            ld_actors, ld_studios = _extract_jsonld_entities(html_text, site_host)
            link_actors = _extract_links_entities(_MODEL_LINK_RE, html_text, site_host, max_hits=10)
            link_studios = _extract_links_entities(_STUDIO_LINK_RE, html_text, site_host, max_hits=6)
            for actor in ld_actors + link_actors:
                _add("Model", actor)
            for studio in ld_studios + link_studios:
                _add("Studio", studio)
            page_tags, _ = fav_categories.extract_tags_from_html(html_text, url=url, title="")
            for tag in page_tags:
                _add("Tag", tag)

    # 3. Any saved categories from favorites.db
    if favoritesdb and url:
        try:
            for cat in fav_categories.get_categories_for_url(favoritesdb, url):
                _add("Tag", cat)
        except Exception:
            pass

    # 4. Known genre/category matches from the title
    for tag in fav_categories.extract_tags_from_title(clean_title):
        _add("Tag", tag)

    # 5. Clean title phrases (performer names / distinctive words)
    for phrase in _extract_title_phrases(clean_title):
        _add("Title", phrase)

    return suggestions[:MAX_SUGGESTIONS]


@url_dispatcher.register()
def Suggest(url="", name=""):
    suggestions = suggest_terms_for_video(url=url, name=name, favoritesdb=basics.favoritesdb)
    labels = [label for label, _ in suggestions]
    terms = [term for _, term in suggestions]
    labels.append("[COLOR orange]+ Type custom search...[/COLOR]")
    terms.append(None)

    choice = utils.dialog.select("Search suggested terms", labels)
    if choice < 0:
        return

    term = terms[choice]
    if term is None:
        term = utils._get_keyboard(heading="Search across sites")
        if not term or not term.strip():
            return
        term = term.strip()

    search_cmd = "{0}?url=multi&mode=multisearch.Search&keyword={1}".format(
        basics.addon_sys, quote_plus(term)
    )
    xbmc.executebuiltin("Container.Update({})".format(search_cmd))


@url_dispatcher.register()
def ChooseSites():
    selected = set(get_selected_site_ids())
    labels = [entry[1] for entry in SEARCH_SITES]
    preselect = [i for i, entry in enumerate(SEARCH_SITES) if entry[0] in selected]
    chosen = utils.dialog.multiselect("Select sites for Multi-Site Search", labels, preselect=preselect)
    if chosen is None:
        return
    if not chosen:
        utils.notify("Multi-Site Search", "Please select at least 1 site")
        return
    new_ids = [SEARCH_SITES[i][0] for i in chosen]
    utils.addon.setSetting("multi_search_sites", ",".join(new_ids))
    basics.clear_settings_cache()
    utils.notify("Multi-Site Search", "{} sites selected".format(len(new_ids)))
    xbmc.executebuiltin("Container.Refresh")


@url_dispatcher.register()
def Main():
    selected_ids = get_selected_site_ids()
    basics.addDir(
        "[COLOR deepskyblue]Choose sites to search[/COLOR] [COLOR orange]({}/{})[/COLOR]".format(
            len(selected_ids), len(SEARCH_SITES)
        ),
        "",
        "multisearch.ChooseSites",
        basics.cum_image("cum-filters.png"),
        Folder=False,
        list_avail=False,
    )
    basics.searchDir("multi", "multisearch.Search")


@url_dispatcher.register()
def Search(url="multi", keyword=None):
    if not keyword:
        Main()
        return

    progress = utils.progress
    progress.create("Multi-Site Search", 'Searching "{}" across sites...'.format(keyword))

    def on_progress(done, total, site_title, count):
        pct = int((done * 100) / total) if total else 100
        progress.update(
            pct,
            'Searching "{0}"... ({1}/{2}) {3}: {4} hits'.format(keyword, done, total, site_title, count),
        )

    try:
        merged, sites_with_hits, total_sites = run_parallel_search(
            keyword=keyword,
            progress_cb=on_progress,
            is_canceled_cb=progress.iscanceled,
        )
    finally:
        progress.close()

    if not merged:
        utils.notify("Multi-Site Search", 'No results found for "{}"'.format(keyword))
        basics.eod(basics.addon_handle, False)
        return

    for site_title, item in merged:
        display_name = "[COLOR hotpink][{}][/COLOR] {}".format(site_title, item["name"])
        basics.addDownLink(
            display_name,
            item["url"],
            item["mode"],
            item["iconimage"],
            desc=item["desc"],
            stream=item["stream"],
            fav="add",
            noDownload=item["noDownload"],
            fanart=item["fanart"],
            duration=item["duration"],
            quality=item["quality"],
        )

    basics.eod(basics.addon_handle, True)
