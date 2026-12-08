"""Lazy site loader and cached site metadata index for Cumination.

Avoids importing all ~172 site modules on every Kodi click. Instead, site
metadata is indexed once per add-on version into profileDir/site_index.json
and individual site modules are imported on demand when their mode is invoked.
"""

import importlib
import json
import os
import re

from kodi_six import xbmc

from resources.lib import basics
from resources.lib.adultsite import AdultSite
from resources.lib.url_dispatcher import URL_Dispatcher

_SITES_PKG = "resources.lib.sites"
_SITES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites")
_INDEX_PATH = os.path.join(basics.profileDir, "site_index.json")

_INDEX_CACHE = None
_LOADED_MODULES = set()
_ALL_SITES_LOADED = False
_CUSTOM_SITES_LOADED = False

_CLEAN_TITLE_RE = re.compile(r"[\]](.*?)[\[]/")
_BUILTIN_PREFIXES = frozenset(("main", "favorites", "utils", "pin", "multisearch"))


class SiteInfo(object):
    """Lightweight stand-in for AdultSite when reading from cached site_index.json."""

    __slots__ = (
        "name",
        "title",
        "url",
        "default_mode",
        "image",
        "about",
        "custom",
        "webcam",
        "module",
    )

    def __init__(self, data):
        self.name = data["name"]
        self.title = data["title"]
        self.url = data["url"]
        self.default_mode = data["default_mode"]
        self.image = data["image"]
        self.about = data.get("about")
        self.custom = bool(data.get("custom", False))
        self.webcam = bool(data.get("webcam", False))
        self.module = data.get("module", "")

    def get_clean_title(self):
        title = self.title
        if "]" in title and "[/" in title:
            title = "".join(_CLEAN_TITLE_RE.findall(title))
        return title


def _list_site_modules():
    return sorted(
        fn[:-3]
        for fn in os.listdir(_SITES_DIR)
        if not fn.startswith("__") and fn.endswith(".py")
    )


def _current_signature():
    return {
        "version": basics.addon.getAddonInfo("version"),
        "root_dir": basics.rootDir,
        "modules": _list_site_modules(),
    }


def _import_site_module(module_name):
    if module_name in _LOADED_MODULES:
        return True
    try:
        importlib.import_module("{0}.{1}".format(_SITES_PKG, module_name))
        _LOADED_MODULES.add(module_name)
        return True
    except Exception as e:
        xbmc.log(
            '"@@@@Cumination: Incompatible site ({0}): {1}'.format(module_name, e),
            xbmc.LOGERROR,
        )
        return False


