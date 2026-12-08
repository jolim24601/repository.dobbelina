'''
    Cumination
    Copyright (C) 2026 Team Cumination

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <http://www.gnu.org/licenses/>.
'''

import html as html_module
import json
import os
import re
import time
from six.moves import http_cookiejar, urllib_parse, urllib_request
import xbmc
from resources.lib import jsunpack, mega_proxy, utils
from resources.lib.adultsite import AdultSite

site = AdultSite(
    'blackedjav',
    '[COLOR hotpink]BlackedJAV[/COLOR]',
    'https://blackedjav.com/',
    'https://i0.wp.com/blackedjav.com/wp-content/uploads/2020/03/cropped-LogoMakr_9arb3s-1.png?fit=512%2C512&ssl=1',
    'blackedjav',
)

LOGIN_URL = site.url + 'index.php/my-account/'
IGNORED_SESSION_COOKIE_PREFIXES = (
    'cf_clearance',
    '_ga',
    'sbjs_',
    'themesdna_views_',
    'tk_',
)
AD_IFRAME_HOSTS = ('chaturbate.com', 'bongacams.com', 'stripchat.com', 'livejasmin.com', 'exoclick', 'juicyads', 'trafficjunky', 'redgifs.com')
MIXDROP_HOST_RE = re.compile(r'^https?://(?:www\.)?(?:mxdrop|mixdrop|m1xdrop)\.[^/]+/([ef]/[a-zA-Z0-9]+)', re.IGNORECASE)


def _extract_entry_content(page_html):
    m = re.search(
        r'<div[^>]+class="[^"]*entry-content[^"]*"[^>]*>(.*?)(?:<div[^>]+class="[^"]*sharedaddy|<!--\s*\.entry-content\s*-->|<footer[^>]+class="[^"]*entry-footer)',
        page_html,
        re.DOTALL | re.IGNORECASE,
    )
    if m:
        return m.group(1)
    m2 = re.search(r'<div[^>]+class="[^"]*entry-content[^"]*"[^>]*>(.*)', page_html, re.DOTALL | re.IGNORECASE)
    return m2.group(1) if m2 else page_html


def _is_logged_in():
    return utils.addon.getSetting('bjlogged') == 'true'


def _session_path():
    return os.path.join(utils.profileDir, 'blackedjav_session.json')


def _is_auth_cookie_name(name):
    low = (name or '').lower()
    if not low:
        return False
    return not any(low.startswith(p) for p in IGNORED_SESSION_COOKIE_PREFIXES)


def _cookie_debug_summary():
    """Return non-sensitive summary of BlackedJAV cookies in utils.cj for kodi.log."""
    now = time.time()
    parts = []
    try:
        for c in utils.cj:
            if 'blackedjav' not in (c.domain or '').lower():
                continue
            ttl = int(c.expires - now) if c.expires else None
            val = c.value or ''
            sig = val[-6:] if len(val) >= 6 else val
            parts.append('{0}@{1}{2}(ttl={3},len={4},end={5})'.format(
                c.name, c.domain, c.path or '/', ttl, len(val), sig
            ))
    except Exception as exc:
        return 'err:{0}'.format(exc)
    return ', '.join(sorted(parts))


def _download_subtitle_local(subtitle_url, referer):
    """Download BlackedJAV .srt via Cumination's HTTP stack so Kodi CCurlFile doesn't hit 403."""
    if not subtitle_url:
        return None
    try:
        srt_text = utils._getHtml(subtitle_url, referer)
        if not srt_text or len(srt_text) < 20:
            return None
        from resources.lib import basics as _basics
        ext = '.vtt' if subtitle_url.lower().split('?', 1)[0].endswith('.vtt') else '.srt'
        out_path = os.path.join(_basics.tempDir, 'blackedjav_sub' + ext)
        with open(out_path, 'w', encoding='utf-8') as f:
            f.write(srt_text)
        return out_path
    except Exception as exc:
        utils.kodilog('BlackedJAV: subtitle download failed: {0}'.format(exc))
        return None


def _dedupe_blackedjav_cookies():
    """Remove stale dot-domain duplicate cookies when a host-only blackedjav.com cookie with the same name exists."""
    try:
        host_names = set()
        for c in utils.cj:
            if (c.domain or '').lower() == 'blackedjav.com':
                host_names.add((c.path or '/', c.name))
        to_clear = []
        for c in utils.cj:
            if (c.domain or '').lower() == '.blackedjav.com' and ((c.path or '/', c.name) in host_names):
                to_clear.append((c.domain, c.path, c.name))
        for dom, path, name in to_clear:
            utils.cj.clear(dom, path, name)
        return len(to_clear)
    except Exception:
        return 0


def _has_wp_login_cookie():
    now = time.time()
    try:
        for c in utils.cj:
            if 'blackedjav' in (c.domain or '').lower() and (c.name or '').startswith('wordpress_logged_in_'):
                if c.expires is None or c.expires > now:
                    return True
    except Exception:
        pass
    return False


