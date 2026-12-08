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
import re
from six.moves import urllib_parse
import xbmc
from resources.lib import jsunpack, utils
from resources.lib.adultsite import AdultSite

site = AdultSite(
    'blackedjav',
    '[COLOR hotpink]BlackedJAV[/COLOR]',
    'https://blackedjav.com/',
    'https://i0.wp.com/blackedjav.com/wp-content/uploads/2020/03/cropped-LogoMakr_9arb3s-1.png?fit=512%2C512&ssl=1',
    'blackedjav',
)

LOGIN_URL = site.url + 'index.php/my-account/'
AD_IFRAME_HOSTS = ('chaturbate.com', 'bongacams.com', 'stripchat.com', 'livejasmin.com', 'exoclick', 'juicyads', 'trafficjunky')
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
        # Curated static pages (e.g. All Time Most Viewed / Editors Picks)
        content_m = re.search(r'<div[^>]+class="[^"]*entry-content[^"]*"[^>]*>(.*?)</div>\s*(?:<footer|<!--)', listhtml, re.DOTALL | re.IGNORECASE)
        scope = content_m.group(1) if content_m else listhtml
        for m in re.finditer(
            r'<a[^>]+href="(https?://(?:www\.)?blackedjav\.com/index\.php/\d{4}/\d{2}/\d{2}/[^"]+)"[^>]*>(.*?)</a>',
            scope,
            re.DOTALL | re.IGNORECASE,
        ):
            vid_url = _normalize_url(m.group(1))
            inner = m.group(2)
            if vid_url in seen:
                continue
            img_m = re.search(r'data-orig-file="([^"]+)"', inner, re.IGNORECASE) or re.search(r'<img[^>]+src="([^"]+)"', inner, re.IGNORECASE)
            img = _normalize_url(img_m.group(1)) if img_m else ''
            text = utils.cleantext(re.sub(r'<[^>]+>', '', inner).strip())
            if not text:
                alt_m = re.search(r'(?:title|alt)="([^"]+)"', inner, re.IGNORECASE)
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
        for host in ('mxdrop.to', 'm1xdrop.net', 'mixdrop.ag', 'mixdrop.ps'):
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
    scope = _extract_entry_content(page_html)
    scope_no_style = re.sub(r'<style[^>]*>.*?</style>', '', scope, flags=re.DOTALL | re.IGNORECASE)
    low = scope_no_style.lower()
    return (
        'woocommerce-form-login' in low
        or 'class="pmpro_content_message' in low
        or "class='pmpro_content_message" in low
        or 'this content is for' in low
        or 'please log in' in low
        or 'must be logged in' in low
    )


def _expand_resolveurl_mirrors(iframe_urls):
    """Keep original iframe URLs plus known ResolveURL-compatible MixDrop aliases."""
    out = []
    seen = set()
    for u in iframe_urls:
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
    try:
        listhtml = utils.getHtml(url, site.url)
    except Exception:
        utils.eod()
        return

    if not listhtml:
        utils.eod()
        return

    cards = _parse_cards(listhtml)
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
                utils.notify('BlackedJAV', 'Already logged in')
                xbmc.executebuiltin('Container.Refresh')
                return
            utils.notify('BlackedJAV Login', 'Login form nonce not found')
            return

        form_data = {
            'username': bjuser,
            'password': bjpass,
            'rememberme': 'forever',
            'woocommerce-login-nonce': nonce,
            '_wp_http_referer': referer,
            'login': 'Log in',
        }
        post_headers = {'Referer': LOGIN_URL}
        try:
            cf_ident = utils._cf_get_identity('blackedjav.com')
            if isinstance(cf_ident, dict) and cf_ident.get('user_agent'):
                post_headers['User-Agent'] = cf_ident['user_agent']
        except Exception:
            pass
        try:
            response = utils._postHtml(LOGIN_URL, form_data=form_data, headers=post_headers)
        except Exception:
            utils.notify('BlackedJAV Login', 'Login request failed')
            return

        if ('woocommerce-MyAccount-navigation' in response or 'customer-logout' in response) and 'woocommerce-error' not in response:
            utils.addon.setSetting('bjlogged', 'true')
            utils.addon.setSetting('bjuser', bjuser)
            utils.addon.setSetting('bjpass', bjpass)
            try:
                utils.cache.table_name = 'cumination'
                utils.cache.cacheDelete('%get%')
            except Exception:
                pass
            utils.notify('BlackedJAV', 'Logged in as {0}'.format(bjuser))
        else:
            utils.notify('BlackedJAV Login Failed', 'Please check your username or password')
            utils.addon.setSetting('bjlogged', 'false')
            utils.addon.setSetting('bjuser', '')
            utils.addon.setSetting('bjpass', '')
    else:
        clear = utils.selector('Clear stored BlackedJAV user & password?', ['Yes', 'No'], reverse=True)
        if not clear:
            return
        if clear == 'Yes':
            utils.addon.setSetting('bjuser', '')
            utils.addon.setSetting('bjpass', '')
        utils.addon.setSetting('bjlogged', 'false')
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
    direct_urls, iframe_urls = _extract_stream_sources(videohtml)

    # Premium/uncensored posts link to a separate membership page containing the player
    if not direct_urls and not iframe_urls:
        member_url = _extract_membership_url(videohtml, url)
        if member_url:
            vp.progress.update(45, '[CR]Loading membership page[CR]')
            page_url = member_url
            try:
                videohtml = utils._getHtml(member_url, url)
            except Exception:
                videohtml = ''

            direct_urls, iframe_urls = _extract_stream_sources(videohtml)

            # Only re-login if NO playable streams were found AND entry-content actually shows a login wall
            if not direct_urls and not iframe_urls and _is_login_gated(videohtml):
                if _is_logged_in() and utils.addon.getSetting('bjuser') and utils.addon.getSetting('bjpass'):
                    BJLogin(logged=False)
                    try:
                        videohtml = utils._getHtml(member_url, url)
                    except Exception:
                        videohtml = ''
                    direct_urls, iframe_urls = _extract_stream_sources(videohtml)

            if not direct_urls and not iframe_urls and _is_login_gated(videohtml):
                vp.progress.close()
                utils.notify('BlackedJAV', 'Membership login required — use Login in BlackedJAV menu')
                return

    subtitle_url = _extract_subtitle_url(videohtml)

    if direct_urls:
        vp.progress.update(75, '[CR]Playing direct link[CR]')
        vp.progress.close()
        utils.playvid(
            direct_urls[0] + '|Referer=' + page_url + '&User-Agent=' + utils.USER_AGENT,
            name,
            download,
            subtitle=subtitle_url,
        )
        return

    if iframe_urls:
        # Try direct MixDrop unpacking first (handles newer mxdrop.sx mirrors even if ResolveURL lags)
        for iframe_url in iframe_urls:
            if MIXDROP_HOST_RE.match(iframe_url):
                vp.progress.update(65, '[CR]Resolving MixDrop stream[CR]')
                resolved = _resolve_mixdrop(iframe_url)
                if resolved:
                    vp.progress.close()
                    utils.playvid(resolved, name, download, subtitle=subtitle_url)
                    return

        vp.progress.update(75, '[CR]Resolving embedded stream[CR]')
        vp.play_from_link_list(_expand_resolveurl_mirrors(iframe_urls))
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