def _save_index(index_data):
    tmp_path = _INDEX_PATH + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(index_data, fh)
        os.replace(tmp_path, _INDEX_PATH)
    except Exception as e:
        xbmc.log("@@@@Cumination: Failed to save site index: {}".format(e), xbmc.LOGWARNING)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def _load_cached_index():
    global _INDEX_CACHE
    if _INDEX_CACHE is not None:
        return _INDEX_CACHE

    sig = _current_signature()
    if os.path.isfile(_INDEX_PATH):
        try:
            with open(_INDEX_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if (
                isinstance(data, dict)
                and data.get("version") == sig["version"]
                and data.get("root_dir") == sig["root_dir"]
                and data.get("modules") == sig["modules"]
                and isinstance(data.get("sites"), dict)
            ):
                _INDEX_CACHE = data
                return _INDEX_CACHE
        except Exception:
            pass

    return build_index()


def build_index():
    """Import all internal site modules once and persist metadata to site_index.json."""
    global _INDEX_CACHE, _ALL_SITES_LOADED

    sig = _current_signature()
    for mod_name in sig["modules"]:
        _import_site_module(mod_name)

    sites_meta = {}
    prefix = _SITES_PKG + "."
    for ins in AdultSite.get_internal_sites():
        default_func = URL_Dispatcher.func_registry.get(ins.default_mode)
        mod_name = ""
        if default_func is not None and getattr(default_func, "__module__", "").startswith(prefix):
            mod_name = default_func.__module__[len(prefix):]
        sites_meta[ins.name] = {
            "name": ins.name,
            "title": ins.title,
            "url": ins.url,
            "default_mode": ins.default_mode,
            "image": ins.image,
            "about": ins.about,
            "custom": False,
            "webcam": bool(ins.webcam),
            "module": mod_name,
        }

    clean_modules = sorted(
        {
            fn.__module__[len(prefix):]
            for fn in AdultSite.clean_functions
            if getattr(fn, "__module__", "").startswith(prefix)
        }
    )

    _ALL_SITES_LOADED = True
    index_data = {
        "version": sig["version"],
        "root_dir": sig["root_dir"],
        "modules": sig["modules"],
        "sites": sites_meta,
        "clean_modules": clean_modules,
    }
    _save_index(index_data)
    _INDEX_CACHE = index_data
    return index_data


def load_all_sites(rebuild_cache=False):
    global _ALL_SITES_LOADED
    if rebuild_cache or not _ALL_SITES_LOADED:
        build_index()


def load_custom_sites():
    """Load enabled custom sites (only when custom_sites setting is enabled)."""
    global _CUSTOM_SITES_LOADED
    if _CUSTOM_SITES_LOADED:
        return
    _CUSTOM_SITES_LOADED = True
    if basics.get_setting("custom_sites") != "true":
        return

    import sys
    from resources.lib import favorites, utils

    if basics.customSitesDir not in sys.path:
        sys.path.append(basics.customSitesDir)

    for module_name in favorites.enabled_custom_sites():
        try:
            importlib.import_module(module_name)
        except Exception as e:
            utils.kodilog("{0} {1}: {2}".format(utils.i18n("err_custom"), module_name, e))
            favorites.disable_custom_site_by_module(module_name)
            title = favorites.get_custom_site_title_by_module(module_name)
            utils.textBox(
                utils.i18n("disable_custom"),
                "{0}:[CR]{1}".format(utils.i18n("custom_msg"), title),
            )


def load_clean_sites():
    """Import only the webcam/clean-mode site modules needed for Favorites auto-clean."""
    index = _load_cached_index()
    for mod_name in index.get("clean_modules", []):
        _import_site_module(mod_name)


def get_all_site_infos(include_custom=True):
    """Return lightweight SiteInfo objects for all internal sites (+ loaded custom sites)."""
    index = _load_cached_index()
    infos = [SiteInfo(entry) for entry in index["sites"].values()]
    if include_custom and basics.get_setting("custom_sites") == "true":
        load_custom_sites()
        infos.extend(AdultSite.get_custom_sites())
    return infos


def get_site_info(site_name):
    """Return SiteInfo or AdultSite for a single site without importing all 172 modules."""
    if not site_name:
        return None
    loaded = AdultSite.get_site_by_name(site_name)
    if loaded is not None:
        return loaded
    if site_name.startswith("custom_"):
        if basics.get_setting("custom_sites") == "true":
            load_custom_sites()
            return AdultSite.get_site_by_name(site_name)
        return None
    index = _load_cached_index()
    entry = index["sites"].get(site_name)
    return SiteInfo(entry) if entry else None


def ensure_mode_loaded(mode):
    """Ensure the handler for `mode` is registered in URL_Dispatcher.func_registry."""
    if not mode or mode in URL_Dispatcher.func_registry:
        return

    prefix = mode.split(".", 1)[0] if "." in mode else mode
    if prefix in _BUILTIN_PREFIXES:
        return

    if prefix.startswith("custom_"):
        load_custom_sites()
        if mode in URL_Dispatcher.func_registry:
            return

    index = _load_cached_index()
    entry = index["sites"].get(prefix)
    if entry and entry.get("module"):
        _import_site_module(entry["module"])
        if mode in URL_Dispatcher.func_registry:
            return

    # Direct filename match fallback (e.g. site module not yet indexed)
    if prefix in index.get("modules", []):
        _import_site_module(prefix)
        if mode in URL_Dispatcher.func_registry:
            return

    # Ultimate safety fallback: load all sites and refresh cache
    load_all_sites(rebuild_cache=True)
    if basics.get_setting("custom_sites") == "true":
        load_custom_sites()