def _save_session_cookies():
    """Persist BlackedJAV WordPress auth cookies atomically so cookies.lwp wipes/reloads never lose login."""
    saved = []
    now = time.time()
    try:
        for c in utils.cj:
            if 'blackedjav' not in (c.domain or '').lower():
                continue
            if not _is_auth_cookie_name(c.name):
                continue
            if c.expires is not None and c.expires <= now:
                continue
            saved.append({
                'name': c.name,
                'value': c.value,
                'domain': c.domain or 'blackedjav.com',
                'path': c.path or '/',
                'secure': bool(c.secure),
                'expires': int(c.expires) if c.expires else int(now + 14 * 86400),
                'httpOnly': bool((getattr(c, '_rest', None) or {}).get('HttpOnly', True)),
            })
    except Exception:
        return 0

    if not any(item['name'].startswith('wordpress_logged_in_') for item in saved):
        return 0

    path = _session_path()
    tmp = path + '.tmp'
    try:
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'saved_at': int(now), 'cookies': saved}, f, indent=2)
        os.replace(tmp, path)
        return len(saved)
    except Exception as exc:
        utils.kodilog('BlackedJAV: failed saving session cookies: {0}'.format(exc))
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return 0


def _restore_session_cookies():
    """Restore saved BlackedJAV WordPress auth cookies into utils.cj if missing."""
    path = _session_path()
    if not os.path.isfile(path):
        return 0
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return 0

    items = data.get('cookies') if isinstance(data, dict) else None
    if not items:
        return 0

    now = time.time()
    existing = set()
    try:
        for c in utils.cj:
            if 'blackedjav' in (c.domain or '').lower():
                if c.expires is None or c.expires > now:
                    existing.add(c.name)
    except Exception:
        pass

    restored = 0
    for item in items:
        name = item.get('name') or ''
        val = item.get('value')
        exp = item.get('expires')
        if not name or val is None:
            continue
        if exp is not None and exp <= now:
            continue
        if name in existing:
            continue
        dom = item.get('domain') or 'blackedjav.com'
        dot = dom.startswith('.')
        c = http_cookiejar.Cookie(
            version=0,
            name=name,
            value=val,
            port=None,
            port_specified=False,
            domain=dom,
            domain_specified=dot,
            domain_initial_dot=dot,
            path=item.get('path') or '/',
            path_specified=True,
            secure=bool(item.get('secure', True)),
            expires=exp,
            discard=False,
            comment=None,
            comment_url=None,
            rest={'HttpOnly': bool(item.get('httpOnly', True))},
            rfc2109=False,
        )
        try:
            utils.cj.set_cookie(c)
            restored += 1
        except Exception:
            pass

    if restored:
        try:
            utils.cj.save(utils.cookiePath, ignore_discard=True)
        except Exception:
            pass
    return restored


def _clear_session_cookies():
    try:
        path = _session_path()
        if os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass


def _post_login_form(url, form_data):
    """POST WooCommerce login using the same browser identity/opener as _cf_direct_fetch."""
    post_headers = {
        'Referer': url,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
        'Content-Type': 'application/x-www-form-urlencoded',
    }
    saved_ua = None
    try:
        cf_ident = utils._cf_get_identity('blackedjav.com')
        if isinstance(cf_ident, dict) and cf_ident.get('user_agent'):
            saved_ua = cf_ident['user_agent']
            post_headers['User-Agent'] = saved_ua
    except Exception:
        pass

    if saved_ua:
        try:
            encoded = urllib_parse.urlencode(form_data).encode('utf-8')
            req = urllib_request.Request(url, data=encoded, headers=post_headers)
            direct_opener = urllib_request.build_opener(urllib_request.HTTPCookieProcessor(utils.cj))
            resp = direct_opener.open(req, timeout=20)
            try:
                body = utils._cf_decode_response(resp)
            finally:
                resp.close()
            try:
                utils.cj.save(utils.cookiePath, ignore_discard=True)
            except Exception:
                pass
            if body and not utils._cf_is_challenge(body):
                utils.kodilog('BlackedJAV: login POST via direct_opener ok')
                return body
        except Exception as exc:
            utils.kodilog('BlackedJAV: direct login POST fallback: {0}'.format(exc))

    utils.kodilog('BlackedJAV: login POST via utils._postHtml (saved_ua={0})'.format(bool(saved_ua)))
    return utils._postHtml(url, form_data=form_data, headers=post_headers)


def _normalize_url(raw_url):
    if not raw_url:
        return ''
    u = html_module.unescape(raw_url.strip())
    if u.startswith('//'):
        return 'https:' + u
    if u.startswith('/'):
        return site.url.rstrip('/') + u
    return u


