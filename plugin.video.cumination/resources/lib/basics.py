import os.path
import re
import sqlite3
import threading
import six
from six.moves import urllib_parse
import shutil
from kodi_six import xbmc, xbmcaddon, xbmcplugin, xbmcgui, xbmcvfs
import os
import sys

__scriptname__ = "Cumination"
__author__ = "Cumination"
__scriptid__ = "plugin.video.cumination"

addon_handle = int(sys.argv[1]) if len(sys.argv) > 1 and str(sys.argv[1]).lstrip('-').isdigit() else -1
addon_sys = sys.argv[0] if len(sys.argv) > 0 and str(sys.argv[0]).startswith('plugin://') else 'plugin://plugin.video.cumination/'
addon = xbmcaddon.Addon()
TRANSLATEPATH = xbmcvfs.translatePath if six.PY3 else xbmc.translatePath

rootDir = addon.getAddonInfo('path')
if rootDir[-1] == ';':
    rootDir = rootDir[0:-1]
rootDir = TRANSLATEPATH(rootDir)
resDir = os.path.join(rootDir, 'resources')
imgDir = os.path.join(resDir, 'images')
aboutDir = os.path.join(resDir, 'about')
profileDir = addon.getAddonInfo('profile')
profileDir = TRANSLATEPATH(profileDir)
cookiePath = os.path.join(profileDir, 'cookies.lwp')
if addon.getSetting('custom_favorites') == 'true':
    fav_path = addon.getSetting('favorites_path')
    if fav_path == '':
        fav_path = profileDir
    favoritesdb = os.path.join(fav_path, 'favorites.db')
else:
    favoritesdb = os.path.join(profileDir, 'favorites.db')
customSitesDir = os.path.join(profileDir, 'custom_sites')
tempDir = os.path.join(profileDir, 'temp')
queuePath = os.path.join(profileDir, 'current_queue.json')

cuminationicon = TRANSLATEPATH(os.path.join(rootDir, 'icon.png'))
changelog = TRANSLATEPATH(os.path.join(rootDir, 'changelog.txt'))


if not os.path.exists(profileDir):
    os.makedirs(profileDir)

if not os.path.exists(customSitesDir):
    os.makedirs(customSitesDir)

if not os.path.exists(tempDir):
    os.makedirs(tempDir)

KODIVER = float(xbmcaddon.Addon('xbmc.addon').getAddonInfo('version')[:4])

_settings_cache = {}
_directory_items = []
_queue_items = []
_pending_prefetch = None
_eod_called = False
current_play_context = {}
silent_skip = False
skip_played = False
_capture_tls = threading.local()


def refresh_invocation(argv=None):
    """Reset per-invocation state for Kodi's reuselanguageinvoker."""
    global addon_handle, addon_sys, _pending_prefetch, _eod_called, current_play_context, silent_skip, skip_played
    args = argv if argv is not None else sys.argv
    addon_handle = int(args[1]) if len(args) > 1 and str(args[1]).lstrip('-').isdigit() else -1
    if len(args) > 0 and str(args[0]).startswith('plugin://'):
        addon_sys = args[0]
    _settings_cache.clear()
    del _directory_items[:]
    del _queue_items[:]
    _pending_prefetch = None
    _eod_called = False
    current_play_context = {}
    silent_skip = False
    skip_played = False
    _capture_tls.items = None
    _capture_tls.dirs = None
    utils_mod = sys.modules.get('resources.lib.utils')
    if utils_mod is not None:
        utils_mod.addon_handle = addon_handle
        utils_mod.addon_sys = addon_sys

_NEXT_PAGE_LABEL_RE = re.compile(r'\bnext(?:\s+page)?\b', re.IGNORECASE)
_KODI_FMT_RE = re.compile(r'\[/?[^\]]+\]')


def set_pending_prefetch(req):
    global _pending_prefetch
    _pending_prefetch = req


