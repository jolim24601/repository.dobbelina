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
import re
from six.moves import urllib_parse
import xbmc
from resources.lib import utils
from resources.lib.adultsite import AdultSite

site = AdultSite(
    'ltxjav',
    '[COLOR hotpink]LtxJav[/COLOR]',
    'https://ltxjav.com/',
    'https://ltxjav.com/favicon-192.png',
    'ltxjav',
)

SORT_OPTIONS = (
    ('newest', 'Most Recent'),
    ('views', 'Most Viewed'),
    ('longest', 'Longest'),
    ('oldest', 'Oldest'),
)
SORT_LABELS = dict(SORT_OPTIONS)


def _get_sort():
    val = (utils.addon.getSetting('ltxjavsort') or 'newest').strip().lower()
    return val if val in SORT_LABELS else 'newest'


def _normalize_url(raw_url):
    if not raw_url:
        return ''
    u = html_module.unescape(raw_url.strip()).replace('\\/', '/')
    if u.startswith('//'):
        return 'https:' + u
    if u.startswith('/'):
        return site.url.rstrip('/') + u
    return u


def _to_api_list_url(url):
    """Normalize /videos?... links into /videos/list?... JSON API URLs with current sort."""
    parsed = urllib_parse.urlparse(url)
    path = parsed.path or '/videos/list'
    if path in ('', '/', '/videos', '/videos/'):
        path = '/videos/list'
    qs = urllib_parse.parse_qs(parsed.query, keep_blank_values=False)
    if path == '/videos/list':
        if 'sort' not in qs:
            qs['sort'] = [_get_sort()]
        if 'page' not in qs:
            qs['page'] = ['1']
    query = urllib_parse.urlencode([(k, v[0]) for k, v in qs.items()])
    return urllib_parse.urlunparse((
        parsed.scheme or 'https',
        parsed.netloc or 'ltxjav.com',
        path,
        '',
        query,
        '',
    ))


def _parse_json_videos(raw_text):
    """Parse /videos/list JSON response -> (cards, total_pages)."""
    data = json.loads(raw_text)
    items = data.get('items') or []
    total_pages = int(data.get('totalPages') or 1)
    cards = []
    seen = set()
    for item in items:
        slug = (item.get('slug') or '').strip()
        if not slug:
            continue
        vid_url = site.url + 'video/' + slug
        if vid_url in seen:
            continue
        seen.add(vid_url)
        name = utils.cleantext(item.get('title') or slug.upper())
        # Prefer full JPG poster on media CDN; fall back to local webp thumbnail
        img = _normalize_url(item.get('player') or item.get('thumbnail') or '')
        duration = (item.get('dur') or '').strip()
        meta_parts = []
        if item.get('idol_name'):
            meta_parts.append(item['idol_name'])
        if item.get('views_label'):
            meta_parts.append(item['views_label'])
        if item.get('ago'):
            meta_parts.append(item['ago'])
        desc = ' · '.join(meta_parts) if meta_parts else name
        cards.append((name, vid_url, img, desc, duration))
    return cards, total_pages


