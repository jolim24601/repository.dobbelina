"""Automatic background cache & thumbnail maintenance for Cumination.

Prevents `commoncache.db` (StorageServer) and Kodi's `Thumbnails/` + `Textures*.db`
from silently growing to hundreds of MB / GBs on Fire TV & Android TV devices.

Design goals:
  - Zero Kodi startup impact: runs on a background daemon thread after a 2-minute
    delay, only when no video is playing, and throttled via maintenance_state.json.
  - Safe by default: never deletes other addons' StorageServer tables, local addon
    icons, or thumbnails referenced by any entry in `favorites.db`.
"""

import datetime
import json
import os
import sqlite3
import tempfile
import time

CACHE_CHECK_INTERVAL_SEC = 24 * 3600       # 24 hours
THUMB_CHECK_INTERVAL_SEC = 7 * 24 * 3600   # 7 days
MAX_COMMONCACHE_BYTES = 50 * 1024 * 1024   # 50 MB
MAX_THUMBNAILS_BYTES = 250 * 1024 * 1024   # 250 MB
THUMB_STALE_DAYS = 30
STARTUP_DELAY_SEC = 120                    # Wait 2 min after Kodi boots


def _state_path(profile_dir):
    return os.path.join(profile_dir, "maintenance_state.json")


def _load_state(profile_dir):
    path = _state_path(profile_dir)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(profile_dir, state):
    path = _state_path(profile_dir)
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent)
        except OSError:
            return
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_maint_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def get_dir_size(path, max_bytes=None, abort_cb=None):
    """Walk directory size; stops early if `max_bytes` is exceeded."""
    total = 0
    if not path or not os.path.isdir(path):
        return 0
    for root, _, files in os.walk(path):
        if abort_cb and abort_cb():
            return total
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
            if max_bytes is not None and total > max_bytes:
                return total
    return total


def vacuum_commoncache(commoncache_path, clear_cumination_table=False):
    """Prune Cumination's table (optional) and VACUUM commoncache.db to reclaim space.

    Returns (before_bytes, after_bytes).
    """
    if not commoncache_path or not os.path.isfile(commoncache_path):
        return 0, 0
    try:
        before = os.path.getsize(commoncache_path)
    except OSError:
        return 0, 0

    conn = None
    try:
        conn = sqlite3.connect(commoncache_path, timeout=5)
        c = conn.cursor()
        if clear_cumination_table:
            c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='cumination'")
            if c.fetchone():
                c.execute("DELETE FROM cumination")
                conn.commit()
        conn.isolation_level = None
        c.execute("VACUUM")
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    try:
        after = os.path.getsize(commoncache_path)
    except OSError:
        after = before
    return before, after


def maintain_commoncache(commoncache_path, max_bytes=MAX_COMMONCACHE_BYTES):
    """If commoncache.db exceeds `max_bytes`, clear Cumination's table and VACUUM."""
    if not commoncache_path or not os.path.isfile(commoncache_path):
        return False, 0, 0
    try:
        size = os.path.getsize(commoncache_path)
    except OSError:
        return False, 0, 0
    if size <= max_bytes:
        return False, size, size
    before, after = vacuum_commoncache(commoncache_path, clear_cumination_table=True)
    return True, before, after


def _load_favorite_images(favorites_db):
    protected = set()
    if not favorites_db or not os.path.isfile(favorites_db):
        return protected
    conn = None
    try:
        conn = sqlite3.connect(favorites_db, timeout=5)
        conn.text_factory = str
        for (img,) in conn.execute("SELECT image FROM favorites WHERE image IS NOT NULL AND image != ''"):
            protected.add(img)
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return protected