def _maybe_record_next_prefetch(name, url, mode, is_folder):
    global _pending_prefetch
    if not is_folder or not url or not mode:
        return
    url_str = str(url).strip()
    if not url_str.lower().startswith(('http://', 'https://')):
        return
    mode_str = str(mode)
    if mode_str.startswith(('favorites.', 'multisearch.', 'utils.')):
        return
    clean_label = _KODI_FMT_RE.sub('', str(name or '')).strip()
    if not clean_label or 'next video' in clean_label.lower():
        return
    if _NEXT_PAGE_LABEL_RE.search(clean_label):
        parsed = urllib_parse.urlsplit(url_str)
        referer = '{}://{}/'.format(parsed.scheme, parsed.netloc) if parsed.scheme and parsed.netloc else ''
        _pending_prefetch = {
            'kind': 'url',
            'url': url_str,
            'referer': referer,
            'mode': mode_str,
        }


def start_capture():
    items = []
    _capture_tls.items = items
    _capture_tls.dirs = []
    return items


def stop_capture():
    items = getattr(_capture_tls, 'items', None)
    _capture_tls.items = None
    _capture_tls.dirs = None
    return items if items is not None else []


def stop_capture_with_dirs():
    items = getattr(_capture_tls, 'items', None)
    dirs = getattr(_capture_tls, 'dirs', None)
    _capture_tls.items = None
    _capture_tls.dirs = None
    return (items if items is not None else []), (dirs if dirs is not None else [])


def is_capturing():
    return getattr(_capture_tls, 'items', None) is not None

MIN_DURATION_MINUTES = (0, 5, 10, 15, 20, 30, 45, 60)
MIN_DURATION_LABELS = ('Off', '5+ min', '10+ min', '15+ min', '20+ min', '30+ min', '45+ min', '60+ min')
MIN_QUALITY_HEIGHTS = (0, 720, 1080, 1440, 2160)
MIN_QUALITY_LABELS = ('Off', '720p+ (HD)', '1080p+ (FHD)', '1440p+ (2K)', '2160p (4K)')


def get_setting(key):
    val = _settings_cache.get(key)
    if val is None:
        val = addon.getSetting(key)
        _settings_cache[key] = val
    return val


def clear_settings_cache():
    _settings_cache.clear()


def get_min_duration_minutes():
    raw = (get_setting('min_duration') or '0').strip()
    if raw.isdigit():
        idx = int(raw)
        if 0 <= idx < len(MIN_DURATION_MINUTES):
            return MIN_DURATION_MINUTES[idx]
    return 0


def get_min_duration_label():
    raw = (get_setting('min_duration') or '0').strip()
    if raw.isdigit():
        idx = int(raw)
        if 0 <= idx < len(MIN_DURATION_LABELS):
            return MIN_DURATION_LABELS[idx]
    return 'Off'


def get_min_quality_height():
    raw = (get_setting('min_quality') or '0').strip()
    if raw.isdigit():
        idx = int(raw)
        if 0 <= idx < len(MIN_QUALITY_HEIGHTS):
            return MIN_QUALITY_HEIGHTS[idx]
    return 0


def get_min_quality_label():
    raw = (get_setting('min_quality') or '0').strip()
    if raw.isdigit():
        idx = int(raw)
        if 0 <= idx < len(MIN_QUALITY_LABELS):
            return MIN_QUALITY_LABELS[idx]
    return 'Off'


def parse_quality_height(quality):
    """Parse common video quality badges (e.g. '720p', '1080p HD', '2K (1440p)', '4K', 'HD', 'SD') into pixel height.

    Returns int height (e.g. 480, 720, 1080, 1440, 2160), or None if empty or unparseable.
    """
    if not quality:
        return None
    s = re.sub(r'\[/?[^\]]+\]', '', str(quality)).strip().upper()
    if not s:
        return None

    # Explicit pixel height like '1080P', '2K (1440P)', '4K (2160P)', '720P HD', '360P'
    p_matches = re.findall(r'(\d{3,4})\s*P\b', s)
    if p_matches:
        return max(int(x) for x in p_matches)

    if s.isdigit():
        val = int(s)
        if 144 <= val <= 4320:
            return val

    # Named labels (order matters: check 8K/4K/UHD/2K/QHD/FULLHD/FHD before HD)
    for token, height in (
        ('8K', 4320),
        ('4K', 2160),
        ('UHD', 2160),
        ('2K', 1440),
        ('QHD', 1440),
        ('FULLHD', 1080),
        ('FULL HD', 1080),
        ('FHD', 1080),
        ('HD', 720),
        ('SD', 480),
        ('LD', 360),
    ):
        if re.search(r'(?<![A-Z0-9])' + re.escape(token) + r'(?![A-Z0-9])', s):
            return height

    return None