def _parse_cards(listhtml):
    """Extract video cards from GridMag listing HTML (or fallback entry-content links)."""
    results = []
    seen = set()

    if 'gridmag-grid-post-inside' in listhtml:
        blocks = listhtml.split('gridmag-grid-post-inside')[1:]
        for block in blocks:
            title_m = re.search(
                r'<h3[^>]+class="[^"]*gridmag-grid-post-title[^"]*"[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                block,
                re.DOTALL | re.IGNORECASE,
            )
            if not title_m:
                continue
            vid_url = _normalize_url(title_m.group(1))
            name = utils.cleantext(re.sub(r'<[^>]+>', '', title_m.group(2)).strip())
            if not vid_url or not name or vid_url in seen:
                continue
            seen.add(vid_url)

            img_m = (
                re.search(r'data-orig-file="([^"]+)"', block, re.IGNORECASE)
                or re.search(r'data-large-file="([^"]+)"', block, re.IGNORECASE)
                or re.search(r'<img[^>]+src="([^"]+)"', block, re.IGNORECASE)
            )
            img = _normalize_url(img_m.group(1)) if img_m else ''

            cats = re.findall(r'rel="category tag"[^>]*>([^<]+)<', block, re.IGNORECASE)
            desc = ', '.join(utils.cleantext(c) for c in cats) if cats else name
            results.append((name, vid_url, img, desc))
    else:
        # Curated static pages (e.g. Editors Picks / All Time Most Viewed)
        scope = _extract_entry_content(listhtml)
        excluded_paths = ('/editors-picks', '/all-time-most-viewed', '/membership-levels', '/my-account', '/shop', '/category/', '/tag/', '?s=')

        def _extract_first_img(chunk):
            for pat in (
                r'data-orig-file=["\']([^"\']+)["\']',
                r'data-large-file=["\']([^"\']+)["\']',
                r'data-lazy-src=["\']([^"\']+)["\']',
                r'data-src=["\']([^"\']+)["\']',
                r'<img[^>]+src=["\']([^"\']+)["\']',
            ):
                im = re.search(pat, chunk, re.IGNORECASE)
                if im:
                    cand = _normalize_url(im.group(1))
                    if cand and not cand.lower().startswith('data:'):
                        return cand
            return ''

        # 1. Heading + following slideshow/figure sections (Editors Picks layout)
        sections = re.split(r'(?=<h[23]\b)', scope, flags=re.IGNORECASE)
        for sec in sections:
            hm = re.search(
                r'^<h[23][^>]*>.*?<a[^>]+href=["\'](https?://(?:www\.)?blackedjav\.com/[^"\']+)["\'][^>]*>(.*?)</a>.*?</h[23]>',
                sec,
                re.DOTALL | re.IGNORECASE,
            )
            if not hm:
                continue
            vid_url = _normalize_url(hm.group(1))
            if not vid_url or vid_url in seen or any(ex in vid_url.lower() for ex in excluded_paths):
                continue
            text = utils.cleantext(re.sub(r'<[^>]+>', '', hm.group(2)).strip())
            if not text:
                text = vid_url.rstrip('/').rsplit('/', 1)[-1].upper()
            after_heading = sec[hm.end():]
            img = _extract_first_img(after_heading)
            seen.add(vid_url)
            results.append((text, vid_url, img, text))

        # 2. Fallback: inline date-based post links (e.g. All Time Most Viewed list/grid)
        for m in re.finditer(
            r'<a[^>]+href=["\'](https?://(?:www\.)?blackedjav\.com/index\.php/\d{4}/\d{2}/\d{2}/[^"\']+)["\'][^>]*>(.*?)</a>',
            scope,
            re.DOTALL | re.IGNORECASE,
        ):
            vid_url = _normalize_url(m.group(1))
            inner = m.group(2)
            if not vid_url or vid_url in seen:
                continue
            img = _extract_first_img(inner)
            text = utils.cleantext(re.sub(r'<[^>]+>', '', inner).strip())
            if not text:
                alt_m = re.search(r'(?:title|alt)=["\']([^"\']+)["\']', inner, re.IGNORECASE)
                text = utils.cleantext(alt_m.group(1)) if alt_m else vid_url.rstrip('/').rsplit('/', 1)[-1].upper()
            seen.add(vid_url)
            results.append((text, vid_url, img, text))

    return results


def _parse_next_page(listhtml):
    next_m = re.search(r'<a[^>]+class="[^"]*next page-numbers[^"]*"[^>]+href="([^"]+)"', listhtml, re.IGNORECASE)
    if not next_m:
        next_m = re.search(r'href="([^"]+)"[^>]*class="[^"]*next page-numbers[^"]*"', listhtml, re.IGNORECASE)
    if not next_m:
        return None, '', ''
    next_url = _normalize_url(next_m.group(1))
    np_m = re.search(r'/page/(\d+)/?', next_url)
    np = np_m.group(1) if np_m else ''
    pages = re.findall(r'class="page-numbers"[^>]*>(\d+)<', listhtml, re.IGNORECASE)
    lp = '/' + str(max(int(p) for p in pages)) if pages else ''
    return next_url, np, lp


