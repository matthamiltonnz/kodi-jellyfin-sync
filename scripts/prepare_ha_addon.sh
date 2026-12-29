#!/usr/bin/env bash
# Copies the service source into the Home Assistant add-on folder so the add-on
# directory is self-contained (Supervisor only uses that folder as build
# context, it cannot reach ../../src).
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
addon_dir="$repo_root/ha_addon/kodi_jellyfin_sync"

rm -rf "$addon_dir/src"
mkdir -p "$addon_dir/src"
# copy python modules only (no __pycache__)
find "$repo_root/src" -maxdepth 1 -name '*.py' -exec cp {} "$addon_dir/src/" \;
cp "$repo_root/requirements.txt" "$addon_dir/requirements.txt"

echo "prepared $addon_dir"
echo "next: copy $addon_dir to /addons/ on Home Assistant OS, then:"
echo "  ha addons reload && ha addons install local_kodi_jellyfin_sync"