def _parse_html_cards(page_html):
    """Parse server-rendered vid-card blocks (used on /search?q=... and /idol/<slug>)."""
    cards = []
    seen = set()
    for m in re.finditer(
        r'<a[^>]+href=["\'](/video/[^"\']+)["\'][^>]*class=["\'][^"\']*vid-card[^"\']*["\'][^>]*>(.*?)</a>',
        page_html,
        re.DOTALL | re.IGNORECASE,
    ):
        vid_url = _normalize_url(m.group(1))
        if not vid_url or vid_url in seen:
            continue
        block = m.group(2)
        seen.add(vid_url)

        title_m = re.search(r'class=["\'][^"\']*line-clamp-2[^"\']*["\'][^>]*>(.*?)</div>', block, re.DOTALL | re.IGNORECASE)
        if title_m:
            name = utils.cleantext(re.sub(r'<[^>]+>', '', title_m.group(1)).strip())
        else:
            alt_m = re.search(r'<img[^>]+alt=["\']([^"\']+)["\']', block, re.IGNORECASE)
            name = utils.cleantext(alt_m.group(1)) if alt_m else vid_url.rstrip('/').rsplit('/', 1)[-1].upper()

        img_m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', block, re.IGNORECASE)
        img = _normalize_url(img_m.group(1)) if img_m else ''

        dur_m = re.search(r'<span[^>]+bottom-2[^>]*>\s*([0-9:]+)\s*</span>', block, re.IGNORECASE)
        duration = dur_m.group(1).strip() if dur_m else ''

        idol_m = re.search(r'text-on-surface-dim["\'][^>]*>\s*([^<]+)', block, re.IGNORECASE)
        views_m = re.search(r'text-on-surface-faint["\'][^>]*>(.*?)</div>', block, re.DOTALL | re.IGNORECASE)
        meta_parts = []
        if idol_m and idol_m.group(1).strip():
            meta_parts.append(utils.cleantext(idol_m.group(1).strip()))
        if views_m:
            vt = utils.cleantext(re.sub(r'<[^>]+>', '', views_m.group(1)).strip())
            if vt:
                meta_parts.append(vt)
        desc = ' · '.join(meta_parts) if meta_parts else name
        cards.append((name, vid_url, img, desc, duration))
    return cards


def _extract_js_array(page_html, var_name):
    m = re.search(r'const\s+{0}\s*=\s*(\[.*?\]);'.format(re.escape(var_name)), page_html, re.DOTALL)
    if not m:
        return []
    try:
        arr = json.loads(m.group(1))
        return arr if isinstance(arr, list) else []
    except Exception:
        return []


def _extract_embed_stream(embed_html):
    """Extract HLS .m3u8 / .mp4 stream URL and optional subtitle track from /embed/<slug>."""
    if not embed_html:
        return None, None
    clean = embed_html.replace('\\/', '/')
    stream_url = None
    for pat in (
        r'file\s*:\s*["\'](https?://[^"\']+\.(?:m3u8|mp4)(?:\?[^"\']*)?)["\']',
        r'["\'](https?://[^"\'\s<>]+\.m3u8(?:\?[^"\'\s<>]*)?)["\']',
        r'["\'](https?://[^"\'\s<>]+\.mp4(?:\?[^"\'\s<>]*)?)["\']',
    ):
        m = re.search(pat, clean, re.IGNORECASE)
        if m:
            stream_url = _normalize_url(m.group(1))
            break

    sub_m = re.search(r'["\'](https?://[^"\'\s<>]+\.(?:vtt|srt)(?:\?[^"\'\s<>]*)?)["\']', clean, re.IGNORECASE)
    subtitle_url = _normalize_url(sub_m.group(1)) if sub_m else None
    return stream_url, subtitle_url


@site.register(default_mode=True)
def Main():
    sort_label = SORT_LABELS.get(_get_sort(), 'Most Recent')
    site.add_dir('[COLOR hotpink]Sort by:[/COLOR] [COLOR orange]{0}[/COLOR]'.format(sort_label), '', 'SelectSort', site.img_cat, Folder=False)
    site.add_dir('[COLOR violet]Jasna LTX Restored[/COLOR]', site.url + 'videos/list?category=ltx-restored&page=1', 'List', site.img_cat)
    site.add_dir('[COLOR violet]Uncensored[/COLOR]', site.url + 'videos/list?category=uncensored&page=1', 'List', site.img_cat)
    site.add_dir('[COLOR hotpink]Categories[/COLOR]', site.url + 'videos', 'Categories', site.img_cat)
    site.add_dir('[COLOR hotpink]Tags[/COLOR]', site.url + 'videos', 'Tags', site.img_tags)
    site.add_dir('[COLOR hotpink]Studios[/COLOR]', site.url + 'videos', 'Studios', site.img_cat)
    site.add_dir('[COLOR hotpink]Idols[/COLOR]', site.url + 'idols/list?page=1', 'Idols', site.img_cat)
    site.add_dir('[COLOR hotpink]Search[/COLOR]', site.url + 'search?q=', 'Search', site.img_search)
    List(site.url + 'videos/list?page=1')