def _extract_login_nonce(login_html):
    nonce_m = re.search(r'name="woocommerce-login-nonce"[^>]*value="([^"]+)"', login_html, re.IGNORECASE)
    if not nonce_m:
        nonce_m = re.search(r'value="([^"]+)"[^>]*name="woocommerce-login-nonce"', login_html, re.IGNORECASE)
    ref_m = re.search(r'name="_wp_http_referer"[^>]*value="([^"]+)"', login_html, re.IGNORECASE)
    nonce = nonce_m.group(1) if nonce_m else ''
    ref = ref_m.group(1) if ref_m else '/index.php/my-account/'
    return nonce, ref


def _extract_membership_url(video_html, current_url=''):
    """Find a linked membership/members-only video page inside entry-content."""
    scope = _extract_entry_content(video_html)

    excluded = ('/membership-levels', '/my-account', '/shop', '/category/', '/tag/', '?s=')
    cur_norm = _normalize_url(current_url).rstrip('/')

    # 1. Explicit "membership page" link (e.g. "Uncensored Version can be found on the membership page here")
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', scope, re.DOTALL | re.IGNORECASE):
        href = _normalize_url(m.group(1))
        text = re.sub(r'<[^>]+>', '', m.group(2)).strip().lower()
        if not href or not href.lower().startswith('https://blackedjav.com/'):
            continue
        if any(ex in href.lower() for ex in excluded) or href.rstrip('/') == cur_norm:
            continue
        if 'membership' in text or 'member' in text:
            return href

    # 2. Heading link pointing to an uncensored/decensored/member page on blackedjav.com
    for hm in re.finditer(r'<h[1-4][^>]*>(.*?)</h[1-4]>', scope, re.DOTALL | re.IGNORECASE):
        h_inner = hm.group(1)
        if not any(kw in h_inner.lower() for kw in ('membership', 'uncensored', 'decensored', 'member', 'full version')):
            continue
        am = re.search(r'<a[^>]+href=["\']([^"\']+)["\']', h_inner, re.IGNORECASE)
        if am:
            href = _normalize_url(am.group(1))
            if (
                href.lower().startswith('https://blackedjav.com/')
                and not any(ex in href.lower() for ex in excluded)
                and href.rstrip('/') != cur_norm
            ):
                return href

    return None


def _extract_subtitle_url(video_html):
    scope = _extract_entry_content(video_html)
    m = re.search(r'href=["\'](https?://[^"\']+\.(?:srt|vtt)(?:\?[^"\']*)?)["\']', scope, re.IGNORECASE)
    return _normalize_url(m.group(1)) if m else None


def _resolve_mixdrop_html(embed_html, embed_url):
    """Unpack MixDrop embed HTML and extract the direct stream URL."""
    if not embed_html:
        return None

    candidates = []
    for script_m in re.finditer(r'<script[^>]*>(.*?)</script>', embed_html, re.DOTALL | re.IGNORECASE):
        body = script_m.group(1)
        if jsunpack.detect(body):
            candidates.append(body)
    if not candidates and jsunpack.detect(embed_html):
        candidates.append(embed_html)

    for blob in candidates:
        try:
            unpacked = jsunpack.unpack(blob)
        except Exception:
            continue
        for pat in (
            r'MDCore\.wurl\s*=\s*["\']([^"\']+)["\']',
            r'wurl\s*=\s*["\']([^"\']+)["\']',
            r'vsrc\s*=\s*["\']([^"\']+)["\']',
            r'["\'](//[^"\'\s]+\.(?:mp4|m3u8)[^"\'\s]*)["\']',
        ):
            m = re.search(pat, unpacked, re.IGNORECASE)
            if m:
                raw = m.group(1).replace('\\/', '/')
                stream = 'https:' + raw if raw.startswith('//') else raw
                if stream.lower().startswith(('http://', 'https://')):
                    parsed = urllib_parse.urlparse(embed_url)
                    ref = '{0}://{1}/'.format(parsed.scheme or 'https', parsed.netloc)
                    return '{0}|Referer={1}&Origin={2}&User-Agent={3}'.format(
                        stream, ref, ref.rstrip('/'), utils.USER_AGENT
                    )
    return None


def _resolve_mixdrop(embed_url):
    """Fetch and unpack a MixDrop/mxdrop embed directly across mirrors."""
    m = MIXDROP_HOST_RE.match(embed_url)
    urls_to_try = [embed_url]
    if m:
        path = m.group(1)
        for host in ('mxdrop.click', 'mxdrop.to', 'm1xdrop.net', 'mixdrop.ag', 'mixdrop.ps'):
            alt = 'https://{0}/{1}'.format(host, path)
            if alt not in urls_to_try:
                urls_to_try.append(alt)

    for candidate_url in urls_to_try:
        try:
            embed_html = utils._getHtml(candidate_url, site.url, ignoreCertificateErrors=True)
        except Exception:
            continue
        if not embed_html:
            continue
        redir = re.search(r'window\.location\s*=\s*["\']([^"\']+)["\']', embed_html, re.IGNORECASE)
        if redir:
            next_url = _normalize_url(redir.group(1))
            if next_url.startswith('/'):
                parsed = urllib_parse.urlparse(candidate_url)
                next_url = '{0}://{1}{2}'.format(parsed.scheme or 'https', parsed.netloc, next_url)
            try:
                candidate_url = next_url
                embed_html = utils._getHtml(candidate_url, site.url, ignoreCertificateErrors=True)
            except Exception:
                continue
        resolved = _resolve_mixdrop_html(embed_html, candidate_url)
        if resolved:
            return resolved
    return None