def parse_duration_seconds(duration):
    """Parse common video duration strings (e.g. '18:42', '1:05:10', '24min', '1h 20m', '90sec') into seconds.

    Returns int seconds, or None if duration is empty or unparseable.
    """
    if not duration:
        return None
    s = str(duration).strip()
    if not s:
        return None
    s = re.sub(r'\[/?[^\]]+\]', '', s).strip()
    if not s:
        return None
    low = s.lower()

    # HH:MM:SS or MM:SS
    colon_match = re.search(r'(\d+):(\d+)(?::(\d+))?', low)
    if colon_match:
        a, b, c = colon_match.groups()
        if c is not None:
            return int(a) * 3600 + int(b) * 60 + int(c)
        return int(a) * 60 + int(b)

    # Human formats: "1h 20m", "24 min", "15m 30s", "90sec"
    total = 0
    matched = False
    for pat, mult in (
        (r'(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)\b', 3600),
        (r'(\d+(?:\.\d+)?)\s*(?:minutes?|mins?|m)\b', 60),
        (r'(\d+(?:\.\d+)?)\s*(?:seconds?|secs?|s)\b', 1),
    ):
        m = re.search(pat, low)
        if m:
            total += int(float(m.group(1)) * mult)
            matched = True
    if matched:
        return total

    if low.isdigit():
        return int(low)
    return None


def cum_image(filename, custom=False):
    if filename.startswith('http'):
        return filename
    else:
        img = os.path.join(customSitesDir if custom else imgDir, filename)
        return img


def eod(handle=None, cache=True):
    global _pending_prefetch, _eod_called
    if is_capturing():
        return
    if _eod_called:
        return
    _eod_called = True
    if handle is None:
        handle = addon_handle
    if _queue_items:
        try:
            from resources.lib import play_queue
            play_queue.save_queue(queuePath, list(_queue_items))
        except Exception:
            pass
        del _queue_items[:]
    if _directory_items:
        xbmcplugin.addDirectoryItems(handle, _directory_items, len(_directory_items))
        del _directory_items[:]
    viewtype = None
    if get_setting('customview') == 'true':
        skin = xbmc.getSkinDir().lower()
        viewtype = 55 if 'estuary' in skin else 50
        setview = get_setting('setview')
        if ';' in setview:
            currentskin, viewno = setview.split(';')
            if currentskin == skin:
                viewtype = viewno
    xbmcplugin.endOfDirectory(handle, cacheToDisc=cache)
    req = _pending_prefetch
    _pending_prefetch = None
    if req:
        try:
            from resources.lib import prefetch
            prefetch.write_prefetch_request(prefetch.default_cache_dir(profileDir), req)
            xbmc.executebuiltin('NotifyAll(plugin.video.cumination, prefetch_next)')
        except Exception:
            pass
    if viewtype is not None:
        xbmc.sleep(100)
        xbmc.executebuiltin("Container.SetViewMode(%s)" % str(viewtype))


def addImgLink(name, url, mode):
    if is_capturing():
        return True
    u = (sys.argv[0]
         + "?url=" + urllib_parse.quote_plus(url)
         + "&mode=" + str(mode)
         + "&name=" + urllib_parse.quote_plus(name))
    liz = xbmcgui.ListItem(name)
    if KODIVER < 19.8:
        liz.setInfo(type='pictures', infoLabels={'title': name})
    liz.setArt({'thumb': url, 'icon': url, 'poster': url})
    _directory_items.append((u, liz, False))
    return True


