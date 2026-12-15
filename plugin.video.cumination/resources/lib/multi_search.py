"""Parallel Multi-Site Search across major Cumination sites.

Invokes each selected site's existing Search(url, keyword) inside a thread-local
capture buffer so we never duplicate site scrapers and automatically inherit
every site's parser, Min Video Length filter, Favorites, Recently Played, and
double-tap Next/Previous video skipping.
"""

import hashlib
import html as html_module
import json
import os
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
MAX_SAVED_PAGE_STATES = 24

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


def _extract_next_dir(dirs):
    """Pick the first 'Next Page' directory captured from a site listing, if any."""
    if not dirs:
        return None
    fallback = None
    for d in dirs:
        raw_name = d.get("name") or ""
        clean_name = fav_categories._KODI_TAG_RE.sub("", raw_name).strip().lower()
        icon = (d.get("iconimage") or "").lower()
        if "next page" in clean_name:
            return d
        if fallback is None and "next" in clean_name and icon.endswith("cum-next.png"):
            fallback = d
    return fallback


def _page_state_path():
    return os.path.join(basics.profileDir, "multi_search_pages.json")


def _make_search_token(keyword, site_ids):
    raw = "{}|{}|{}".format(keyword, ",".join(site_ids), int(time.time() * 1000))
    return hashlib.md5(raw.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _save_next_page_state(token, next_page_num, keyword, next_targets):
    """Persist next-page targets atomically so Back / Page 2 / Page 3 work cleanly."""
    if not token or not next_targets:
        return
    path = _page_state_path()
    store = {}
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    store = loaded
    except Exception:
        store = {}

    key = "{}:{}".format(token, int(next_page_num))
    store[key] = {
        "ts": int(time.time()),
        "keyword": keyword,
        "page": int(next_page_num),
        "targets": next_targets,
    }

    if len(store) > MAX_SAVED_PAGE_STATES:
        ordered_keys = sorted(store.keys(), key=lambda k: store[k].get("ts", 0))
        for old_k in ordered_keys[:-MAX_SAVED_PAGE_STATES]:
            store.pop(old_k, None)

    tmp = path + ".tmp"
    try:
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(store, f)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _load_next_page_state(token, page_num):
    path = _page_state_path()
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            store = json.load(f)
        if not isinstance(store, dict):
            return None
        return store.get("{}:{}".format(token, int(page_num)))
    except Exception:
        return None


def _dispatch_target(target):
    """Run a single site search/page dispatch and return (site_id, site_title, items, next_target, err)."""
    site_id = target["site_id"]
    site_title = target["site_title"]
    mode = target["mode"]
    queries = {"url": target["url"]}
    for opt_key in ("page", "channel", "section", "keyword"):
        val = target.get(opt_key)
        if val is not None and val != "":
            queries[opt_key] = str(val)

    basics.start_capture()
    try:
        URL_Dispatcher.dispatch(mode, queries)
        items, dirs = basics.stop_capture_with_dirs()
        next_dir = _extract_next_dir(dirs)
        next_target = None
        if next_dir:
            next_target = {
                "site_id": site_id,
                "site_title": site_title,
                "mode": next_dir["mode"],
                "url": next_dir["url"],
                "page": next_dir.get("page"),
                "channel": next_dir.get("channel"),
                "section": next_dir.get("section"),
                "keyword": next_dir.get("keyword") or "",
            }
        return site_id, site_title, items, next_target, None
    except Exception as exc:
        basics.stop_capture_with_dirs()
        return site_id, site_title, [], None, str(exc)


def _search_single_site(entry, keyword):
    site_id, site_title, search_mode, base_url = entry
    target = {
        "site_id": site_id,
        "site_title": site_title,
        "mode": search_mode,
        "url": base_url,
        "keyword": keyword,
    }
    return _dispatch_target(target)


def run_parallel_targets(
    targets,
    progress_cb=None,
    is_canceled_cb=None,
    runner=None,
    deadline_sec=SEARCH_DEADLINE,
):
    """Execute a list of site dispatch targets concurrently with a hard non-blocking deadline."""
    if not targets:
        return [], 0, 0, []

    if runner is None:
        for target in targets:
            try:
                site_loader.ensure_mode_loaded(target["mode"])
            except Exception:
                pass

    exec_fn = runner or _dispatch_target
    results_by_id = {}
    next_by_id = {}
    completed = 0
    total = len(targets)
    deadline = time.monotonic() + deadline_sec

    work_q = queue.Queue()
    done_q = queue.Queue()
    cancel_evt = threading.Event()
    for target in targets:
        work_q.put(target)

    def _worker():
        while not cancel_evt.is_set():
            try:
                target = work_q.get_nowait()
            except queue.Empty:
                return
            try:
                res = exec_fn(target)
            except Exception as exc:
                res = (target["site_id"], target["site_title"], [], None, str(exc))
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
            res = done_q.get(timeout=min(0.2, remaining))
        except queue.Empty:
            continue
        if len(res) == 4:
            site_id, site_title, items, err = res
            next_target = None
        else:
            site_id, site_title, items, next_target, err = res
        completed += 1
        results_by_id[site_id] = (site_title, items)
        if next_target:
            next_by_id[site_id] = next_target
        if progress_cb:
            progress_cb(completed, total, site_title, len(items))

    cancel_evt.set()

    # Preserve configured site ordering before interleaving
    ordered = [
        results_by_id[target["site_id"]]
        for target in targets
        if target["site_id"] in results_by_id
    ]
    next_targets = [
        next_by_id[target["site_id"]]
        for target in targets
        if target["site_id"] in next_by_id
    ]
    sites_with_hits = sum(1 for _, items in ordered if items)
    merged = interleave_site_results(ordered)
    return merged, sites_with_hits, len(targets), next_targets


def run_parallel_search(
    keyword,
    site_ids=None,
    progress_cb=None,
    is_canceled_cb=None,
    runner=None,
    deadline_sec=SEARCH_DEADLINE,
    return_next=False,
):
    """Search across all selected sites concurrently with a hard non-blocking deadline."""
    selected_ids = site_ids if site_ids is not None else get_selected_site_ids()
    entries = [SEARCH_SITES_BY_ID[sid] for sid in selected_ids if sid in SEARCH_SITES_BY_ID]
    if not entries:
        return ([], 0, 0, []) if return_next else ([], 0, 0)

    targets = [
        {
            "site_id": e[0],
            "site_title": e[1],
            "mode": e[2],
            "url": e[3],
            "keyword": keyword,
        }
        for e in entries
    ]
    wrapped_runner = None
    if runner is not None:
        entry_by_id = {e[0]: e for e in entries}
        wrapped_runner = lambda target: runner(entry_by_id[target["site_id"]], keyword)

    merged, sites_with_hits, total_sites, next_targets = run_parallel_targets(
        targets,
        progress_cb=progress_cb,
        is_canceled_cb=is_canceled_cb,
        runner=wrapped_runner,
        deadline_sec=deadline_sec,
    )
    if return_next:
        return merged, sites_with_hits, total_sites, next_targets
    return merged, sites_with_hits, total_sites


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


def resolve_site_search_target(site_id):
    """Resolve (display_name, search_mode, search_base_url) for a Cumination site_id, or None."""
    sid = (site_id or "").strip().lower()
    if not sid:
        return None
    if sid in SEARCH_SITES_BY_ID:
        _, display_name, search_mode, search_base_url = SEARCH_SITES_BY_ID[sid]
        return display_name, search_mode, search_base_url

    # Fallback for any other Cumination site module
    try:
        info = next((s for s in site_loader.get_all_site_infos() if s.name.lower() == sid), None)
        if not info or not getattr(info, "url", ""):
            return None
        site_file = os.path.join(basics.rootDir, "resources", "lib", "sites", "{}.py".format(info.name))
        if not os.path.isfile(site_file):
            return None
        with open(site_file, "r", encoding="utf-8", errors="ignore") as fh:
            src = fh.read()
        # Look for site.add_dir(..., site.url + '<suffix>', '<SearchMode>', ...)
        m = re.search(
            r"add_dir\s*\([^)]*?site\.url\s*\+\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]*search[^'\"]*)['\"]",
            src,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            suffix, smode = m.group(1), m.group(2)
            full_mode = smode if "." in smode else "{}.{}".format(info.name, smode)
            return info.get_clean_title(), full_mode, info.url.rstrip("/") + "/" + suffix.lstrip("/")
        m_abs = re.search(
            r"add_dir\s*\([^)]*?['\"](https?://[^'\"]+)['\"]\s*,\s*['\"]([^'\"]*search[^'\"]*)['\"]",
            src,
            re.IGNORECASE | re.DOTALL,
        )
        if m_abs:
            surl, smode = m_abs.group(1), m_abs.group(2)
            full_mode = smode if "." in smode else "{}.{}".format(info.name, smode)
            return info.get_clean_title(), full_mode, surl
    except Exception:
        pass
    return None


@url_dispatcher.register()
def Suggest(url="", name="", channel=""):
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
        term = utils._get_keyboard(heading="Search term")
        if not term or not term.strip():
            return
        term = term.strip()

    site_target = resolve_site_search_target(channel)
    use_current_site = False
    if site_target is not None:
        site_name, search_mode, search_base_url = site_target
        selected_count = len(get_selected_site_ids())
        target_choice = utils.dialog.select(
            'Search "{}" where?'.format(term),
            [
                "[COLOR hotpink]Current site: {}[/COLOR]".format(site_name),
                "[COLOR deepskyblue]Multi-Site Search ({} sites)[/COLOR]".format(selected_count),
            ],
        )
        if target_choice < 0:
            return
        use_current_site = target_choice == 0

    if use_current_site:
        search_cmd = "{0}?url={1}&mode={2}&keyword={3}".format(
            basics.addon_sys,
            quote_plus(search_base_url),
            search_mode,
            quote_plus(term),
        )
    else:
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
    basics.addDir(
        "[COLOR deepskyblue]Min video length:[/COLOR] [COLOR orange]{}[/COLOR]".format(
            basics.get_min_duration_label()
        ),
        "",
        "utils.setMinDuration",
        basics.cum_image("cum-filters.png"),
        Folder=False,
        list_avail=False,
    )
    basics.addDir(
        "[COLOR deepskyblue]Min video quality:[/COLOR] [COLOR orange]{}[/COLOR]".format(
            basics.get_min_quality_label()
        ),
        "",
        "utils.setMinQuality",
        basics.cum_image("cum-filters.png"),
        Folder=False,
        list_avail=False,
    )
    basics.searchDir("multi", "multisearch.Search")


def _render_search_results(merged, keyword, token, page_num, next_targets):
    if not merged:
        utils.notify("Multi-Site Search", 'No results found for "{}"'.format(keyword))
        basics.eod(basics.addon_handle, False)
        return

    for site_title, item in merged:
        display_name = "[COLOR hotpink][{}][/COLOR] {}".format(site_title, item["name"])
        item_desc = item["desc"]
        if not item_desc or item_desc == item["name"]:
            item_desc = display_name
        basics.addDownLink(
            display_name,
            item["url"],
            item["mode"],
            item["iconimage"],
            desc=item_desc,
            stream=item["stream"],
            fav="add",
            noDownload=item["noDownload"],
            fanart=item["fanart"],
            duration=item["duration"],
            quality=item["quality"],
        )

    if next_targets:
        next_page_num = int(page_num) + 1
        _save_next_page_state(token, next_page_num, keyword, next_targets)
        basics.set_pending_prefetch({
            "kind": "multisearch",
            "token": token,
            "page": next_page_num,
            "keyword": keyword,
        })
        basics.addDir(
            "[COLOR hotpink]Next Page...[/COLOR] (Page {0} · {1} sites)".format(
                next_page_num, len(next_targets)
            ),
            token,
            "multisearch.NextPage",
            basics.cum_image("cum-next.png"),
            page=next_page_num,
            keyword=keyword,
        )

    basics.eod(basics.addon_handle, True)


@url_dispatcher.register()
def Search(url="multi", keyword=None):
    if not keyword:
        Main()
        return

    selected_ids = get_selected_site_ids()
    token = _make_search_token(keyword, selected_ids)

    progress = utils.progress
    progress.create("Multi-Site Search", 'Searching "{}" across sites...'.format(keyword))

    def on_progress(done, total, site_title, count):
        pct = int((done * 100) / total) if total else 100
        progress.update(
            pct,
            'Searching "{0}"... ({1}/{2}) {3}: {4} hits'.format(keyword, done, total, site_title, count),
        )

    try:
        merged, sites_with_hits, total_sites, next_targets = run_parallel_search(
            keyword=keyword,
            site_ids=selected_ids,
            progress_cb=on_progress,
            is_canceled_cb=progress.iscanceled,
            return_next=True,
        )
    finally:
        progress.close()

    _render_search_results(merged, keyword, token, 1, next_targets)


@url_dispatcher.register()
def NextPage(url="", page=2, keyword=""):
    try:
        page_num = int(page)
    except Exception:
        page_num = 2

    state = _load_next_page_state(url, page_num)
    if not state or not state.get("targets"):
        utils.notify("Multi-Site Search", "Page expired — please run search again")
        basics.eod(basics.addon_handle, False)
        return

    kw = keyword or state.get("keyword") or ""
    targets = state["targets"]

    try:
        from resources.lib import prefetch
        cached = prefetch.get_multisearch_page(prefetch.default_cache_dir(), url, page_num)
        if cached and cached.get("merged"):
            _render_search_results(
                cached["merged"],
                kw or cached.get("keyword") or "",
                url,
                page_num,
                cached.get("next_targets") or [],
            )
            return
    except Exception:
        pass

    progress = utils.progress
    progress.create("Multi-Site Search", 'Loading page {0} for "{1}"...'.format(page_num, kw))

    def on_progress(done, total, site_title, count):
        pct = int((done * 100) / total) if total else 100
        progress.update(
            pct,
            'Page {0} "{1}"... ({2}/{3}) {4}: {5} hits'.format(page_num, kw, done, total, site_title, count),
        )

    try:
        merged, sites_with_hits, total_sites, next_targets = run_parallel_targets(
            targets,
            progress_cb=on_progress,
            is_canceled_cb=progress.iscanceled,
        )
    finally:
        progress.close()

    _render_search_results(merged, kw, url, page_num, next_targets)