def _is_login_gated(page_html):
    """Check only entry-content (not page CSS/head) for membership login walls."""
    if not page_html:
        return False
    scope = _extract_entry_content(page_html)
    scope_no_style = re.sub(r'<style[^>]*>.*?</style>', '', scope, flags=re.DOTALL | re.IGNORECASE)
    low = scope_no_style.lower()
    return (
        'woocommerce-form-login' in low
        or 'pmpro_content_message' in low
        or 'pmpro-no-access' in low
        or 'pmpro_card' in low
        or 'this content is for' in low
        or 'members only' in low
        or 'please log in' in low
        or 'must be logged in' in low
        or 'membership-levels' in low
    )


def _extract_mega_urls(video_html):
    """Extract Mega.nz download links and embed iframes from entry-content, deduped by file_id."""
    scope = _extract_entry_content(video_html)
    out = []
    seen_ids = set()
    for pat in (
        r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/(?:file|embed)/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)',
        r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/#!([A-Za-z0-9_-]+)!([A-Za-z0-9_-]+)',
    ):
        for m in re.finditer(pat, scope, re.IGNORECASE):
            file_id, key_b64 = m.group(1), m.group(2)
            if file_id in seen_ids:
                continue
            seen_ids.add(file_id)
            out.append('https://mega.nz/file/{0}#{1}'.format(file_id, key_b64))
    return out


def _expand_resolveurl_mirrors(iframe_urls):
    """Keep original non-Mega iframe URLs plus known ResolveURL-compatible MixDrop aliases."""
    out = []
    seen = set()
    for u in iframe_urls:
        if 'mega.nz' in u.lower() or 'mega.co.nz' in u.lower():
            continue
        if u not in seen:
            seen.add(u)
            out.append(u)
        m = MIXDROP_HOST_RE.match(u)
        if m:
            alias = 'https://mixdrop.ag/' + m.group(1)
            if alias not in seen:
                seen.add(alias)
                out.append(alias)
    return out


def _extract_stream_sources(video_html):
    """Extract embedded stream iframes and direct media URLs from a video post."""
    scope = _extract_entry_content(video_html)

    direct_urls = []
    iframe_urls = []
    seen = set()

    for pat in (
        r'<source[^>]+src=["\']([^"\']+)["\']',
        r'<video[^>]+src=["\']([^"\']+)["\']',
        r'["\'](https?://[^"\'\s<>]+\.(?:m3u8|mp4)(?:\?[^"\'\s<>]*)?)["\']',
    ):
        for m in re.finditer(pat, scope, re.IGNORECASE):
            u = _normalize_url(m.group(1))
            if u and u not in seen and u.lower().startswith(('http://', 'https://')):
                seen.add(u)
                direct_urls.append(u)

    for m in re.finditer(r'<iframe[^>]+src=["\']([^"\']+)["\']', scope, re.IGNORECASE):
        u = _normalize_url(m.group(1))
        if not u or u in seen:
            continue
        low = u.lower()
        if any(ad in low for ad in AD_IFRAME_HOSTS):
            continue
        if low.startswith(('http://', 'https://')):
            seen.add(u)
            iframe_urls.append(u)

    return direct_urls, iframe_urls


def _parse_categories_and_tags(home_html, kind='category'):
    items = {}
    pattern = r'href="(https?://(?:www\.)?blackedjav\.com/index\.php/{0}/[^"]+)"[^>]*>([^<]+)<'.format(kind)
    for url, label in re.findall(pattern, home_html, re.IGNORECASE):
        clean_url = _normalize_url(url)
        clean_label = utils.cleantext(label.strip())
        if clean_url and clean_label and clean_url not in items:
            items[clean_url] = clean_label
    return sorted(items.items(), key=lambda x: x[1].lower())


@site.register(default_mode=True)
def Main():
    site.add_dir('[COLOR violet]All Time Most Viewed[/COLOR]', site.url + 'index.php/all-time-most-viewed/', 'List', site.img_cat)
    site.add_dir('[COLOR violet]Editors Picks[/COLOR]', site.url + 'index.php/editors-picks/', 'List', site.img_cat)
    site.add_dir('[COLOR hotpink]New Releases[/COLOR]', site.url + 'index.php/category/new-releases/', 'List', site.img_cat)
    site.add_dir('[COLOR hotpink]Categories[/COLOR]', site.url, 'Categories', site.img_cat)
    site.add_dir('[COLOR hotpink]Tags[/COLOR]', site.url, 'Tags', site.img_tags)
    site.add_dir('[COLOR hotpink]Search[/COLOR]', site.url + '?s=', 'Search', site.img_search)
    if _is_logged_in():
        user = utils.addon.getSetting('bjuser') or 'Account'
        site.add_dir('[COLOR hotpink]Logout ({0})[/COLOR]'.format(user), '', 'BJLogin', site.img_logout, Folder=False)
    else:
        site.add_dir('[COLOR hotpink]Login[/COLOR]', '', 'BJLogin', site.img_login, Folder=False)
    List(site.url)