def prune_stale_thumbnails(
    textures_db,
    thumbnails_dir,
    favorites_db=None,
    max_bytes=MAX_THUMBNAILS_BYTES,
    stale_days=THUMB_STALE_DAYS,
    is_playing_cb=None,
    abort_cb=None,
    now_ts=None,
):
    """Remove remote HTTP thumbnails unused for > `stale_days` when folder exceeds `max_bytes`.

    Preserves all local addon/skin icons and all thumbnails referenced in `favorites.db`.
    Returns dict with stats: {'ran': bool, 'removed_rows': int, 'removed_files': int}.
    """
    stats = {"ran": False, "removed_rows": 0, "removed_files": 0}
    if not textures_db or not os.path.isfile(textures_db) or not thumbnails_dir or not os.path.isdir(thumbnails_dir):
        return stats

    if max_bytes is not None:
        size = get_dir_size(thumbnails_dir, max_bytes=max_bytes, abort_cb=abort_cb)
        if size <= max_bytes:
            return stats

    if (abort_cb and abort_cb()) or (is_playing_cb and is_playing_cb()):
        return stats

    stats["ran"] = True
    protected = _load_favorite_images(favorites_db)
    now_dt = datetime.datetime.fromtimestamp(now_ts if now_ts is not None else time.time())
    cutoff_str = (now_dt - datetime.timedelta(days=stale_days)).strftime("%Y-%m-%d %H:%M:%S")

    conn = None
    try:
        conn = sqlite3.connect(textures_db, timeout=5)
        conn.text_factory = str
        c = conn.cursor()
        # Only inspect remote HTTP thumbnails whose latest usage is older than cutoff
        c.execute(
            """
            SELECT t.id, t.url, t.cachedurl
            FROM texture t
            LEFT JOIN sizes s ON s.idtexture = t.id
            WHERE (t.url LIKE 'http://%' OR t.url LIKE 'https://%')
            GROUP BY t.id
            HAVING COALESCE(MAX(s.lastusetime), t.lasthashcheck, '') != ''
               AND COALESCE(MAX(s.lastusetime), t.lasthashcheck, '') < ?
            """,
            (cutoff_str,),
        )
        candidates = c.fetchall()
        if not candidates:
            return stats

        ids_to_delete = []
        for tex_id, url, cachedurl in candidates:
            if (abort_cb and abort_cb()) or (is_playing_cb and is_playing_cb()):
                break
            if url in protected:
                continue
            ids_to_delete.append(tex_id)
            if cachedurl:
                rel = cachedurl.lstrip("/\\")
                full = os.path.join(thumbnails_dir, rel)
                if os.path.isfile(full):
                    try:
                        os.unlink(full)
                        stats["removed_files"] += 1
                    except OSError:
                        pass
            if len(ids_to_delete) % 200 == 0:
                time.sleep(0.05)

        if ids_to_delete:
            chunk_size = 400
            for i in range(0, len(ids_to_delete), chunk_size):
                chunk = ids_to_delete[i : i + chunk_size]
                ph = ",".join("?" for _ in chunk)
                c.execute("DELETE FROM sizes WHERE idtexture IN ({})".format(ph), tuple(chunk))
                c.execute("DELETE FROM texture WHERE id IN ({})".format(ph), tuple(chunk))
            conn.commit()
            stats["removed_rows"] = len(ids_to_delete)
            if not (abort_cb and abort_cb()) and not (is_playing_cb and is_playing_cb()):
                conn.isolation_level = None
                c.execute("VACUUM")
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return stats


def run_if_due(
    profile_dir,
    commoncache_path,
    textures_db,
    thumbnails_dir,
    favorites_db=None,
    is_playing_cb=None,
    abort_cb=None,
    now_ts=None,
    log_cb=None,
):
    """Run due maintenance tasks (throttled via maintenance_state.json)."""
    if (abort_cb and abort_cb()) or (is_playing_cb and is_playing_cb()):
        return {}

    now = float(now_ts if now_ts is not None else time.time())
    state = _load_state(profile_dir)
    results = {}
    changed = False

    last_cache = float(state.get("last_cache_check") or 0)
    if (now - last_cache) >= CACHE_CHECK_INTERVAL_SEC:
        ran, before, after = maintain_commoncache(commoncache_path)
        state["last_cache_check"] = now
        changed = True
        results["commoncache"] = {"ran": ran, "before": before, "after": after}
        if ran and log_cb:
            log_cb("Auto-cleaned commoncache.db: {} -> {} bytes".format(before, after))

    if (abort_cb and abort_cb()) or (is_playing_cb and is_playing_cb()):
        if changed:
            _save_state(profile_dir, state)
        return results

    last_thumbs = float(state.get("last_thumb_check") or 0)
    if (now - last_thumbs) >= THUMB_CHECK_INTERVAL_SEC:
        t_stats = prune_stale_thumbnails(
            textures_db=textures_db,
            thumbnails_dir=thumbnails_dir,
            favorites_db=favorites_db,
            is_playing_cb=is_playing_cb,
            abort_cb=abort_cb,
            now_ts=now,
        )
        state["last_thumb_check"] = now
        changed = True
        results["thumbnails"] = t_stats
        if t_stats.get("removed_rows") and log_cb:
            log_cb(
                "Auto-pruned {} stale thumbnails ({} files)".format(
                    t_stats["removed_rows"], t_stats["removed_files"]
                )
            )

    if changed:
        _save_state(profile_dir, state)
    return results