@site.register()
def SelectSort():
    labels = [label for _, label in SORT_OPTIONS]
    cur = _get_sort()
    pre = next((i for i, (k, _) in enumerate(SORT_OPTIONS) if k == cur), 0)
    choice = utils.dialog.select('Sort LtxJav videos by', labels, preselect=pre)
    if choice >= 0:
        key, label = SORT_OPTIONS[choice]
        utils.addon.setSetting('ltxjavsort', key)
        utils.notify('LtxJav', 'Sorted by {0}'.format(label))
        xbmc.executebuiltin('Container.Refresh')


@site.register()
def List(url):
    parsed = urllib_parse.urlparse(url)
    path = parsed.path or ''
    is_json_endpoint = path in ('', '/', '/videos', '/videos/', '/videos/list')
    fetch_url = _to_api_list_url(url) if is_json_endpoint else url

    try:
        raw = utils.getHtml(fetch_url, site.url)
    except Exception:
        utils.eod()
        return

    if not raw:
        utils.eod()
        return

    if is_json_endpoint and raw.lstrip().startswith('{'):
        try:
            cards, total_pages = _parse_json_videos(raw)
        except Exception:
            utils.eod()
            return
        qs = urllib_parse.parse_qs(urllib_parse.urlparse(fetch_url).query)
        cur_page = int((qs.get('page') or ['1'])[0])
        next_url = None
        if cur_page < total_pages:
            qs['page'] = [str(cur_page + 1)]
            next_query = urllib_parse.urlencode([(k, v[0]) for k, v in qs.items()])
            next_url = site.url + 'videos/list?' + next_query
            np, lp = str(cur_page + 1), '/' + str(total_pages)
        else:
            np, lp = '', ''
    else:
        cards = _parse_html_cards(raw)
        next_url, np, lp = None, '', ''
        cur_m = re.search(r'aria-current=["\']page["\'][^>]*data-page=["\'](\d+)["\']', raw, re.IGNORECASE)
        cur_page = int(cur_m.group(1)) if cur_m else 1
        next_m = re.search(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*data-page=["\']{0}["\']'.format(cur_page + 1), raw, re.IGNORECASE)
        if next_m:
            next_url = _normalize_url(next_m.group(1))
            np = str(cur_page + 1)

    for name, vid_url, img, desc, duration in cards:
        contextmenu = []
        lookup_url = utils.addon_sys + '?mode=ltxjav.Lookupinfo&url=' + urllib_parse.quote_plus(vid_url)
        contextmenu.append(('[COLOR deeppink]Lookup info[/COLOR]', 'RunPlugin(' + lookup_url + ')'))
        site.add_download_link(name, vid_url, 'Playvid', img, desc, duration=duration, contextm=contextmenu)

    if next_url:
        site.add_dir('[COLOR hotpink]Next Page...[/COLOR] ({0}{1})'.format(np, lp), next_url, 'List', site.img_next)

    utils.eod()


@site.register()
def Categories(url):
    try:
        page_html = utils.getHtml(url, site.url)
    except Exception:
        utils.eod()
        return
    for item in _extract_js_array(page_html, 'javCategories'):
        slug = item.get('slug')
        name = item.get('name')
        if slug and name:
            site.add_dir(utils.cleantext(name), site.url + 'videos/list?cat=' + urllib_parse.quote_plus(slug) + '&page=1', 'List', '')
    utils.eod()


@site.register()
def Tags(url):
    try:
        page_html = utils.getHtml(url, site.url)
    except Exception:
        utils.eod()
        return
    tags = _extract_js_array(page_html, 'tags')
    for item in sorted(tags, key=lambda x: (x.get('name') or '').lower()):
        code = item.get('code') or item.get('slug')
        name = item.get('name')
        if code and name:
            site.add_dir(utils.cleantext(name), site.url + 'videos/list?tag=' + urllib_parse.quote_plus(code) + '&page=1', 'List', '')
    utils.eod()


@site.register()
def Studios(url):
    try:
        page_html = utils.getHtml(url, site.url)
    except Exception:
        utils.eod()
        return
    studios = _extract_js_array(page_html, 'studios')
    for item in studios:
        slug = item.get('slug')
        name = item.get('name')
        if slug and name:
            site.add_dir(utils.cleantext(name), site.url + 'videos/list?studio=' + urllib_parse.quote_plus(slug) + '&page=1', 'List', '')
    utils.eod()


@site.register()
def Idols(url):
    try:
        raw = utils.getHtml(url, site.url)
        data = json.loads(raw)
    except Exception:
        utils.eod()
        return

    items = data.get('items') or []
    total_pages = int(data.get('totalPages') or 1)
    for item in items:
        uname = (item.get('user_name') or '').strip()
        name = utils.cleantext(item.get('name') or uname)
        if not uname:
            continue
        img = _normalize_url(item.get('avatar') or '')
        site.add_dir(name, site.url + 'idol/' + uname, 'List', img)

    qs = urllib_parse.parse_qs(urllib_parse.urlparse(url).query)
    cur_page = int((qs.get('page') or ['1'])[0])
    if cur_page < total_pages:
        qs['page'] = [str(cur_page + 1)]
        next_url = site.url + 'idols/list?' + urllib_parse.urlencode([(k, v[0]) for k, v in qs.items()])
        site.add_dir('[COLOR hotpink]Next Page...[/COLOR] ({0}/{1})'.format(cur_page + 1, total_pages), next_url, 'Idols', site.img_next)

    utils.eod()


@site.register()
def Search(url, keyword=None):
    if not keyword:
        site.search_dir(url, 'Search')
    else:
        List(url + urllib_parse.quote_plus(keyword))


@site.register()
def Playvid(url, name, download=None):
    vp = utils.VideoPlayer(name, download)
    vp.progress.update(30, '[CR]Loading LtxJav stream[CR]')

    embed_url = None
    slug_m = re.search(r'/video/([^/?#]+)', url)
    if slug_m:
        embed_url = site.url + 'embed/' + slug_m.group(1)
    else:
        try:
            page_html = utils.getHtml(url, site.url)
        except Exception:
            page_html = ''
        em = re.search(r'<iframe[^>]+src=["\']([^"\']*/embed/[^"\']+)["\']', page_html, re.IGNORECASE)
        if em:
            embed_url = _normalize_url(em.group(1))

    if not embed_url:
        vp.progress.close()
        utils.notify('LtxJav', 'Could not locate video embed')
        return

    try:
        embed_html = utils._getHtml(embed_url, url)
    except Exception:
        vp.progress.close()
        utils.notify('LtxJav', 'Could not load video embed')
        return

    stream_url, subtitle_url = _extract_embed_stream(embed_html)
    if not stream_url:
        vp.progress.close()
        utils.notify('LtxJav', 'No playable video stream found')
        return

    vp.progress.update(80, '[CR]Starting playback[CR]')
    vp.progress.close()
    play_url = '{0}|Referer={1}&Origin={2}&User-Agent={3}'.format(
        stream_url,
        site.url,
        site.url.rstrip('/'),
        utils.USER_AGENT,
    )
    utils.playvid(play_url, name, download, subtitle=subtitle_url)


@site.register()
def Lookupinfo(url):
    lookup_list = [
        ('Idol', r'href="(/idol/[^"]+)"[^>]*>(?:<[^>]+>)*\s*([^<]+)<', ''),
        ('Studio', r'href="(/videos\?studio=[^"]+)"[^>]*>([^<]+)<', ''),
        ('Category', r'href="(/videos\?(?:category|cat)=[^"]+)"[^>]*>([^<]+)<', ''),
        ('Tag', r'href="(/videos\?tag=[^"]+)"[^>]*>([^<]+)<', ''),
    ]
    lookupinfo = utils.LookupInfo(site.url, url, 'ltxjav.List', lookup_list)
    lookupinfo.getinfo()
