#!/usr/bin/env python3
"""Build helper for jolim24601's Kodi repository fork.

Usage:
  python3 build_repo.py                              # Build any missing zips + regenerate addons.xml, md5, index.html
  python3 build_repo.py plugin.video.cumination      # Repack specific addon(s) at current version
  python3 build_repo.py --bump plugin.video.cumination  # Bump patch version, repack, update addons.xml + md5
  python3 build_repo.py --force                      # Repack all addons
"""

import argparse
import hashlib
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO_ADDON_ID = "repository.dobbelina"
PREFERRED_ORDER = [
    "plugin.video.cumination",
    "plugin.video.uwc",
    "repository.dobbelina",
    "program.optiklean",
    "skin.confluence.special",
]

EXCLUDED_DIRS = {".git", "__pycache__", ".pytest_cache", ".vscode", ".idea"}
EXCLUDED_FILES = {".DS_Store", "Thumbs.db"}
EXCLUDED_SUFFIXES = {".zip", ".pyc", ".pyo"}
REPO_ADDON_EXCLUDED_SUFFIXES = {".svg"}


def discover_addons() -> list[Path]:
    found = {
        p.name: p
        for p in ROOT.iterdir()
        if p.is_dir() and not p.name.startswith(".") and (p / "addon.xml").is_file()
    }
    ordered = [found.pop(name) for name in PREFERRED_ORDER if name in found]
    ordered.extend(found[name] for name in sorted(found))
    return ordered


def read_addon_meta(addon_dir: Path) -> tuple[str, str]:
    tree = ET.parse(addon_dir / "addon.xml")
    root = tree.getroot()
    addon_id = root.attrib["id"]
    version = root.attrib["version"]
    return addon_id, version


def bump_patch_version(addon_dir: Path) -> str:
    xml_path = addon_dir / "addon.xml"
    text = xml_path.read_text(encoding="utf-8")

    match = re.search(r'(<addon\b[^>]*?\bversion=")([^"]+)(")', text)
    if not match:
        raise RuntimeError(f"Could not find version attribute in {xml_path}")

    old_ver = match.group(2)
    parts = old_ver.split(".")
    if not parts[-1].isdigit():
        raise RuntimeError(f"Cannot auto-bump non-numeric version '{old_ver}' in {xml_path}")
    parts[-1] = str(int(parts[-1]) + 1)
    new_ver = ".".join(parts)

    updated = text[: match.start(2)] + new_ver + text[match.end(2) :]
    ET.fromstring(updated)  # validate XML before writing
    xml_path.write_text(updated, encoding="utf-8")
    print(f"Bumped {addon_dir.name}: {old_ver} -> {new_ver}")
    return new_ver


def should_skip_file(addon_id: str, rel_path: Path) -> bool:
    if any(part in EXCLUDED_DIRS for part in rel_path.parts):
        return True
    name = rel_path.name
    if name in EXCLUDED_FILES or name.startswith("."):
        return True
    suffix = rel_path.suffix.lower()
    if suffix in EXCLUDED_SUFFIXES:
        return True
    if addon_id == REPO_ADDON_ID and suffix in REPO_ADDON_EXCLUDED_SUFFIXES:
        return True
    return False