@site.register()
def List(url):
    listhtml = ''
    try:
        listhtml = utils.getHtml(url, site.url)
    except Exception as exc:
        utils.kodilog('BlackedJAV List getHtml error ({0}): {1}'.format(url, exc))

    cards = _parse_cards(listhtml) if listhtml else []

    # Fallback to uncached _getHtml if cache returned empty/truncated HTML (e.g. large 700KB+ Editors Picks page)
    if not cards:
        try:
            fresh_html = utils._getHtml(url, site.url)
            if fresh_html:
                listhtml = fresh_html
                cards = _parse_cards(listhtml)
        except Exception as exc:
            utils.kodilog('BlackedJAV List _getHtml fallback error ({0}): {1}'.format(url, exc))

    if not cards:
        utils.kodilog('BlackedJAV List found 0 cards for {0} (html_len={1})'.format(url, len(listhtml or '')))
        utils.eod()
        return

    for name, vid_url, img, desc in cards:
        contextmenu = []
        lookup_url = utils.addon_sys + '?mode=blackedjav.Lookupinfo&url=' + urllib_parse.quote_plus(vid_url)
        contextmenu.append(('[COLOR deeppink]Lookup info[/COLOR]', 'RunPlugin(' + lookup_url + ')'))
        site.add_download_link(name, vid_url, 'Playvid', img, desc, contextm=contextmenu)

    next_url, np, lp = _parse_next_page(listhtml)
    if next_url:
        site.add_dir('[COLOR hotpink]Next Page...[/COLOR] ({0}{1})'.format(np, lp), next_url, 'List', site.img_next)

    utils.eod()


@site.register()
def Categories(url):
    try:
        cathtml = utils.getHtml(url, site.url)
    except Exception:
        utils.eod()
        return
    for caturl, name in _parse_categories_and_tags(cathtml, 'category'):
        site.add_dir(name, caturl, 'List', '')
    utils.eod()


@site.register()
def Tags(url):
    try:
        taghtml = utils.getHtml(url, site.url)
    except Exception:
        utils.eod()
        return
    for tagurl, name in _parse_categories_and_tags(taghtml, 'tag'):
        site.add_dir(name, tagurl, 'List', '')
    utils.eod()


@site.register()
def Search(url, keyword=None):
    if not keyword:
        site.search_dir(url, 'Search')
    else:
        List(url + urllib_parse.quote_plus(keyword))


@site.register()
def BJLogin(logged=True):
    bjlogged = _is_logged_in()
    if not logged:
        bjlogged = False
        utils.addon.setSetting('bjlogged', 'false')

    if not bjlogged:
        bjuser = utils.addon.getSetting('bjuser') or ''
        bjpass = utils.addon.getSetting('bjpass') or ''
        if not bjuser:
            bjuser = utils._get_keyboard(default=bjuser, heading='Input your BlackedJAV username or email')
            if not bjuser:
                return
            bjpass = utils._get_keyboard(default=bjpass, heading='Input your BlackedJAV password', hidden=True)
            if not bjpass:
                return

        try:
            login_page = utils._getHtml(LOGIN_URL, site.url)
        except Exception:
            utils.notify('BlackedJAV Login', 'Could not load login page')
            return

        nonce, referer = _extract_login_nonce(login_page)
        if not nonce:
            if 'woocommerce-MyAccount-navigation' in login_page or 'customer-logout' in login_page:
                utils.addon.setSetting('bjlogged', 'true')
                utils.addon.setSetting('bjuser', bjuser)
                utils.addon.setSetting('bjpass', bjpass)
                _save_session_cookies()
                if logged:
                    utils.notify('BlackedJAV', 'Already logged in')
                    xbmc.executebuiltin('Container.Refresh')
                return
            utils.notify('BlackedJAV Login', 'Login form nonce not found')
            return

        form_data = {
            'username': bjuser,
            'password': bjpass,
            'wfls-email-verification': '',
            'rememberme': 'forever',
            'woocommerce-login-nonce': nonce,
            '_wp_http_referer': referer,
            'login': 'Log in',
        }
        try:
            response = _post_login_form(LOGIN_URL, form_data)
        except Exception as exc:
            utils.kodilog('BlackedJAV: login POST failed: {0}'.format(exc))
            utils.notify('BlackedJAV Login', 'Login request failed')
            return

        if ('woocommerce-MyAccount-navigation' in response or 'customer-logout' in response) and 'woocommerce-error' not in response:
            utils.addon.setSetting('bjlogged', 'true')
            utils.addon.setSetting('bjuser', bjuser)
            utils.addon.setSetting('bjpass', bjpass)
            saved_cnt = _save_session_cookies()
            try:
                utils.cache.table_name = 'cumination'
                utils.cache.cacheDelete('%get%')
            except Exception:
                pass
            utils.kodilog('BlackedJAV: login ok, wp_cookie={0}, saved_session={1}, cookies=[{2}]'.format(
                _has_wp_login_cookie(), saved_cnt, _cookie_debug_summary()
            ))
            utils.notify('BlackedJAV', 'Logged in as {0}'.format(bjuser))
        else:
            utils.kodilog('BlackedJAV: login rejected, error_in_resp={0}'.format('woocommerce-error' in (response or '')))
            utils.notify('BlackedJAV Login Failed', 'Please check your username or password')
            utils.addon.setSetting('bjlogged', 'false')
            if 'woocommerce-error' in (response or ''):
                utils.addon.setSetting('bjuser', '')
                utils.addon.setSetting('bjpass', '')
                _clear_session_cookies()
    else:
        clear = utils.selector('Clear stored BlackedJAV user & password?', ['Yes', 'No'], reverse=True)
        if not clear:
            return
        if clear == 'Yes':
            utils.addon.setSetting('bjuser', '')
            utils.addon.setSetting('bjpass', '')
        utils.addon.setSetting('bjlogged', 'false')
        _clear_session_cookies()
        try:
            acct_html = utils._getHtml(LOGIN_URL, site.url)
            logout_m = re.search(r'href="([^"]*customer-logout[^"]*)"', acct_html, re.IGNORECASE)
            if logout_m:
                utils._getHtml(_normalize_url(logout_m.group(1)), LOGIN_URL)
        except Exception:
            pass
        utils.notify('BlackedJAV', 'Logged out')

    if logged:
        xbmc.executebuiltin('Container.Refresh')


