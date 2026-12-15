"""Background next-page prefetching and pooled HTTP keep-alive for Cumination.

Provides:
  1. Pooled `requests.Session` HTTP keep-alive (avoids fresh TCP/TLS handshakes per page).
  2. Fast atomic disk cache (<profileDir>/prefetch/) for prefetched single-site HTML
     and Multi-Site Search next-page results (short 5-minute TTL, bounded disk usage).
  3. `PrefetchWorker` run inside `service.py` so background prefetching survives after
     each short-lived Kodi plugin invocation ends, while automatically pausing during
     active video playback and superseding stale requests when browsing fast.
"""

import hashlib
import json
import os
import re
import tempfile
import threading
import time

try:
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:
    requests = None
    HTTPAdapter = None

PREFETCH_TTL = 300  # 5 minutes
MAX_HTML_ENTRIES = 12
MAX_MS_ENTRIES = 6
MIN_VALID_HTML_LEN = 512

_CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "cf_chl_opt",
    "challenges.cloudflare.com",
    "just a moment...",
    "checking your browser",
    "attention required! | cloudflare",
    "verify you are human",
    "ddos-guard",
)

_session_lock = threading.Lock()
_shared_session = None


def default_cache_dir(profile_dir=None):
    if not profile_dir:
        from resources.lib import basics
        profile_dir = basics.profileDir
    return os.path.join(profile_dir, "prefetch")


def _ensure_dir(path):
    if not os.path.isdir(path):
        try:
            os.makedirs(path)
        except OSError:
            pass


def _atomic_write_json(path, payload):
    parent = os.path.dirname(path)
    _ensure_dir(parent)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_pf_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_json(path):
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _prune_prefix(cache_dir, prefix, max_entries):
    if not os.path.isdir(cache_dir):
        return
    try:
        entries = []
        for name in os.listdir(cache_dir):
            if name.startswith(prefix) and name.endswith(".json"):
                full = os.path.join(cache_dir, name)
                try:
                    entries.append((os.path.getmtime(full), full))
                except OSError:
                    pass
        if len(entries) > max_entries:
            entries.sort(key=lambda x: x[0])
            for _, old_path in entries[: len(entries) - max_entries]:
                try:
                    os.unlink(old_path)
                except OSError:
                    pass
    except OSError:
        pass


def normalize_url_key(url):
    return (url or "").replace("&amp;", "&").strip()


def _html_cache_path(cache_dir, url):
    digest = hashlib.sha1(normalize_url_key(url).encode("utf-8", errors="ignore")).hexdigest()[:20]
    return os.path.join(cache_dir, "html_{}.json".format(digest))


def _ms_cache_path(cache_dir, token, page_num):
    safe_tok = re.sub(r"[^a-zA-Z0-9_-]", "", str(token or ""))[:32]
    return os.path.join(cache_dir, "ms_{}_{}.json".format(safe_tok, int(page_num)))


def request_file_path(cache_dir):
    return os.path.join(cache_dir, "prefetch_req.json")


def is_cacheable_html(html_text):
    if not html_text or len(html_text) < MIN_VALID_HTML_LEN:
        return False
    low = html_text[:8192].lower()
    for marker in _CHALLENGE_MARKERS:
        if marker in low:
            return False
    return True


def put_html(cache_dir, url, html_text):
    if not is_cacheable_html(html_text):
        return False
    norm = normalize_url_key(url)
    path = _html_cache_path(cache_dir, norm)
    _atomic_write_json(path, {"url": norm, "html": html_text, "ts": time.time()})
    _prune_prefix(cache_dir, "html_", MAX_HTML_ENTRIES)
    return True


def get_html(cache_dir, url, ttl=PREFETCH_TTL):
    norm = normalize_url_key(url)
    if not norm:
        return None
    path = _html_cache_path(cache_dir, norm)
    data = _read_json(path)
    if not isinstance(data, dict):
        return None
    ts = float(data.get("ts") or 0)
    if (time.time() - ts) > ttl:
        try:
            os.unlink(path)
        except OSError:
            pass
        return None
    if data.get("url") != norm:
        return None
    html_text = data.get("html")
    return html_text if html_text else None


def put_multisearch_page(cache_dir, token, page_num, keyword, merged, next_targets):
    if not token or not merged:
        return False
    path = _ms_cache_path(cache_dir, token, page_num)
    payload = {
        "token": str(token),
        "page": int(page_num),
        "keyword": keyword or "",
        "merged": merged,
        "next_targets": next_targets or [],
        "ts": time.time(),
    }
    _atomic_write_json(path, payload)
    _prune_prefix(cache_dir, "ms_", MAX_MS_ENTRIES)
    return True


def get_multisearch_page(cache_dir, token, page_num, ttl=PREFETCH_TTL):
    if not token:
        return None
    path = _ms_cache_path(cache_dir, token, page_num)
    data = _read_json(path)
    if not isinstance(data, dict):
        return None
    ts = float(data.get("ts") or 0)
    if (time.time() - ts) > ttl:
        try:
            os.unlink(path)
        except OSError:
            pass
        return None
    if data.get("token") != str(token) or int(data.get("page") or 0) != int(page_num):
        return None
    if not data.get("merged"):
        return None
    return data


def write_prefetch_request(cache_dir, req):
    if not isinstance(req, dict) or not req.get("kind"):
        return
    payload = dict(req)
    payload["ts"] = time.time()
    _atomic_write_json(request_file_path(cache_dir), payload)


def read_prefetch_request(cache_dir):
    return _read_json(request_file_path(cache_dir))


