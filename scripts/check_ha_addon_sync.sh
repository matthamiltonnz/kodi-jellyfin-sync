#!/usr/bin/env bash
# Verifies that the packaged copy in ha_addon/kodi_jellyfin_sync/src matches the
# canonical src/ (Supervisor builds the app from its own folder, so the copy
# has to be committed and kept in sync).
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
addon_dir="$repo_root/ha_addon/kodi_jellyfin_sync"
status=0

for file in "$repo_root"/src/*.py; do
    name="$(basename "$file")"
    if ! cmp -s "$file" "$addon_dir/src/$name"; then
        echo "out of sync: src/$name (run scripts/prepare_ha_addon.sh)"
        status=1
    fi
done

for file in "$addon_dir"/src/*.py; do
    name="$(basename "$file")"
    if [ ! -f "$repo_root/src/$name" ]; then
        echo "stale file in the app copy: src/$name"
        status=1
    fi
done

if ! cmp -s "$repo_root/requirements.txt" "$addon_dir/requirements.txt"; then
    echo "out of sync: requirements.txt (run scripts/prepare_ha_addon.sh)"
    status=1
fi

# The app manifest and the packaged copy must actually be tracked by git -
# a bare "config.yaml" line in .gitignore silently swallowed the manifest once.
if [ -d "$repo_root/.git" ] && command -v git >/dev/null 2>&1; then
    for path in \
        "ha_addon/kodi_jellyfin_sync/config.yaml" \
        "ha_addon/kodi_jellyfin_sync/Dockerfile" \
        "ha_addon/kodi_jellyfin_sync/requirements.txt" \
        "$addon_dir"/src/*.py; do
        rel="${path#"$repo_root"/}"
        if ! git -C "$repo_root" ls-files --error-unmatch "$rel" >/dev/null 2>&1; then
            echo "not tracked by git: $rel (check .gitignore)"
            status=1
        fi
    done
fi

if [ "$status" -eq 0 ]; then
    echo "ha_addon copy is in sync with src/ and fully tracked"
fi
exit "$status"