def build_addon_zip(addon_dir: Path, keep_old: bool = False) -> Path:
    addon_id, version = read_addon_meta(addon_dir)
    zip_name = f"{addon_id}-{version}.zip"
    zip_path = addon_dir / zip_name

    if not keep_old:
        for old_zip in addon_dir.glob(f"{addon_id}-*.zip"):
            if old_zip.name != zip_name:
                old_zip.unlink()
                print(f"Removed old zip: {old_zip.relative_to(ROOT)}")

    tmp_zip = addon_dir / f".{zip_name}.tmp"
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(addon_dir):
            dirnames[:] = sorted(
                d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith(".")
            )
            for filename in sorted(filenames):
                full_path = Path(dirpath) / filename
                rel_path = full_path.relative_to(addon_dir)
                if should_skip_file(addon_id, rel_path):
                    continue
                arcname = Path(addon_id) / rel_path
                zf.write(full_path, arcname.as_posix())

    tmp_zip.replace(zip_path)
    print(f"Built {zip_path.relative_to(ROOT)}")

    if addon_id == REPO_ADDON_ID:
        if not keep_old:
            for old_root_zip in ROOT.glob(f"{REPO_ADDON_ID}-*.zip"):
                if old_root_zip.name != zip_name:
                    old_root_zip.unlink()
                    print(f"Removed old root zip: {old_root_zip.relative_to(ROOT)}")
        root_zip = ROOT / zip_name
        shutil.copy2(zip_path, root_zip)
        print(f"Copied root repo zip: {root_zip.relative_to(ROOT)}")

    return zip_path


def generate_addons_xml(addon_dirs: list[Path]) -> None:
    chunks = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<addons>\n']
    for addon_dir in addon_dirs:
        raw = (addon_dir / "addon.xml").read_text(encoding="utf-8-sig")
        lines = [
            line.rstrip("\r\n")
            for line in raw.splitlines()
            if not line.strip().startswith("<?xml")
        ]
        block = "\n".join(lines).strip()
        chunks.append(block + "\n\n")
    chunks.append("</addons>\n")

    content = "".join(chunks)
    ET.fromstring(content.encode("utf-8"))  # validate combined XML

    addons_xml_path = ROOT / "addons.xml"
    addons_xml_path.write_text(content, encoding="utf-8")

    md5_hex = hashlib.md5(addons_xml_path.read_bytes()).hexdigest()
    (ROOT / "addons.xml.md5").write_text(md5_hex, encoding="utf-8")
    print(f"Updated addons.xml and addons.xml.md5 ({md5_hex})")


def generate_index_html() -> None:
    root_zips = sorted(ROOT.glob(f"{REPO_ADDON_ID}-*.zip"))
    links = "\n".join(
        f'    <li><a href="{z.name}">{z.name}</a></li>' for z in root_zips
    )
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>jolim24601 Kodi Repository</title>
</head>
<body>
  <h1>jolim24601 Kodi Repository</h1>
  <ul>
{links}
  </ul>
</body>
</html>
"""
    (ROOT / "index.html").write_text(html, encoding="utf-8")
    print("Updated index.html")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Kodi repository zips and metadata.")
    parser.add_argument(
        "addons",
        nargs="*",
        help="Specific addon directory names to repack (default: build any missing zips).",
    )
    parser.add_argument(
        "--bump",
        action="store_true",
        help="Increment the patch version of each target addon before zipping.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Repack all discovered addons even if their current version zip exists.",
    )
    parser.add_argument(
        "--keep-old",
        action="store_true",
        help="Keep older version zip files instead of removing them.",
    )
    args = parser.parse_args()

    addon_dirs = discover_addons()
    addon_map = {d.name: d for d in addon_dirs}

    if args.addons:
        unknown = [name for name in args.addons if name not in addon_map]
        if unknown:
            print(f"Unknown addon(s): {', '.join(unknown)}", file=sys.stderr)
            print(f"Available: {', '.join(addon_map)}", file=sys.stderr)
            return 1
        targets = [addon_map[name] for name in args.addons]
    elif args.force:
        targets = addon_dirs
    else:
        targets = []
        for d in addon_dirs:
            addon_id, version = read_addon_meta(d)
            if not (d / f"{addon_id}-{version}.zip").is_file():
                targets.append(d)

    if args.bump and not args.addons:
        print("Error: --bump requires specifying at least one addon name.", file=sys.stderr)
        return 1

    for target in targets:
        if args.bump:
            bump_patch_version(target)
        build_addon_zip(target, keep_old=args.keep_old)

    generate_addons_xml(addon_dirs)
    generate_index_html()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