def addDownLink(name, url, mode, iconimage, desc='', stream=None, fav='add', noDownload=False, contextm=None, fanart=None, duration='', quality=''):
    if is_capturing():
        if url and mode:
            _capture_tls.items.append({
                'name': name,
                'url': url,
                'mode': str(mode),
                'iconimage': iconimage or '',
                'desc': desc or '',
                'stream': stream,
                'noDownload': noDownload,
                'fanart': fanart,
                'duration': duration or '',
                'quality': quality or '',
            })
        return True
    contextMenuItems = []
    favtext = "Remove from" if fav == 'del' else "Add to"  # fav == 'add' or 'del'
    dname = desc == name
    u = (sys.argv[0]
         + "?url=" + urllib_parse.quote_plus(url)
         + "&mode=" + str(mode)
         + "&name=" + urllib_parse.quote_plus(name))
    dwnld = (sys.argv[0]
             + "?url=" + urllib_parse.quote_plus(url)
             + "&mode=" + str(mode)
             + "&download=" + str(1)
             + "&name=" + urllib_parse.quote_plus(name))
    favorite = (sys.argv[0]
                + "?url=" + urllib_parse.quote_plus(url)
                + "&fav=" + fav
                + "&favmode=" + str(mode)
                + "&mode=" + str('favorites.Favorites')
                + "&img=" + urllib_parse.quote_plus(iconimage)
                + "&name=" + urllib_parse.quote_plus(name)
                + "&duration=" + duration
                + "&quality=" + quality)
    ok = True
    if not iconimage:
        iconimage = cuminationicon
    raw_duration = duration or ''
    secs = parse_duration_seconds(raw_duration) if raw_duration else None
    duration_in_name = get_setting('duration_in_name') == 'true'
    if raw_duration:
        if duration_in_name:
            dur_tag = " [COLOR deeppink]" + raw_duration + "[/COLOR]"
            name = name + dur_tag if six.PY3 else (name.decode('utf-8') + dur_tag).encode('utf-8')
    width = None
    if quality:
        if get_setting('quality_in_name') == 'true':
            quality = " [COLOR orange]" + quality + "[/COLOR]"
            name = name + quality if six.PY3 else (name.decode('utf-8') + quality).encode('utf-8')
        else:
            width, height = get_resolution(quality)
    if dname or not desc:
        desc = name
        if raw_duration and not duration_in_name:
            dur_tag = " [COLOR deeppink]" + raw_duration + "[/COLOR]"
            desc = desc + dur_tag if six.PY3 else (desc.decode('utf-8') + dur_tag).encode('utf-8')
    liz = xbmcgui.ListItem(name)
    if KODIVER > 19.8:
        vtag = liz.getVideoInfoTag()
        vtag.setMediaType('movie')
        vtag.setTitle(name)
        vtag.setGenres(['Porn'])
        if secs is not None and secs > 0:
            vtag.setDuration(secs)
        if desc:
            vtag.setPlot(desc)
            vtag.setPlotOutline(desc)
        if width:
            vtag.addVideoStream(xbmc.VideoStreamDetail(width=width, height=height, codec='h264'))
        else:
            vtag.addVideoStream(xbmc.VideoStreamDetail(codec='h264'))
    else:
        if secs is not None and secs > 0:
            liz.setInfo(type="Video", infoLabels={"Duration": secs})
        if desc:
            liz.setInfo(type="Video", infoLabels={"Title": name, "plot": desc, "plotoutline": desc})
        else:
            liz.setInfo(type="Video", infoLabels={"Title": name})
        if width:
            video_streaminfo = {'codec': 'h264', 'width': width, 'height': height}
        else:
            video_streaminfo = {'codec': 'h264'}
        liz.addStreamInfo('video', video_streaminfo)

    if not fanart:
        fanart = os.path.join(rootDir, 'fanart.jpg')
        if get_setting('posterfanart') == 'true':
            fanart = iconimage

    liz.setArt({'thumb': iconimage, 'icon': "DefaultVideo.png", 'poster': iconimage, 'fanart': fanart})

    if stream:
        liz.setProperty('IsPlayable', 'true')

    if contextm:
        if isinstance(contextm, list):
            for i in contextm:
                if isinstance(i, tuple):
                    contextMenuItems.append(i)
        else:
            if isinstance(contextm, tuple):
                contextMenuItems.append(contextm)
    favorder = get_setting("favorder") or 'date added'
    if fav == 'del' and favorder == 'date added':
        favorite_move_to_top = (sys.argv[0]
                                + "?url=" + urllib_parse.quote_plus(url)
                                + "&fav=" + 'move_to_top'
                                + "&favmode=" + str(mode)
                                + "&mode=" + str('favorites.Favorites')
                                + "&img=" + urllib_parse.quote_plus(iconimage)
                                + "&name=" + urllib_parse.quote_plus(name)
                                + "&duration=" + urllib_parse.quote_plus(duration)
                                + "&quality=" + urllib_parse.quote_plus(quality))
        contextMenuItems.append(('[COLOR hotpink]Move favorite to Top[/COLOR]', 'RunPlugin(' + favorite_move_to_top + ')'))
        favorite_move_up = (sys.argv[0]
                            + "?url=" + urllib_parse.quote_plus(url)
                            + "&fav=" + 'move_up'
                            + "&favmode=" + str(mode)
                            + "&mode=" + str('favorites.Favorites')
                            + "&img=" + urllib_parse.quote_plus(iconimage)
                            + "&name=" + urllib_parse.quote_plus(name)
                            + "&duration=" + urllib_parse.quote_plus(duration)
                            + "&quality=" + urllib_parse.quote_plus(quality))
        contextMenuItems.append(('[COLOR hotpink]Move favorite Up[/COLOR]', 'RunPlugin(' + favorite_move_up + ')'))
        favorite_move_down = (sys.argv[0]
                              + "?url=" + urllib_parse.quote_plus(url)
                              + "&fav=" + 'move_down'
                              + "&favmode=" + str(mode)
                              + "&mode=" + str('favorites.Favorites')
                              + "&img=" + urllib_parse.quote_plus(iconimage)
                              + "&name=" + urllib_parse.quote_plus(name)
                              + "&duration=" + urllib_parse.quote_plus(duration)
                              + "&quality=" + urllib_parse.quote_plus(quality))
        contextMenuItems.append(('[COLOR hotpink]Move favorite Down[/COLOR]', 'RunPlugin(' + favorite_move_down + ')'))
        favorite_move_to_bottom = (sys.argv[0]
                                   + "?url=" + urllib_parse.quote_plus(url)
                                   + "&fav=" + 'move_to_bottom'
                                   + "&favmode=" + str(mode)
                                   + "&mode=" + str('favorites.Favorites')
                                   + "&img=" + urllib_parse.quote_plus(iconimage)
                                   + "&name=" + urllib_parse.quote_plus(name)
                                   + "&duration=" + urllib_parse.quote_plus(duration)
                                   + "&quality=" + urllib_parse.quote_plus(quality))
        contextMenuItems.append(('[COLOR hotpink]Move favorite to Bottom[/COLOR]', 'RunPlugin(' + favorite_move_to_bottom + ')'))
    contextMenuItems.append(('[COLOR hotpink]' + favtext + ' favorites[/COLOR]', 'RunPlugin(' + favorite + ')'))
    if fav == 'del':
        edit_cats_url = (sys.argv[0]
                         + "?url=" + urllib_parse.quote_plus(url)
                         + "&mode=favorites.edit_fav_categories")
        contextMenuItems.append(('[COLOR deepskyblue]Edit categories...[/COLOR]', 'RunPlugin(' + edit_cats_url + ')'))
    if not noDownload:
        contextMenuItems.append(('[COLOR hotpink]Download Video[/COLOR]', 'RunPlugin(' + dwnld + ')'))

    suggest_site = str(mode).split('.')[0] if '.' in str(mode) else ''
    suggest_url = (sys.argv[0]
                   + "?mode=multisearch.Suggest"
                   + "&url=" + urllib_parse.quote_plus(url)
                   + "&name=" + urllib_parse.quote_plus(name)
                   + "&channel=" + urllib_parse.quote_plus(suggest_site))
    contextMenuItems.append(('[COLOR deepskyblue]Search suggested terms...[/COLOR]', 'RunPlugin(' + suggest_url + ')'))

    add_keyword_url = (sys.argv[0]
                       + "?mode=" + str('utils.addKeywordFromContext')
                       + "&name=" + urllib_parse.quote_plus(name))
    contextMenuItems.append(('[COLOR hotpink]Add to Search Keywords[/COLOR]', 'RunPlugin(' + add_keyword_url + ')'))

    min_len_url = sys.argv[0] + "?mode=utils.setMinDuration"
    contextMenuItems.append(
        ('[COLOR deepskyblue]Min length: {}[/COLOR]'.format(get_min_duration_label()), 'RunPlugin(' + min_len_url + ')'))
    min_qual_url = sys.argv[0] + "?mode=utils.setMinQuality"
    contextMenuItems.append(
        ('[COLOR deepskyblue]Min quality: {}[/COLOR]'.format(get_min_quality_label()), 'RunPlugin(' + min_qual_url + ')'))
    settings_url = (sys.argv[0]
                    + "?mode=" + str('utils.openSettings'))
    contextMenuItems.append(
        ('[COLOR hotpink]Addon settings[/COLOR]', 'RunPlugin(' + settings_url + ')'))
    setview = (sys.argv[0]
               + "?mode=" + str('utils.setview'))
    contextMenuItems.append(
        ('[COLOR hotpink]Set this view as default[/COLOR]', 'RunPlugin(' + setview + ')'))
    liz.addContextMenuItems(contextMenuItems, replaceItems=False)
    _directory_items.append((u, liz, False))
    if url and mode:
        _queue_items.append({'url': url, 'mode': str(mode), 'name': name})
    return True


