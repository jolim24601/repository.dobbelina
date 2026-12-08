"""Parallel Multi-Site Search across major Cumination sites.

Invokes each selected site's existing Search(url, keyword) inside a thread-local
capture buffer so we never duplicate site scrapers and automatically inherit
every site's parser, Min Video Length filter, Favorites, Recently Played, and
double-tap Next/Previous video skipping.
"""

import queue
import threading
import time

from kodi_six import xbmc

from resources.lib import basics, site_loader, utils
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
