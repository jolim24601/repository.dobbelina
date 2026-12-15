'''
    Ultimate Whitecream
    Copyright (C) 2016 Whitecream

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

import re
import json
from resources.lib import utils
from resources.lib.adultsite import AdultSite
import xbmc


site = AdultSite('eporner', '[COLOR hotpink]Eporner[/COLOR]', 'https://www.eporner.com/', 'https://static-eu-cdn.eporner.com/new/logo.png', 'eporner')

getinput = utils._get_keyboard
lengthChoices = {'All': '', '0-15 min': 'duration_max=900', '15-30 min': 'duration_min=900&duration_max=1800', '30-60 min': 'duration_min=1800&duration_max=3600', '60+': 'duration_min=3600'}
qualityChoices = {'All': '', '720p+': 'quality=720', '1080p+': 'quality=1080', '4K': 'quality=2160'}
_QUALITY_HEIGHTS = {'All': 0, '720p+': 720, '1080p+': 1080, '4K': 2160}
MAX_INCLUDE_CATS = 5
MAX_EXCLUDE_CATS = 10
_CAT_CACHE = None

topCategoryChoices = (
    'Newest videos',
    'Best Videos',
    'Top rated',
    'Most viewed',
)
_TOP_LEVEL_PATHS = {
    'Best Videos': 'best-videos/',
    'Top rated': 'top-rated/',
    'Most viewed': 'most-viewed/',
    'Longest': 'longest/',
}
sortChoices = {
    'Newest videos': '',
    'Best Videos': 'SORT-top-weekly/',
    'Weekly Top': 'SORT-top-weekly/',
    'Monthly Top': 'SORT-top-monthly/',
    'Most viewed': 'SORT-most-viewed/',
    'Top rated': 'SORT-top-rated/',
    'Longest': 'SORT-longest/',
}
_SORT_ORDER = {
    'Newest videos': 1,
    'Best Videos': 2,
    'Weekly Top': 3,
    'Monthly Top': 4,
    'Most viewed': 5,
    'Top rated': 6,
    'Longest': 7,
}
searchSortChoices = {
    'Newest videos': '',
    'Best Videos': 'top-monthly/',
    'Weekly Top': 'top-monthly/',
    'Monthly Top': 'top-monthly/',
    'Most viewed': 'most-viewed/',
    'Top rated': 'top-rated/',
    'Longest': 'longest/',
}
_LEGACY_SORT_MAP = {
    'Most Recent': 'Newest videos',
    'Top Rated': 'Top rated',
    'Most Viewed': 'Most viewed',
}


def _get_length():
    val = utils.addon.getSetting("eplength") or 'All'
    return val if val in lengthChoices else 'All'


def _get_quality():
    val = utils.addon.getSetting("epquality") or 'All'
    return val if val in qualityChoices else 'All'


def _get_sort():
    val = utils.addon.getSetting("epsort") or 'Newest videos'
    val = _LEGACY_SORT_MAP.get(val, val)
    return val if val in sortChoices else 'Newest videos'


def _get_cat_list(setting_key, limit):
    raw = (utils.addon.getSetting(setting_key) or '').strip()
    if not raw:
        return []
    seen = set()
    out = []
    for part in raw.split(','):
        slug = part.strip().lower()
        if slug and slug != 'all' and slug not in seen:
            seen.add(slug)
            out.append(slug)
            if len(out) >= limit:
                break
    return out


def _get_include_cats():
    return _get_cat_list('epinclude', MAX_INCLUDE_CATS)


def _get_exclude_cats():
    return _get_cat_list('epexclude', MAX_EXCLUDE_CATS)


def _format_cat_summary(slugs):
    if not slugs:
        return 'None'
    pretty = [s.replace('-', ' ').title() for s in slugs]
    if len(pretty) <= 2:
        return ', '.join(pretty)
    return '{0}, {1} (+{2})'.format(pretty[0], pretty[1], len(pretty) - 2)


def _quality_param_for_height(min_height):
    if min_height >= 2160:
        return 'quality=2160'
    if min_height >= 1080:
        return 'quality=1080'
    if min_height >= 720:
        return 'quality=720'
    return ''


def _with_filters(url, eplength='All', epquality='All', include_global_quality=True, include_cats=None, exclude_cats=None):
    params = []
    q_height = _QUALITY_HEIGHTS.get(epquality, 0)
    if include_global_quality:
        from resources.lib import basics
        q_height = max(q_height, basics.get_min_quality_height())
    q_param = _quality_param_for_height(q_height)
    if q_param:
        params.append(q_param)
    l_param = lengthChoices.get(eplength, '')
    if l_param:
        params.append(l_param)
    if include_cats:
        params.append('include=' + ','.join(include_cats))
    if exclude_cats:
        params.append('exclude=' + ','.join(exclude_cats))
    if not params:
        return url
    sep = '&' if '?' in url else '?'
    return url + sep + '&'.join(params)


def _build_filtered_url(sort_name, include_cats=None, exclude_cats=None, eplength='All', epquality='All', include_global_quality=True):
    inc = list(include_cats or [])[:MAX_INCLUDE_CATS]
    inc_set = set(inc)
    exc = [c for c in (exclude_cats or []) if c not in inc_set][:MAX_EXCLUDE_CATS]

    if sort_name == 'Best Videos':
        base = site.url + 'best-videos/'
        return _with_filters(base, eplength, epquality, include_global_quality, include_cats=inc, exclude_cats=exc)

    if not inc and sort_name in _TOP_LEVEL_PATHS:
        base = site.url + _TOP_LEVEL_PATHS[sort_name]
        return _with_filters(base, eplength, epquality, include_global_quality, exclude_cats=exc)

    if inc:
        base = site.url + 'cat/' + '/'.join(inc) + '/' + sortChoices.get(sort_name, '')
    else:
        base = site.url + 'cat/all/' + sortChoices.get(sort_name, '')
    return _with_filters(base, eplength, epquality, include_global_quality, exclude_cats=exc)


def _fetch_categories():
    global _CAT_CACHE
    if _CAT_CACHE:
        return _CAT_CACHE
    url = site.url + 'cats/'
    cathtml = ''
    try:
        cathtml = utils.getHtml(url, site.url)
    except Exception:
        cathtml = ''
    if not cathtml or 'ctbinner' not in cathtml:
        try:
            fresh = utils._getHtml(url, site.url)
            if fresh:
                cathtml = fresh
        except Exception:
            pass
    if not cathtml:
        return []
    match = re.compile('class="ctbinner"[^=]+href="([^"]+)" title="([^"]+)"', re.DOTALL | re.IGNORECASE).findall(cathtml)
    cats = []
    seen = set()
    for href, title in match:
        m = re.search(r'/cat/([^/]+)/?', href, re.IGNORECASE)
        if not m:
            continue
        slug = m.group(1).strip().lower()
        if not slug or slug == 'all' or slug in seen:
            continue
        seen.add(slug)
        cats.append((slug, utils.cleantext(title).strip()))
    cats.sort(key=lambda x: x[1].lower())
    if cats:
        _CAT_CACHE = cats
    return cats


def _fix_ep_url(raw_url):
    u = (raw_url or '').replace('&amp;', '&').strip()
    if u.startswith('//'):
        return 'https:' + u
    if u.startswith('/'):
        return site.url[:-1] + u
    return u


def _extract_next_page(html):
    m = re.search(r"href=['\"]([^'\"]+)['\"][^>]*class=['\"][^'\"]*nmnext[^'\"]*['\"]", html, re.IGNORECASE)
    if not m:
        m = re.search(r"class=['\"][^'\"]*nmnext[^'\"]*['\"][^>]*href=['\"]([^'\"]+)['\"]", html, re.IGNORECASE)
    if not m:
        return None, ''
    next_url = _fix_ep_url(m.group(1))
    nums = re.findall(r'\d+', next_url.split('?', 1)[0])
    page = nums[-1] if nums else ''
    return next_url, page


@site.register(default_mode=True)
def Main():
    epsort = _get_sort()
    eplength = _get_length()
    epquality = _get_quality()
    inc_cats = _get_include_cats()
    exc_cats = _get_exclude_cats()
    site.add_dir('[COLOR violet]Sort: [/COLOR] [COLOR orange]{0}[/COLOR]'.format(epsort), '', 'EPSort', '', Folder=False)
    site.add_dir('[COLOR hotpink]Include Categories: [/COLOR] [COLOR orange]{0}[/COLOR]'.format(_format_cat_summary(inc_cats)), '', 'EPIncludeCats', '', Folder=False)
    site.add_dir('[COLOR hotpink]Exclude Categories: [/COLOR] [COLOR orange]{0}[/COLOR]'.format(_format_cat_summary(exc_cats)), '', 'EPExcludeCats', '', Folder=False)
    site.add_dir('[COLOR hotpink]Quality: [/COLOR] [COLOR orange]{0}[/COLOR]'.format(epquality), '', 'EPQuality', '', Folder=False)
    site.add_dir('[COLOR hotpink]Length: [/COLOR] [COLOR orange]{0}[/COLOR]'.format(eplength), '', 'EPLength', '', Folder=False)
    if inc_cats or exc_cats or epquality != 'All' or eplength != 'All':
        site.add_dir('[COLOR red]Clear Filters[/COLOR]', '', 'EPClearFilters', '', Folder=False)
    for label in topCategoryChoices:
        site.add_dir('[COLOR hotpink]{0}[/COLOR]'.format(label), _build_filtered_url(label, inc_cats, exc_cats, eplength, epquality), 'List', site.img_cat)
    site.add_dir('[COLOR hotpink]Categories[/COLOR]', site.url + 'cats/', 'Categories', site.img_cat)
    site.add_dir('[COLOR hotpink]Pornstars[/COLOR]', site.url + 'pornstar-list/', 'Pornstars', site.img_star)
    site.add_dir('[COLOR hotpink]Lists[/COLOR]', site.url, 'Lists', site.img_cat)
    site.add_dir('[COLOR hotpink]Search[/COLOR]', site.url + 'search/', 'Search', site.img_search)
    url = _build_filtered_url(epsort, inc_cats, exc_cats, eplength, epquality)

    List(url)


@site.register()
def List(url):
    url = url.replace('&amp;', '&')
    listhtml = ''
    try:
        listhtml = utils.getHtml(url, site.url)
    except Exception:
        listhtml = ''

    # If StorageServer returned a stale empty/error response, retry once uncached
    if not listhtml or 'data-vp=' not in listhtml:
        try:
            fresh = utils._getHtml(url, site.url)
            if fresh:
                listhtml = fresh
        except Exception:
            pass

    if not listhtml:
        utils.eod()
        return

    vids = listhtml.split('data-vp=')
    for i, vid in enumerate(vids):
        if i == 0:
            continue
        match = re.compile(r'href="([^"]+)".+?src="(http[^"]+)".+?alt="([^"]+)".+?Quality"><span>([^<]+)<.+?title="Duration">([^<]+)<', re.DOTALL | re.IGNORECASE).findall(vid)
        if match:
            videopage, img, name, hd, duration = match[0]
            name = utils.cleantext(name)
            site.add_download_link(name, _fix_ep_url(videopage), 'Playvid', img, name, duration=duration, quality=hd)

    next_url, page = _extract_next_page(listhtml)
    if next_url:
        label = 'Next Page ({})'.format(page) if page else 'Next Page'
        site.add_dir(label, next_url, 'List', site.img_next)
    utils.eod()


@site.register()
def EPSort():
    choice = utils.selector('Select sort order', _SORT_ORDER.keys(), sort_by=lambda x: _SORT_ORDER[x])
    if choice:
        utils.addon.setSetting('epsort', choice)
        xbmc.executebuiltin('Container.Refresh')


@site.register()
def EPIncludeCats():
    cats = _fetch_categories()
    if not cats:
        utils.notify('Eporner', 'Could not load categories')
        return
    current = set(_get_include_cats())
    labels = [name for _, name in cats]
    preselect = [i for i, (slug, _) in enumerate(cats) if slug in current]
    chosen = utils.dialog.multiselect('Include Categories (max {})'.format(MAX_INCLUDE_CATS), labels, preselect=preselect)
    if chosen is None:
        return
    selected_slugs = [cats[i][0] for i in chosen]
    if len(selected_slugs) > MAX_INCLUDE_CATS:
        selected_slugs = selected_slugs[:MAX_INCLUDE_CATS]
        utils.notify('Eporner', 'Using first {} included categories'.format(MAX_INCLUDE_CATS))
    utils.addon.setSetting('epinclude', ','.join(selected_slugs))
    xbmc.executebuiltin('Container.Refresh')


@site.register()
def EPExcludeCats():
    cats = _fetch_categories()
    if not cats:
        utils.notify('Eporner', 'Could not load categories')
        return
    current = set(_get_exclude_cats())
    labels = [name for _, name in cats]
    preselect = [i for i, (slug, _) in enumerate(cats) if slug in current]
    chosen = utils.dialog.multiselect('Exclude Categories (max {})'.format(MAX_EXCLUDE_CATS), labels, preselect=preselect)
    if chosen is None:
        return
    selected_slugs = [cats[i][0] for i in chosen]
    if len(selected_slugs) > MAX_EXCLUDE_CATS:
        selected_slugs = selected_slugs[:MAX_EXCLUDE_CATS]
        utils.notify('Eporner', 'Using first {} excluded categories'.format(MAX_EXCLUDE_CATS))
    utils.addon.setSetting('epexclude', ','.join(selected_slugs))
    xbmc.executebuiltin('Container.Refresh')


@site.register()
def EPClearFilters():
    utils.addon.setSetting('epinclude', '')
    utils.addon.setSetting('epexclude', '')
    utils.addon.setSetting('epquality', 'All')
    utils.addon.setSetting('eplength', 'All')
    utils.notify('Eporner', 'Filters cleared')
    xbmc.executebuiltin('Container.Refresh')


@site.register()
def EPLength():
    input = utils.selector('Select Length', lengthChoices.keys())
    if input:
        utils.addon.setSetting('eplength', input)
        xbmc.executebuiltin('Container.Refresh')


@site.register()
def EPQuality():
    order = {'All': 1, '720p+': 2, '1080p+': 3, '4K': 4}
    choice = utils.selector('Select Quality', order.keys(), sort_by=lambda x: order[x])
    if choice:
        utils.addon.setSetting('epquality', choice)
        xbmc.executebuiltin('Container.Refresh')


@site.register()
def Playvid(url, name, download=None):
    vp = utils.VideoPlayer(name, download)
    vp.progress.update(25, "[CR]Loading video page[CR]")
    try:
        listhtml = utils._getHtml(url, site.url)
    except Exception:
        vp.progress.close()
        return
    embed_matches = re.compile("vid = '(.+?)'.+?hash = '(.+?)'", re.DOTALL | re.IGNORECASE).findall(listhtml or '')
    if not embed_matches:
        vp.progress.close()
        utils.notify('Eporner', 'No playable video found')
        return
    vid, s = embed_matches[0]
    hash = ''.join((encode_base_n(int(s[lb:lb + 8], 16), 36) for lb in range(0, 32, 8)))
    jsonUrl = 'https://www.eporner.com/xhr/video/' + vid + '?hash=' + hash + '&domain=www.eporner.com&fallback=false&embed=true&supportedFormats=dash,mp4'
    try:
        listJson = utils._getHtml(jsonUrl, url)
        videoJson = json.loads(listJson)
    except Exception:
        vp.progress.close()
        utils.notify('Eporner', 'Failed to load video sources')
        return
    vp.progress.update(75, "[CR]Loading video page[CR]")
    mp4_sources = (videoJson.get('sources') or {}).get('mp4') or {}
    videoArray = {k: v['src'] for k, v in mp4_sources.items() if isinstance(v, dict) and v.get('src')}
    if not videoArray:
        vp.progress.close()
        utils.notify('Eporner', 'No playable MP4 streams found')
        return
    videourl = utils.prefquality(videoArray, sort_by=lambda x: int(''.join([y for y in x if y.isdigit()]) or 0), reverse=True)
    if videourl:
        vp.play_from_direct_link(videourl)
    else:
        vp.progress.close()


@site.register()
def Categories(url):
    epsort = _get_sort()
    eplength = _get_length()
    epquality = _get_quality()
    exc_cats = _get_exclude_cats()
    cathtml = ''
    try:
        cathtml = utils.getHtml(url, site.url)
    except Exception:
        cathtml = ''
    if not cathtml or 'ctbinner' not in cathtml:
        try:
            fresh = utils._getHtml(url, site.url)
            if fresh:
                cathtml = fresh
        except Exception:
            pass
    if not cathtml:
        utils.eod()
        return
    match = re.compile('class="ctbinner"[^=]+href="([^"]+)" title="([^"]+)"[^:]+img src="([^"]+)"', re.DOTALL | re.IGNORECASE).findall(cathtml)
    for catpage, name, img in sorted(match, key=lambda x: x[1]):
        catpage = _fix_ep_url(catpage)
        if sortChoices[epsort]:
            catpage = catpage.rstrip('/') + '/' + sortChoices[epsort]
        catpage = _with_filters(catpage, eplength, epquality, exclude_cats=exc_cats)

        site.add_dir(name, catpage, 'List', '')
    utils.eod()


@site.register()
def Pornstars(url):
    eplength = _get_length()
    epquality = _get_quality()
    cathtml = ''
    try:
        cathtml = utils.getHtml(url, site.url)
    except Exception:
        cathtml = ''
    if not cathtml or 'mbprofile' not in cathtml:
        try:
            fresh = utils._getHtml(url, site.url)
            if fresh:
                cathtml = fresh
        except Exception:
            pass
    if not cathtml:
        utils.eod()
        return
    match = re.compile(r'class="mbprofile"[^=]+href="([^"]+)" title="([^"]+)".+?img src="([^"]+)".+?Videos:[^>]+>(\d+)<', re.DOTALL | re.IGNORECASE).findall(cathtml)
    for catpage, name, img, count in match:
        name = utils.cleantext(name) + "[COLOR deeppink] " + count + "[/COLOR]"
        catpage = _fix_ep_url(catpage)
        catpage = _with_filters(catpage, eplength, epquality)
        site.add_dir(name, catpage, 'List', '')
    next_url, page = _extract_next_page(cathtml)
    if next_url:
        label = 'Next Page ({})'.format(page) if page else 'Next Page'
        site.add_dir(label, next_url, 'Pornstars', site.img_next)
    utils.eod()


@site.register()
def Lists(url):
    eplength = _get_length()
    epquality = _get_quality()
    lists = {}
    lists['HD Porn 1080p Videos - Recent'] = site.url + 'cat/hd-1080p/'
    lists['HD Porn 1080p Videos - Top Rated'] = site.url + 'cat/hd-1080p/SORT-top-rated/'
    lists['HD Porn 1080p Videos - Longest'] = site.url + 'cat/hd-1080p/SORT-longest/'
    lists['60 FPS Porn Videos - Recent'] = site.url + 'cat/60fps/'
    lists['60 FPS Porn Videos - Top Rated'] = site.url + 'cat/60fps/SORT-top-rated/'
    lists['60 FPS Porn Videos - Longest'] = site.url + 'cat/60fps/SORT-longest/'
    lists['Popular Porn Videos'] = site.url + 'cat/popular-videos/'
    lists['Best HD Porn Videos'] = site.url + 'cat/top-rated/'
    lists['Currently Watched Porn Videos'] = site.url + 'cat/currently/'
    lists['4K Porn Ultra HD - Recent'] = site.url + 'cat/4k-porn/'
    lists['4K Porn Ultra HD - Top Rated'] = site.url + 'cat/4k-porn/SORT-top-rated/'
    lists['4K Porn Ultra HD - Longest'] = site.url + 'cat/4k-porn/SORT-longest/'
    lists['HD Sex Porn Videos - Recent'] = site.url + 'cat/hd-sex/'
    lists['HD Sex Porn Videos - Top Rated'] = site.url + 'cat/hd-sex/SORT-top-rated/'
    lists['HD Sex Porn Videos - Longest'] = site.url + 'cat/hd-sex/SORT-longest/'
    lists['Amateur Porn Videos - Recent'] = site.url + 'cat/amateur/'
    lists['Amateur Porn Videos - Top Rated'] = site.url + 'cat/amateur/SORT-top-rated/'
    lists['Amateur Porn Videos - Longest'] = site.url + 'cat/amateur/SORT-longest/'
    lists['Solo Girls Porn Videos - Recent'] = site.url + 'cat/solo/'
    lists['Solo Girls Porn Videos - Top Rated'] = site.url + 'cat/solo/top-rated/'
    lists['Solo Girls Porn Videos - Longest'] = site.url + 'cat/solo/longest/'
    lists['VR Porn Videos - Recent'] = site.url + 'cat/vr-porn/'
    lists['VR Porn Videos - Top Rated'] = site.url + 'cat/vr-porn/SORT-top-rated/'
    lists['VR Porn Videos - Longest'] = site.url + 'cat/vr-porn/SORT-longest/'
    url = utils.selector('Select', lists)
    if not url:
        utils.eod()
        return
    url = _with_filters(url, eplength, epquality)
    List(url)


@site.register()
def Search(url, keyword=None):
    searchUrl = url
    if not keyword:
        site.search_dir(url, 'Search')
    else:
        title = keyword.replace(' ', '+')
        searchUrl = searchUrl.rstrip('/') + '/' + title + '/'
        epsort = _get_sort()
        sort_suffix = searchSortChoices.get(epsort, '')
        if sort_suffix:
            searchUrl = searchUrl + sort_suffix
        from resources.lib import basics
        if basics.is_capturing():
            searchUrl = _with_filters(searchUrl, eplength='All', epquality='All', include_global_quality=True)
        else:
            searchUrl = _with_filters(
                searchUrl,
                _get_length(),
                _get_quality(),
                include_global_quality=True,
                include_cats=_get_include_cats(),
                exclude_cats=_get_exclude_cats(),
            )
        List(searchUrl)


def encode_base_n(num, n, table=None):
    FULL_TABLE = '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
    if not table:
        table = FULL_TABLE[:n]

    if n > len(table):
        raise ValueError('base %d exceeds table length %d' % (n, len(table)))

    if num == 0:
        return table[0]

    ret = ''
    while num:
        ret = table[num % n] + ret
        num = num // n
    return ret