def get_resolution(quality):
    resolution = (None, None)
    try:
        quality = str(quality).upper()

        if quality.endswith('P'):
            quality = quality[:-1]
        if quality.isdigit():
            resolution = (int(quality) * 16 // 9, int(quality))
        resolutions = {'SD': (640, 480), 'FULLHD': (1920, 1080), 'FHD': (1920, 1080), '2K': (2560, 1440), '4K': (3840, 2160), 'UHD': (3840, 2160), 'HD': (1280, 720), '8K': (7680, 4320)}
        for x in resolutions.keys():
            if x in quality:
                quality = x
                break

        if quality in resolutions.keys():
            resolution = resolutions[quality]
        if len(quality) > 0 and resolution == (None, None):
            xbmc.log("@@@@Cumination: Quality format error: " + str(quality), xbmc.LOGERROR)
    except:
        xbmc.log("@@@@Cumination: Quality format error: " + str(quality), xbmc.LOGERROR)
    return resolution


def addDir(name, url, mode, iconimage=None, page=None, channel=None, section=None, keyword='', Folder=True, about=None,
           custom=False, list_avail=True, listitem_id=None, custom_list=False, contextm=None, desc=''):
    if is_capturing():
        dirs = getattr(_capture_tls, 'dirs', None)
        if dirs is not None and Folder and url and mode:
            dirs.append({
                'name': name or '',
                'url': url,
                'mode': str(mode),
                'iconimage': iconimage or '',
                'page': page,
                'channel': channel,
                'section': section,
                'keyword': keyword or '',
            })
        return True
    u = (sys.argv[0]
         + "?url=" + urllib_parse.quote_plus(url)
         + "&mode=" + str(mode)
         + "&page=" + str(page)
         + "&channel=" + str(channel)
         + "&section=" + str(section)
         + "&keyword=" + urllib_parse.quote_plus(keyword)
         + "&name=" + urllib_parse.quote_plus(name))
    ok = True
    if not iconimage:
        iconimage = cuminationicon
    liz = xbmcgui.ListItem(name)
    fanart = os.path.join(rootDir, 'fanart.jpg')
    art = {'thumb': iconimage, 'icon': "DefaultFolder.png", 'fanart': fanart}
    if get_setting('posterfanart') == 'true':
        fanart = iconimage
        art.update({'poster': iconimage})
    liz.setArt(art)

    if KODIVER > 19.8:
        vtag = liz.getVideoInfoTag()
        vtag.setTitle(name)
        if desc:
            vtag.setPlot(desc)
            vtag.setPlotOutline(desc)
    else:
        liz.setInfo(type="Video", infoLabels={"Title": name})
        if desc:
            liz.setInfo(type="Video", infoLabels={"Title": name, "plot": desc, "plotoutline": desc})
    contextMenuItems = []
    if contextm:
        if isinstance(contextm, list):
            for i in contextm:
                if isinstance(i, tuple):
                    contextMenuItems.append(i)
        else:
            if isinstance(contextm, tuple):
                contextMenuItems.append(contextm)
    if about:
        about_url = (sys.argv[0]
                     + "?mode=" + str('main.about_site')
                     + "&img=" + urllib_parse.quote_plus(iconimage)
                     + "&name=" + urllib_parse.quote_plus(name)
                     + "&about=" + str(about)
                     + "&custom=" + str(custom))
        contextMenuItems.append(
            ('[COLOR hotpink]About site[/COLOR]', 'RunPlugin(' + about_url + ')'))
    if len(keyword) >= 1:
        keyw = (sys.argv[0]
                + "?mode=" + str('utils.delKeyword')
                + "&keyword=" + urllib_parse.quote_plus(keyword))
        keywedit = (sys.argv[0]
                    + "?mode=" + str('utils.newSearch')
                    + "&keyword=" + urllib_parse.quote_plus(keyword))
        keywcopy = (sys.argv[0]
                    + "?mode=" + str('utils.copySearch')
                    + "&keyword=" + urllib_parse.quote_plus(keyword))
        contextMenuItems.append(('[COLOR hotpink]Remove keyword[/COLOR]', 'RunPlugin(' + keyw + ')'))
        contextMenuItems.append(('[COLOR hotpink]Edit keyword[/COLOR]', 'RunPlugin(' + keywedit + ')'))
        contextMenuItems.append(('[COLOR hotpink]Copy keyword[/COLOR]', 'RunPlugin(' + keywcopy + ')'))
    if list_avail:
        list_item_name = 'Add item to ...'
        list_url = (sys.argv[0]
                    + "?url=" + urllib_parse.quote_plus(url)
                    + "&favmode=" + str(mode)
                    + "&mode=" + str('favorites.add_listitem')
                    + "&img=" + urllib_parse.quote_plus(iconimage)
                    + "&name=" + urllib_parse.quote_plus(name))
        contextMenuItems.append(('[COLOR hotpink]%s[/COLOR]' % list_item_name, 'RunPlugin(' + list_url + ')'))
    if listitem_id:
        move_listitem_url = (sys.argv[0]
                             + "?mode=" + str('favorites.move_listitem')
                             + "&listitem_id=" + str(listitem_id))
        contextMenuItems.append(('[COLOR hotpink]Move item to ...[/COLOR]', 'RunPlugin(' + move_listitem_url + ')'))
        listitem_url = (sys.argv[0]
                        + "?mode=" + str('favorites.remove_listitem')
                        + "&listitem_id=" + str(listitem_id))
        contextMenuItems.append(('[COLOR hotpink]Remove from list[/COLOR]', 'RunPlugin(' + listitem_url + ')'))
        moveupitem_url = (sys.argv[0]
                          + "?mode=" + str('favorites.moveup_listitem')
                          + "&listitem_id=" + str(listitem_id))
        contextMenuItems.append(('[COLOR hotpink]Move item Up[/COLOR]', 'RunPlugin(' + moveupitem_url + ')'))
        movedownitem_url = (sys.argv[0]
                            + "?mode=" + str('favorites.movedown_listitem')
                            + "&listitem_id=" + str(listitem_id))
        contextMenuItems.append(('[COLOR hotpink]Move item Down[/COLOR]', 'RunPlugin(' + movedownitem_url + ')'))

    if custom_list:
        editlist_url = (sys.argv[0]
                        + "?mode=" + str('favorites.edit_list')
                        + "&rowid=" + str(url))
        contextMenuItems.append(('[COLOR hotpink]Edit name[/COLOR]', 'RunPlugin(' + editlist_url + ')'))
        dellist_url = (sys.argv[0]
                       + "?mode=" + str('favorites.remove_list')
                       + "&rowid=" + str(url))
        contextMenuItems.append(('[COLOR hotpink]Remove list[/COLOR]', 'RunPlugin(' + dellist_url + ')'))
        moveuplist_url = (sys.argv[0]
                          + "?mode=" + str('favorites.moveup_list')
                          + "&rowid=" + str(url))
        contextMenuItems.append(('[COLOR hotpink]Move list Up[/COLOR]', 'RunPlugin(' + moveuplist_url + ')'))
        movedownlist_url = (sys.argv[0]
                            + "?mode=" + str('favorites.movedown_list')
                            + "&rowid=" + str(url))
        contextMenuItems.append(('[COLOR hotpink]Move list Down[/COLOR]', 'RunPlugin(' + movedownlist_url + ')'))

    add_keyword_url = (sys.argv[0]
                       + "?mode=" + str('utils.addKeywordFromContext')
                       + "&name=" + urllib_parse.quote_plus(name))
    contextMenuItems.append(('[COLOR hotpink]Add to Search Keywords[/COLOR]', 'RunPlugin(' + add_keyword_url + ')'))

    min_len_url = sys.argv[0] + "?mode=utils.setMinDuration"
    contextMenuItems.append(
        ('[COLOR deepskyblue]Min length: {}[/COLOR]'.format(get_min_duration_label()), 'RunPlugin(' + min_len_url + ')'))
    min_qual_url = sys.argv[0] + "?mode=utils.setMinQuality"
    contextMenuItems.append(
        ('[COLOR deepskyblue]Min quality: {}[/COLOR]'.format(get_min_quality_label()), 'RunPlugin(' + min_qual_url + ')'))
    settings_url = (sys.argv[0]
                    + "?mode=" + str('utils.openSettings'))
    contextMenuItems.append(
        ('[COLOR hotpink]Addon settings[/COLOR]', 'RunPlugin(' + settings_url + ')'))
    setview = (sys.argv[0]
               + "?mode=" + str('utils.setview'))
    contextMenuItems.append(
        ('[COLOR hotpink]Set this view as default[/COLOR]', 'RunPlugin(' + setview + ')'))
    liz.addContextMenuItems(contextMenuItems, replaceItems=False)
    _directory_items.append((u, liz, Folder))
    _maybe_record_next_prefetch(name, url, mode, Folder)
    return True


def searchDir(url, mode, page=None, alphabet=None):
    keywords_sorted = get_setting('keywords_sorted') == 'true'
    if not alphabet:
        addDir('[COLOR hotpink]One time search[/COLOR]', url, 'utils.oneSearch', cum_image('cum-search.png'), page=page, channel=mode, Folder=False)
        addDir('[COLOR hotpink]Add Keyword[/COLOR]', url, 'utils.newSearch', cum_image('cum-search.png'), '', mode, Folder=False)
        addDir('[COLOR hotpink]Alphabetical[/COLOR]', url, 'utils.alphabeticalSearch', cum_image('cum-search.png'), '', mode)
        if keywords_sorted:
            addDir('[COLOR hotpink]Unsorted Keywords[/COLOR]', url, 'utils.setUnsorted', cum_image('cum-search.png'), '', mode, Folder=False)
        else:
            addDir('[COLOR hotpink]Sorted Keywords[/COLOR]', url, 'utils.setSorted', cum_image('cum-search.png'), '', mode, Folder=False)
    conn = sqlite3.connect(favoritesdb)
    c = conn.cursor()

    try:
        if alphabet:
            c.execute("SELECT * FROM keywords WHERE keyword LIKE ? ORDER BY keyword ASC", (alphabet.lower() + '%', ))
        else:
            if keywords_sorted:
                c.execute("SELECT * FROM keywords ORDER by keyword")
            else:
                c.execute("SELECT * FROM keywords ORDER BY rowid DESC")
        for (keyword,) in c.fetchall():
            keyword = keyword if six.PY3 else keyword.encode('utf8')
            keyword = urllib_parse.unquote_plus(keyword)
            name = '[COLOR deeppink]' + keyword + '[/COLOR]'
            addDir(name, url, mode, cum_image('cum-search.png'), page=page, keyword=keyword)
    except:
        pass
    conn.close()
    eod()


def keys():
    ret = {}
    conn = sqlite3.connect(favoritesdb)
    c = conn.cursor()
    try:
        c.execute("""SELECT substr(upper(keyword),1,1) AS letter, count(keyword) AS count FROM keywords
                     GROUP BY substr(upper(keyword),1,1)
                     ORDER BY keyword""")
        for (letter, count) in c.fetchall():
            ret[letter] = count
    except:
        pass
    conn.close()
    return ret


def clean_temp():
    shutil.rmtree(tempDir)
    os.makedirs(tempDir)