@site.register()
def Playvid(url, name, download=None):
    vp = utils.VideoPlayer(name, download)
    vp.progress.update(25, '[CR]Loading video page[CR]')
    try:
        videohtml = utils.getHtml(url, site.url)
    except Exception:
        vp.progress.close()
        return

    if not videohtml:
        vp.progress.close()
        return

    page_url = url
    front_direct, front_iframes = _extract_stream_sources(videohtml)
    front_mega = _extract_mega_urls(videohtml)
    direct_urls, iframe_urls, mega_urls = front_direct, front_iframes, front_mega

    # Always prefer the linked decensored/uncensored membership page whenever one exists
    member_url = _extract_membership_url(videohtml, url)
    has_creds = bool(utils.addon.getSetting('bjuser') and utils.addon.getSetting('bjpass'))
    has_front_streams = bool(front_direct or front_iframes or front_mega)

    if member_url and (has_creds or _is_logged_in() or not has_front_streams):
        deduped = _dedupe_blackedjav_cookies()
        restored = _restore_session_cookies()
        if _has_wp_login_cookie() and not os.path.isfile(_session_path()):
            _save_session_cookies()
        utils.kodilog('BlackedJAV: fetching {0} (restored={1}, deduped={2}, wp_cookie={3}, cookies=[{4}])'.format(
            member_url, restored, deduped, _has_wp_login_cookie(), _cookie_debug_summary()
        ))

        # Log exact Cookie header names that urllib will send on member_url
        try:
            _probe_req = urllib_request.Request(member_url)
            utils.cj.add_cookie_header(_probe_req)
            _sent_hdr = _probe_req.get_header('Cookie') or ''
            _sent_names = [kv.split('=', 1)[0].strip() for kv in _sent_hdr.split(';') if '=' in kv]
            utils.kodilog('BlackedJAV: probe Cookie header names={0} opener_cj_same={1}'.format(
                _sent_names, any(getattr(h, 'cookiejar', None) is utils.cj for h in getattr(urllib_request._opener, 'handlers', []))
            ))
        except Exception as exc:
            utils.kodilog('BlackedJAV: probe error: {0}'.format(exc))

        vp.progress.update(40, '[CR]Loading membership page[CR]')
        try:
            member_html = utils._getHtml(member_url, url)
        except Exception as exc:
            utils.kodilog('BlackedJAV: member_url fetch failed: {0}'.format(exc))
            member_html = ''

        m_direct, m_iframes = _extract_stream_sources(member_html)
        m_mega = _extract_mega_urls(member_html)

        # If the first fetch refreshed cf_clearance via FlareSolverr without cookies, re-inject our saved WP
        # session cookies and retry direct GET once BEFORE doing a full WooCommerce login POST!
        if not m_direct and not m_iframes and not m_mega:
            _restore_session_cookies()
            if _has_wp_login_cookie():
                utils.kodilog('BlackedJAV: retrying member_url with restored WP cookie before login')
                try:
                    member_html = utils._getHtml(member_url, url)
                except Exception as exc:
                    utils.kodilog('BlackedJAV: member_url cookie-retry failed: {0}'.format(exc))
                    member_html = ''
                m_direct, m_iframes = _extract_stream_sources(member_html)
                m_mega = _extract_mega_urls(member_html)

        # Only perform a full WooCommerce login if the session cookie is missing or expired server-side
        if not m_direct and not m_iframes and not m_mega and has_creds:
            ec_preview = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', _extract_entry_content(member_html or ''))).strip()[:160]
            utils.kodilog('BlackedJAV: no sources on member page (wp_cookie={0}, len={1}, ec="{2}"), refreshing login'.format(
                _has_wp_login_cookie(), len(member_html), ec_preview
            ))
            vp.progress.update(50, '[CR]Refreshing BlackedJAV login[CR]')
            BJLogin(logged=False)
            try:
                member_html = utils._getHtml(member_url, url)
            except Exception as exc:
                utils.kodilog('BlackedJAV: member_url retry failed: {0}'.format(exc))
                member_html = ''
            m_direct, m_iframes = _extract_stream_sources(member_html)
            m_mega = _extract_mega_urls(member_html)
            utils.kodilog('BlackedJAV: post-login fetch len={0} direct={1} iframes={2} mega={3}'.format(
                len(member_html), len(m_direct), len(m_iframes), len(m_mega)
            ))

        if m_direct or m_iframes or m_mega:
            _save_session_cookies()
            page_url = member_url
            videohtml = member_html
            direct_urls, iframe_urls, mega_urls = m_direct, m_iframes, m_mega
        elif not has_front_streams:
            utils.kodilog('BlackedJAV: still no sources on {0} (len={1}, wp_cookie={2}, gated={3})'.format(
                member_url, len(member_html), _has_wp_login_cookie(), _is_login_gated(member_html)
            ))
            vp.progress.close()
            if not has_creds or _is_login_gated(member_html):
                utils.notify('BlackedJAV', 'Membership login required — use Login in BlackedJAV menu')
            else:
                utils.notify('BlackedJAV', 'No playable video sources found on page')
            return
        else:
            utils.kodilog('BlackedJAV: membership page unavailable, falling back to front-page streams')

    subtitle_url = _extract_subtitle_url(videohtml)
    local_subtitle = _download_subtitle_local(subtitle_url, page_url) if subtitle_url else None
    sub_for_player = local_subtitle or subtitle_url

    if direct_urls:
        vp.progress.update(75, '[CR]Playing direct link[CR]')
        vp.progress.close()
        utils.playvid(
            direct_urls[0] + '|Referer=' + page_url + '&User-Agent=' + utils.USER_AGENT,
            name,
            download,
            subtitle=sub_for_player,
        )
        return

    # Stream Mega download/embed link directly via local AES-128-CTR Range proxy (full quality + seeking)
    if mega_urls:
        vp.progress.update(65, '[CR]Preparing Mega stream[CR]')
        for mega_url in mega_urls:
            proxy_url = mega_proxy.build_proxy_url(mega_url)
            if proxy_url:
                utils.kodilog('BlackedJAV: playing via local Mega proxy')
                vp.progress.close()
                utils.playvid(proxy_url, name, download, subtitle=sub_for_player, IA_check='skip')
                return
        utils.kodilog('BlackedJAV: Mega stream unavailable, falling back to mirror embeds')

    non_mega_iframes = [u for u in iframe_urls if 'mega.nz' not in u.lower() and 'mega.co.nz' not in u.lower()]
    if non_mega_iframes:
        # Try direct MixDrop unpacking first (handles newer mxdrop.sx mirrors even if ResolveURL lags)
        for iframe_url in non_mega_iframes:
            if MIXDROP_HOST_RE.match(iframe_url):
                vp.progress.update(75, '[CR]Resolving MixDrop stream[CR]')
                resolved = _resolve_mixdrop(iframe_url)
                if resolved:
                    vp.progress.close()
                    utils.playvid(resolved, name, download, subtitle=sub_for_player)
                    return

        vp.progress.update(80, '[CR]Resolving embedded stream[CR]')
        vp.play_from_link_list(_expand_resolveurl_mirrors(non_mega_iframes))
    else:
        vp.progress.close()
        utils.notify('BlackedJAV', 'No playable video sources found on page')


@site.register()
def Lookupinfo(url):
    lookup_list = [
        ('Actress', r'Actress:</strong>\s*</strong>.*?href="([^"]+)">([^<]+)<', ''),
        ('Studio', r'Studio Label:</strong>\s*</strong>\s*<a[^>]+href="([^"]+)">([^<]+)<', ''),
        ('Tags', r'href="(https?://(?:www\.)?blackedjav\.com/index\.php/tag/[^"]+)"[^>]*>([^<]+)<', ''),
        ('Categories', r'href="(https?://(?:www\.)?blackedjav\.com/index\.php/category/[^"]+)"[^>]*>([^<]+)<', ''),
    ]
    lookupinfo = utils.LookupInfo(site.url, url, 'blackedjav.List', lookup_list)
    lookupinfo.getinfo()
