"""Current-page playback queue and Kodi keymap helper for double-tap Up/Down skipping."""

import json
import os
import re

KEYMAP_FILENAME = "cumination_skip.xml"
KEYMAP_XML = """<keymap>
  <FullscreenVideo>
    <keyboard>
      <up>NotifyAll(plugin.video.cumination, dpad_up)</up>
      <down>NotifyAll(plugin.video.cumination, dpad_down)</down>
    </keyboard>
    <remote>
      <up>NotifyAll(plugin.video.cumination, dpad_up)</up>
      <down>NotifyAll(plugin.video.cumination, dpad_down)</down>
    </remote>
  </FullscreenVideo>
</keymap>
"""

_TAG_RE = re.compile(r"\[/?(?:COLOR|B|I)[^\]]*\]", re.IGNORECASE)


def strip_kodi_tags(text):
    return _TAG_RE.sub("", text or "").strip()


def save_queue(queue_path, items):
    """Persist the current listing's playable video items atomically."""
    if not items:
        return
    data = {"items": items, "current_index": -1}
    tmp_path = queue_path + ".tmp"
    try:
        os.makedirs(os.path.dirname(queue_path), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp_path, queue_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def load_queue(queue_path):
    if not os.path.isfile(queue_path):
        return {"items": [], "current_index": -1}
    try:
        with open(queue_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data
    except Exception:
        pass
    return {"items": [], "current_index": -1}


def _write_queue_data(queue_path, data):
    tmp_path = queue_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp_path, queue_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def mark_current_playing(queue_path, url, mode=""):
    """Update current_index in current_queue.json to match the video now playing."""
    if not url:
        return -1
    data = load_queue(queue_path)
    items = data.get("items", [])
    matched_idx = -1
    for i, item in enumerate(items):
        if item.get("url") == url and (not mode or item.get("mode") == mode):
            matched_idx = i
            break
    if matched_idx == -1:
        for i, item in enumerate(items):
            if item.get("url") == url:
                matched_idx = i
                break
    if matched_idx != -1:
        data["current_index"] = matched_idx
        _write_queue_data(queue_path, data)
    return matched_idx


def get_adjacent_item(queue_path, offset):
    """Return (item, new_index, total) for offset (+1 next, -1 prev), advancing current_index.

    Returns (None, current_index, total) if the queue is empty or at the boundary.
    """
    data = load_queue(queue_path)
    items = data.get("items", [])
    total = len(items)
    if total == 0:
        return None, -1, 0

    cur = int(data.get("current_index", -1))
    if cur < 0 or cur >= total:
        target = 0 if offset > 0 else total - 1
    else:
        target = cur + offset

    if target < 0 or target >= total:
        return None, cur, total

    data["current_index"] = target
    _write_queue_data(queue_path, data)
    return items[target], target, total


def sync_keymap(keymaps_dir, enabled):
    """Install or remove cumination_skip.xml. Returns True if disk state changed."""
    path = os.path.join(keymaps_dir, KEYMAP_FILENAME)
    if enabled:
        os.makedirs(keymaps_dir, exist_ok=True)
        existing = None
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    existing = fh.read()
            except Exception:
                existing = None
        if existing == KEYMAP_XML:
            return False
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(KEYMAP_XML)
        return True
    else:
        if os.path.isfile(path):
            try:
                os.remove(path)
                return True
            except OSError:
                return False
        return False
