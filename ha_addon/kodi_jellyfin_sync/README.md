# Kodi Jellyfin Sync (Home Assistant app / add-on)

Packaging of `kodi-jellyfin-sync` as a local Home Assistant add-on, so the sync
service runs on the same box as Jellyfin and is managed by Supervisor
(start on boot, restart on failure, logs in the UI, options in the UI).

## Layout

```text
kodi_jellyfin_sync/          <- copy this folder to /addons/ on Home Assistant OS
├── config.yaml              # app manifest: options + schema + metadata
├── Dockerfile               # FROM python:3.12-slim, CMD python -m src.main
├── requirements.txt
└── src/                     # copied from the repo (see scripts/prepare_ha_addon.sh)
```

Supervisor 2026.x builds local apps directly from the `Dockerfile` (the
`build.yaml`/`BUILD_FROM` mechanism is deprecated), so the base image is
declared in the `FROM` line.

The service reads its configuration from three places, lowest precedence first:

1. `config.yaml` next to the code (not used in the add-on image),
2. **`/data/options.json`** — the add-on options written by Supervisor,
3. environment variables (e.g. `TZ`, which Supervisor sets from the add-on's
   `timezone` option only if you export it, so set `timezone` in the options).

State is stored in `/data/sync_state.db`, which survives add-on updates and
restarts (the `/data` volume is persistent per add-on).

## Install

### As an app repository (recommended)

The repository root carries `repository.yaml`, so Home Assistant can track it
directly and offer updates:

*Settings ▸ Apps ▸ Repositories ▸ ⋮ ▸ Repositories ▸ Add* →
`https://github.com/matthamiltonnz/kodi-jellyfin-sync`

or on the CLI:

```sh
TOKEN=$(cat /run/s6/container_environment/HASSIO_TOKEN)
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"repository": "https://github.com/matthamiltonnz/kodi-jellyfin-sync"}' \
  http://supervisor/store/repositories
```

Install *Kodi Jellyfin Sync* from the store (`ha apps install <repo-id>_kodi_jellyfin_sync`).

### As a local app

```bash
# from the repo root
./scripts/prepare_ha_addon.sh                 # copies src/ + requirements.txt into the app folder

# on Home Assistant OS (SSH app shell, root via sudo)
#   - copy ha_addon/kodi_jellyfin_sync to /addons/kodi_jellyfin_sync (owned by root)
#   - then:
ha apps reload
ha apps install local_kodi_jellyfin_sync
ha apps start local_kodi_jellyfin_sync
```

`local_kodi_jellyfin_sync` is how Supervisor 2026.x names local (non-repository)
apps; `ha apps` is an alias of `ha addons`. You can also start/stop/configure it
in the UI under *Settings ▸ Apps ▸ Kodi Jellyfin Sync*.

Setting the options without the CLI flag (`ha apps options` has no `--options`
in 2026.x) — POST the options object straight to the Supervisor API:

```sh
TOKEN=$(cat /run/s6/container_environment/HASSIO_TOKEN)
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"options": {"kodi_url": "http://192.168.1.50:8080", "kodi_user": "kodi",
       "kodi_password": "kodi-password", "jellyfin_url": "http://192.168.1.10:8096",
       "jellyfin_api_key": "<api key>", "jellyfin_user": "your-jellyfin-username",
       "poll_interval_sec": 60, "resume_threshold_sec": 15, "http_timeout_sec": 20,
       "timezone": "Pacific/Auckland", "state_db_path": "/data/sync_state.db",
       "dry_run": true, "first_sync_tie_break": "jellyfin", "log_level": "INFO"}}' \
  http://supervisor/addons/local_kodi_jellyfin_sync/options
```

Gotchas seen on Supervisor 2026.12:

* Supervisor caches the parsed `config.yaml`: after editing it, run
  `ha apps reload`, then uninstall/reinstall (or restart Supervisor) so the new
  schema is used — otherwise you get confusing "Missing option '…'" errors.
* A nested optional schema (`libraries?`) is rejected by the option validator, so
  `libraries`/`enforce_library_mapping` are deliberately not part of the options
  schema here. They remain available when running from a YAML config file.
* The app runs as root inside its container (Supervisor mounts `/data` root-owned,
  where `sync_state.db` lives).