def clear_cache(cache_dir):
    if not os.path.isdir(cache_dir):
        return
    try:
        for name in os.listdir(cache_dir):
            if name.endswith(".json"):
                try:
                    os.unlink(os.path.join(cache_dir, name))
                except OSError:
                    pass
    except OSError:
        pass


def get_session():
    """Return a shared `requests.Session` with HTTP keep-alive connection pooling."""
    global _shared_session
    if requests is None:
        return None
    with _session_lock:
        if _shared_session is None:
            sess = requests.Session()
            if HTTPAdapter is not None:
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
                sess.mount("http://", adapter)
                sess.mount("https://", adapter)
            _shared_session = sess
        return _shared_session


def fetch_url_pooled(url, referer="", headers=None, timeout=15, cookiejar=None, verify=True):
    """Fetch a URL using the pooled keep-alive `requests.Session`.

    Returns `(status_code, html_text, cookies_updated)` where `html_text` is None on
    non-200 status. Raises on network/requests errors so callers can fall back cleanly.
    """
    sess = get_session()
    if sess is None:
        return None, None, False

    req_hdrs = dict(headers) if headers else {}
    if referer and len(referer) > 1 and not any(k.lower() == "referer" for k in req_hdrs):
        req_hdrs["Referer"] = referer

    # Avoid mutating the shared session's own cookiejar across unrelated requests
    resp = sess.get(
        url,
        headers=req_hdrs,
        timeout=timeout,
        cookies=cookiejar,
        verify=verify,
        allow_redirects=True,
    )
    status = resp.status_code
    if status != 200:
        return status, None, False

    raw = resp.content or b""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1", errors="ignore")

    cookies_updated = False
    if cookiejar is not None and resp.cookies:
        for c in resp.cookies:
            try:
                cookiejar.set_cookie(c)
                cookies_updated = True
            except Exception:
                pass

    return 200, text, cookies_updated


class PrefetchWorker(object):
    """Background worker that prefetches the latest queued next-page request.

    Designed for `service.py`:
      - Single worker thread: never piles up parallel background jobs.
      - Superseding: rapid page navigation skips obsolete queued requests.
      - Playback-aware: skips prefetching while video playback is active.
    """

    def __init__(
        self,
        cache_dir,
        user_agent,
        is_playing_cb=None,
        abort_cb=None,
        url_fetcher=None,
        ms_runner=None,
        cookie_loader=None,
    ):
        self._cache_dir = cache_dir
        self._user_agent = user_agent
        self._is_playing_cb = is_playing_cb or (lambda: False)
        self._abort_cb = abort_cb or (lambda: False)
        self._url_fetcher = url_fetcher
        self._ms_runner = ms_runner
        self._cookie_loader = cookie_loader

        self._lock = threading.Lock()
        self._event = threading.Event()
        self._pending = None
        self._gen = 0
        self._stopped = False
        self._thread = threading.Thread(target=self._loop, name="CuminationPrefetch")
        self._thread.daemon = True
        self._thread.start()

    def submit(self, req):
        if not isinstance(req, dict) or not req.get("kind"):
            return
        with self._lock:
            if self._stopped:
                return
            self._gen += 1
            self._pending = (self._gen, dict(req))
            self._event.set()

    def trigger_from_disk(self):
        req = read_prefetch_request(self._cache_dir)
        if req:
            self.submit(req)

    def stop(self):
        with self._lock:
            self._stopped = True
            self._pending = None
            self._event.set()

    def _is_stale(self, gen):
        with self._lock:
            return self._stopped or self._gen != gen

    def _loop(self):
        while True:
            self._event.wait(5.0)
            self._event.clear()
            with self._lock:
                if self._stopped:
                    return
                item = self._pending
                self._pending = None
            if not item:
                continue
            gen, req = item
            if self._abort_cb() or self._is_playing_cb() or self._is_stale(gen):
                continue
            try:
                self._execute(gen, req)
            except Exception:
                pass

    def _execute(self, gen, req):
        kind = req.get("kind")
        if kind == "url":
            self._prefetch_url(gen, req)
        elif kind == "multisearch":
            self._prefetch_multisearch(gen, req)

    def _prefetch_url(self, gen, req):
        url = normalize_url_key(req.get("url"))
        if not url or not url.lower().startswith(("http://", "https://")):
            return
        if get_html(self._cache_dir, url) is not None:
            return
        referer = req.get("referer") or ""
        if self._url_fetcher is not None:
            html_text = self._url_fetcher(url, referer)
        else:
            headers = {
                "User-Agent": self._user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            cj = self._cookie_loader() if self._cookie_loader else None
            code, html_text, _ = fetch_url_pooled(
                url, referer=referer, headers=headers, timeout=10, cookiejar=cj
            )
            if code != 200:
                return
        if self._is_stale(gen) or self._abort_cb():
            return
        put_html(self._cache_dir, url, html_text)

    def _prefetch_multisearch(self, gen, req):
        token = req.get("token")
        page_num = int(req.get("page") or 0)
        keyword = req.get("keyword") or ""
        if not token or page_num < 2:
            return
        if get_multisearch_page(self._cache_dir, token, page_num) is not None:
            return

        if self._ms_runner is not None:
            merged, next_targets = self._ms_runner(token, page_num, keyword)
        else:
            from resources.lib import multi_search
            state = multi_search._load_next_page_state(token, page_num)
            if not state or not state.get("targets"):
                return
            keyword = keyword or state.get("keyword") or ""
            merged, _, _, next_targets = multi_search.run_parallel_targets(
                state["targets"],
                is_canceled_cb=lambda: self._is_stale(gen) or self._abort_cb() or self._is_playing_cb(),
            )

        if self._is_stale(gen) or self._abort_cb():
            return
        if merged:
            put_multisearch_page(self._cache_dir, token, page_num, keyword, merged, next_targets)
