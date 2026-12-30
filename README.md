# Kodi ↔ Jellyfin watch-state & progress sync

A small, dependency-light **polling daemon** that keeps Kodi (OSMC Vero V scraping
local NFS shares) and a Jellyfin server in sync **without** the *Jellyfin for Kodi*
database sync add-on. Kodi and Jellyfin each keep their own library and their own
playback path; only the **watched flag, last-played timestamp and resume position**
are synchronised, in both directions.

* **Architecture (Option A):** an external daemon (Docker container or cron job)
  that polls both libraries every `poll_interval_sec` seconds. Nothing is installed
  on the Vero V, so OSMC/Kodi upgrades cannot break it, it keeps working while the
  box sits on the home screen, and every decision is visible in the container log.
* **Matching:** strictly by external metadata provider IDs (**TMDB**, **TVDB**,
  **IMDb**) plus season/episode numbers — **never** by file path, because Kodi plays
  `nfs://…` URLs while Jellyfin indexes the same files as `/mnt/…` paths.
* **Idempotent & safe:** a 3-way diff against a tiny SQLite baseline
  (`sync_state.db`) means an intentional "mark unwatched" in either library is
  obeyed instead of being undone, and anything currently playing is never touched.
* **Music too (optional):** with `sync_music: true` the played state of every
  song is kept in step as well, paired on album artist / album / title with a
  file-name fallback — see [Music libraries](#12-music-libraries).

```text
kodi-jellyfin-sync/
├── Dockerfile
├── docker-compose.yml
├── requirements.txt        # requests, PyYAML
├── config.yaml.example     # copy to config.yaml and edit
├── repository.yaml         # makes this repo a Home Assistant app repository
├── README.md
├── src/
│   ├── main.py             # entrypoint, polling loop, graceful shutdown, dry-run
│   ├── config.py           # YAML / HA options / env config loading + validation
│   ├── kodi_client.py      # Kodi JSON-RPC wrapper + payload conversion
│   ├── jellyfin_client.py  # Jellyfin REST wrapper (10.8 + 10.9+/12.x) + conversion
│   ├── matcher.py          # provider-ID normalisation and pairing
│   ├── state_store.py      # SQLite baseline store + 3-way diff engine
│   ├── models.py           # shared dataclasses
│   └── timeutil.py         # timezone-aware timestamp / ticks helpers
├── ha_addon/
│   └── kodi_jellyfin_sync/ # Home Assistant app (manifest, Dockerfile, src copy)
├── scripts/                # prepare_ha_addon.sh, check_ha_addon_sync.sh
├── .github/workflows/      # CI: pyflakes, tests, app-copy sync check
└── tests/                  # stdlib unittest suite (no external test deps)
```

## 1. Prerequisites

### Kodi (OSMC Vero V)
1. `Settings ▸ Services ▸ Control`
   * **Allow remote control via HTTP**: on
   * **Port**: `8080`
   * **Username / Password**: optional — if set, use the same values for
     `kodi_user` / `kodi_password` (the client uses HTTP Basic auth).
2. Confirm it answers: `curl -s -X POST http://<VERO_IP>:8080/jsonrpc \
   -H 'Content-Type: application/json' \
   -d '{"jsonrpc":"2.0","method":"VideoLibrary.GetMovies","params":{"properties":["title","playcount","uniqueid"]},"id":1}'`
3. Make sure the Vero V timezone matches `timezone` / `TZ` / `SYNC_TIMEZONE`
   (`Pacific/Auckland` in the examples) — Kodi reports `lastplayed` as **local
   device time** without an offset.

### Jellyfin
1. Dashboard ▸ **API Keys** ▸ create a key (any name). That key is
   `jellyfin_api_key`.
2. `jellyfin_user` is the **username** of the account whose watch state you want
   synced (the service looks up the user GUID itself via `GET /Users`).
3. Supported servers: Jellyfin 10.8 – 10.11. The client calls the documented
   legacy routes (`/Users/{userId}/PlayedItems/{itemId}`,
   `/Users/{userId}/Items/{itemId}/UserData`) and automatically retries the newer
   10.9+ routes (`/UserPlayedItems/{itemId}`, `/UserItems/{itemId}/UserData`) on
   HTTP 404.

## 2. Quick start (Docker Compose)

```bash
cd kodi-jellyfin-sync
cp config.yaml.example config.yaml     # optional if you set the env vars in compose
# edit config.yaml and/or docker-compose.yml (KODI_URL, JELLYFIN_URL, keys, timezone)

docker compose up -d --build
docker compose logs -f                # DRY_RUN=true first (see §4)
```

Once the dry-run output looks right, set `DRY_RUN: "false"` in
`docker-compose.yml` (or `dry_run: false` in `config.yaml`) and
`docker compose up -d` again.

State is kept in the `sync-state` volume (`/data/sync_state.db`). Deleting that
file simply re-baselines from the next cycle.

## 3. Configuration reference

| YAML key | Env var | Default | Meaning |
| --- | --- | --- | --- |
| `kodi_url` | `KODI_URL` | — (required) | `http://<vero-ip>:8080` (the client appends `/jsonrpc`) |
| `kodi_user` | `KODI_USER` | none | HTTP Basic auth user for Kodi JSON-RPC |
| `kodi_password` | `KODI_PASS` | none | HTTP Basic auth password |
| `jellyfin_url` | `JELLYFIN_URL` | — (required) | `http://<jellyfin-ip>:8096` |
| `jellyfin_api_key` | `JELLYFIN_API_KEY` | — (required) | Jellyfin API key |
| `jellyfin_user` | `JELLYFIN_USER` | — (required) | Jellyfin username whose watch state is synced |
| `poll_interval_sec` | `POLL_INTERVAL_SEC` | `60` | Seconds between sync cycles |
| `http_timeout_sec` | `HTTP_TIMEOUT_SEC` | `20` | Per-request timeout (Kodi asleep ⇒ cycle skipped) |
| `resume_threshold_sec` | `RESUME_THRESHOLD_SEC` | `15` | Ignore resume differences below this (anti ping-pong) |
| `state_db_path` | `STATE_DB_PATH` | `sync_state.db` | SQLite baseline path (`/data/sync_state.db` in Docker) |
| `timezone` | `SYNC_TIMEZONE` (falls back to `TZ`) | `UTC` | Timezone of the Kodi device, used to interpret `lastplayed` |
| `dry_run` | `DRY_RUN` | `false` | Log intended mutations, write nothing |
| `first_sync_tie_break` | `FIRST_SYNC_TIE_BREAK` | `jellyfin` | Winner when there is no baseline and no timestamps (`kodi`/`jellyfin`) |
| `enforce_library_mapping` | `ENFORCE_LIBRARY_MAPPING` | `false` | Skip items that fall outside the `libraries` mapping (see [Enforcing the mapping](#enforcing-the-mapping)) |
| `auto_library_mapping` | `AUTO_LIBRARY_MAPPING` | `false` | Derive the `libraries` list from the live Jellyfin libraries and Kodi sources (see [Letting the service fill the list in](#letting-the-service-fill-the-list-in)) |
| `filename_fallback` | `FILENAME_FALLBACK` | `true` | Pair leftovers with no provider IDs by relative path / file name inside a mapped folder |
| `duplicate_copies` | `DUPLICATE_COPIES` | `true` | Extra Kodi copies of an already matched title share the Jellyfin item |
| `sync_music` | `SYNC_MUSIC` | `false` | Also sync played/unplayed state for songs (see [Music libraries](#12-music-libraries)) |
| `kodi_maintenance` | `KODI_MAINTENANCE` | `none` | One-off Kodi library maintenance: `clean`, `scan`, `clean_and_scan` or `mirror` (Jellyfin drives the Kodi library); runs once per option change |
| `log_level` | `LOG_LEVEL` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `libraries` | — (YAML only) | empty | Jellyfin-library ↔ Kodi-source mapping, see §5 |

Precedence: **YAML file → environment → CLI flags**.

### CLI flags

```bash
python -m src.main --config config.yaml            # continuous polling
python -m src.main --config config.yaml --once     # one cycle, then exit (cron friendly)
python -m src.main --config config.yaml --dry-run  # no writes, verbose intent logging
python -m src.main --log-level DEBUG               # env-only config, verbose
python -m src.main --once --kodi-clean --kodi-scan  # clean + rescan the Kodi library, then sync once
python -m src.main --once --kodi-mirror             # Jellyfin drives the Kodi library, then sync once
```

`--kodi-clean` / `--kodi-scan` map onto the `kodi_maintenance` option and run
once (Kodi's `VideoLibrary.Clean` / `VideoLibrary.Scan`, no dialogs). The
action is remembered in the state database, so it is not repeated on every
cycle; change the option (or set it back to `none` and again) to run it again.

`--config` is optional: without it the service reads `$SYNC_CONFIG` or
`./config.yaml` if present, otherwise it is configured purely from environment
variables (the container default is `--config /config/config.yaml`).

## 4. Verify with a dry run first

```bash
docker compose run --rm -e DRY_RUN=true kodi-jellyfin-sync --once --dry-run --log-level DEBUG
```

The dry run never calls `SetMovieDetails`/`SetEpisodeDetails`, `PlayedItems` or
`UserData`, and never writes to `sync_state.db`. Look for:

* `library mapping 'Movies': kodi_items=812 jellyfin_items=815 matched=809`
  lines (see §5) — this proves the two libraries line up before anything is
  mutated.
* `cycle complete: matched=… unmatched_kodi=… unmatched_jellyfin=…` — large
  unmatched counts usually mean one side is missing provider IDs (see §6).
* `[dry-run] would update jellyfin: The Matrix watched=True position=0s …`
  lines — the exact mutations that would be performed.

Drop `--dry-run` (or set `DRY_RUN=false`) once those look right.

## 5. Library mapping (Jellyfin libraries ↔ Kodi sources)

Kodi and Jellyfin each have their own library, and they reach the media by
different routes: Jellyfin indexes e.g. `/mnt/media/movies` (a folder mapped to a
Home Assistant/Jellyfin media folder), while Kodi plays the same folder over NFS
(`nfs://nas/movies`). The mapping is what lets the service relate the two
sides, and it does three jobs:

1. **Disambiguating duplicate provider IDs.** If the same TMDB/IMDb ID exists
   twice in Jellyfin (a 3D copy and a 1080p copy, say), the candidate that lives
   in the *mapped* folder — and has the same relative path or file name — wins.
   That is what turns `ambiguous match for Kodi movie Aquaman … (2 Jellyfin
   items)` into a clean one-to-one pair.
2. **Last-resort file-name matching.** With `filename_fallback: true`, items that
   have no usable provider IDs at all are paired by identical relative path, or
   failing that by a *unique* identical file name, inside the mapped folders.
3. **Diagnostics and optional hard filter.** On the first successful cycle the
   service logs, per mapping,

   ```text
   library mapping 'Movies': kodi_items=812 jellyfin_items=815 matched=809
   ```

   plus a `WARNING` if either side yields 0 items (a typo in a path prefix, or an
   unmapped library). This is how you confirm the mapping is right. After the
   per-mapping lines the service also warns about anything that no mapping covers
   at all, e.g. a library that moved to another share:

   ```text
   WARNING 35 Jellyfin items sit in a path no mapping covers
           (e.g. '/media/Multimedia/Videos/Downloaded 3D Movies/…') -
           add a libraries entry for it
   ```

   Jellyfin episodes without a file (extras and specials) carry no path and are
   ignored by this check.
4. **Optional hard filter.** With `enforce_library_mapping: true`, items whose
   Kodi `file` does not start with one of the `kodi_source` prefixes **or** whose
   Jellyfin `Path` does not start with one of the `jellyfin_path` prefixes are
   skipped (counted as `skipped_unmapped`). Handy if one Jellyfin library holds
   media that is not in Kodi at all and you want the report to stay clean.

```yaml
libraries:
  - jellyfin_library: Movies
    jellyfin_path: /mnt/media/movies                          # prefix of Jellyfin Item.Path
    kodi_source: nfs://nas/movies                             # prefix of Kodi file
  - jellyfin_library: TV Shows
    jellyfin_path: /mnt/media/tv
    kodi_source: nfs://nas/tv
```

Both prefixes are plain string prefixes and are matched case-sensitively.

### Letting the service fill the list in

You never have to type those paths. On its first cycle the service asks both
sides what they have — Jellyfin `GET /Library/VirtualFolders` (library name and
locations) and Kodi `Files.GetSources` (`media: video`) — and pairs every
Jellyfin location with the Kodi source that ends in the same folders, ignoring
the scheme, host and mount point that differ. When no `libraries` are configured
the result is logged as a ready-to-paste block:

```text
library discovery: suggested libraries block (paste it into the libraries
option, or set auto_library_mapping: true):
libraries:
  - jellyfin_library: Movies
    jellyfin_path: /media/QNAP/Downloaded 3D Movies
    kodi_source: 'nfs://192.168.234.10/Multimedia/Videos/Downloaded 3D Movies/'
```

Pairs it will not guess are reported instead of being picked at random:

* `library discovery: no Kodi source ends with the same folders as
  '/media/QNAP/Music' (library Music)` — nothing on the Kodi side matches.
* `library discovery: '/media/A/Movies' matches 2 Kodi sources equally well
  (…) - not mapped` — two sources end in the same folders, so choosing one
  would be a coin flip.
* `library discovery: '…' -> '…' dropped: one of the two is already mapped` —
  the Kodi source was already claimed by a stronger match.

With **`auto_library_mapping: true`** (env: `AUTO_LIBRARY_MAPPING`) the
discovered mappings are adopted for the run instead of only being logged, so a
first sync needs no `libraries` at all. Configured mappings always win: if
`libraries` is not empty, discovery only reports live libraries that are still
missing from it. The Home Assistant app cannot offer a dropdown of your
libraries — Supervisor schemas are static — so this automatic discovery is the
substitute for picking them from a list.

### Enforcing the mapping

With `enforce_library_mapping: true`, a matched pair is only synced when

* the Kodi `file` starts with the `kodi_source` of **some** mapping, **and**
* the Jellyfin `Path` starts with the `jellyfin_path` of **some** mapping.

Note that the two prefixes are looked up independently — a pair does not have to
belong to the *same* mapping entry — and that the check happens before any
decision is made: nothing is written to either side, the baseline is left
untouched, and the pair is counted in the cycle log as `unmapped_skipped=…`
(`skipped_unmapped` in code). Matching, `filename_fallback`, the mirror action
and clean/scan are unaffected, so unmatched and unpaired items still show up in
the `unmatched_kodi` / `unmatched_jellyfin` counts. Enabling it with an empty
`libraries` list and `auto_library_mapping` off is rejected at startup — it would
otherwise skip the whole library.

## 6. Matching rules

Each item gets an ordered list of candidate keys built from the provider IDs both
libraries report (`ProviderIds` in Jellyfin, `uniqueid` in Kodi), with IDs
normalised (trimmed, `tt…` lower-cased, numeric IDs stripped of leading zeros):

| Media | Key priority |
| --- | --- |
| Movie | `tmdb:movie:{id}` → `imdb:movie:{id}` |
| Episode | `tvdb:episode:{id}` → `tmdb:episode:{id}` → `tmdb:show:{id}:S01E02` → `tvdb:show:{id}:S01E02` → `imdb:show:{id}:S01E02` |

* The first key that resolves to exactly one Jellyfin item wins. If a key maps to
  several Jellyfin items (duplicate copies of the same title), the copies are
  ranked using the `libraries` mapping and their file names:

  | score | meaning |
  | --- | --- |
  | 4 | same path relative to the mapped folders |
  | 3 | same relative path, extension differs (`mkv` vs `mp4`) |
  | 2 | same file name, different sub-folder |
  | 1 | same file name ignoring the extension |
  | 0 | nothing in common |
  | −1 | the copies live in *different* mapped folders → candidate excluded |

  The unique best candidate wins; a tie is logged as a warning and the next key
  is tried — nothing is guessed.
* After the provider-ID pass, leftover items (no usable IDs on either side) can
  be paired by identical relative path, or by a *unique* identical file name,
  but only inside a mapped folder. Disable with `filename_fallback: false`.
* `filename_fallback` pairs show up in the cycle log as `matched=… (by_filename=N)`.
* **Extra Kodi copies** (`duplicate_copies`, default on): Kodi often holds two
  files for the same title (a 4K and a 1080p folder, a `stack://` two-part rip).
  The first copy is paired normally; every further copy is attached to the same
  Jellyfin item with its own state key (`tmdb:movie:15196#kodi:movie:4321`) so
  *all* Kodi copies follow the synced watch state in both directions. Counted in
  the log as `dupes=N`. Turn off if you would rather keep extra copies untouched.
  Copies scraped under an earlier folder or file name often carry only show-level
  IDs, so a copy is also attached when its show, season, episode number *and*
  episode title match the Jellyfin episode that already owns that slot (logged
  at INFO, key `title:episode:…`). Jellyfin stays the source of truth.
* Episodes frequently have no episode-level IDs on one side, so the composite
  `show + season + episode` keys are what usually does the work. Kodi show IDs
  come from `VideoLibrary.GetTVShows`, Jellyfin show IDs from the `Series` items.
* Unmatched items are only counted (`unmatched_kodi`, `unmatched_jellyfin`) and
  logged at `DEBUG` (first few titles); run with `--log-level DEBUG` to see why
  something did not pair.
* **Stale Kodi entries** (`kodi_maintenance`): Kodi indexes files by name, so a
  renamed, moved or deleted file leaves the old entry behind until the library
  is cleaned. Set the option to `clean`, `scan` or `clean_and_scan` (or run with
  `--kodi-clean` / `--kodi-scan`): the service then asks Kodi to do it, records
  the action in the state database and carries on. It is a one-shot action --
  select `none` and the action again to run it a second time.

  `VideoLibrary.Clean` / `VideoLibrary.Scan` only *queue* a built-in, so the
  service polls Kodi's movie/episode totals until that queue has settled and
  logs `settled: movies=.. episodes=..` with the before/after numbers. Kodi
  silently drops a clean while it is already scanning (`CleanLibrary is not
  possible while scanning or cleaning` in Kodi's log, "Can't clean up library
  while running background tasks" in the GUI), so a clean whose totals did not
  move is treated as dropped and **retried on the next cycle** -- up to three
  attempts, after which it gives up and records the action as applied. A scan
  that added nothing is only logged. A Kodi that is still working through a long
  scan is waited for (up to 15 minutes per step) instead of being hammered.

  If a clean really has nothing to remove the counts stay put as well: the
  `another copy of ... (path)` lines in the cycle log name the file each
  duplicate entry points at, which shows whether Kodi is holding a file that is
  gone (cleanable) or a second real file.
* **Jellyfin drives the Kodi library** (`kodi_maintenance: mirror`, or
  `--kodi-mirror`): a mapped Kodi source whose library is missing Jellyfin items
  -- or a Kodi library holding stale or duplicated entries, which is what
  deleted duplicate episode copies look like -- is cleaned and rescanned
  (`VideoLibrary.Clean`, then `VideoLibrary.Scan` for that source path) so Kodi
  picks files up under their current names and drops the ones that are gone.
  Nothing is deleted from disk: entries whose file is still on disk stay, and any
  that Kodi cannot pair with a Jellyfin item (e.g. one file covering two
  episodes) are left untouched. Watched/resume state continues to sync in both
  directions after the mirror has run.

## 7. Sync & conflict resolution

For every matched pair, each cycle compares **Kodi**, **Jellyfin** and the
**baseline** recorded in `sync_state.db`:

1. **Active playback is skipped.** Kodi `Player.GetActivePlayers`/`Player.GetItem`
   and Jellyfin `GET /Sessions` are consulted first; anything playing right now is
   left alone so live progress is never overwritten.
2. **Only Kodi changed** since the last sync → Kodi's watched flag, last-played
   time and resume position are pushed to Jellyfin
   (`POST /Users/{userId}/PlayedItems/{itemId}?datePlayed=…` then
   `POST …/Items/{itemId}/UserData`).
3. **Only Jellyfin changed** → Jellyfin's state is pushed to Kodi with
   `VideoLibrary.SetMovieDetails` / `VideoLibrary.SetEpisodeDetails`
   (`playcount`, `lastplayed` in local time, `resume {position,total}`).
4. **Both changed (conflict)** → the newest timestamp wins; Kodi's `lastplayed`
   (local time, converted with `timezone`) is compared against Jellyfin's UTC
   `LastPlayedDate`. Without any timestamp the side that is *watched* is kept, and
   a true tie goes to `first_sync_tie_break` (default `jellyfin`).
5. **Progress noise is ignored.** Resume differences ≤ `resume_threshold_sec`
   (default 15 s) never trigger a write, so float/tick rounding cannot ping-pong.
6. **Finished items keep no resume point.** Whenever the target state is
   "watched", the resume position is explicitly written as `0` on both sides so
   nothing lingers in *Continue Watching*.
7. **Baseline is updated only after a successful write**, so a network failure is
   retried on the next cycle instead of being silently lost.

The baseline is keyed by the canonical key; if a key changes (e.g. Kodi gains a
TMDB ID and the match moves from `imdb:movie:…` to `tmdb:movie:…`) the record is
migrated to the new key automatically.

## 8. Resilience

* **Vero V asleep / powered off:** a connection error or timeout is logged once at
  `INFO` (`Kodi unreachable (…) - skipping cycle until it is back`) and the cycle
  ends immediately. The state database is untouched and the poll loop continues.
* **Jellyfin down / wrong API key:** logged and the cycle is skipped; nothing is
  written to Kodi.
* **`SIGINT`/`SIGTERM`:** the loop stops between cycles and closes SQLite cleanly
  (WAL mode, so the file survives a hard kill too).
* **Unexpected exceptions** inside a cycle are logged with a traceback and the
  daemon keeps running.
* **Jellyfin API drift:** legacy 10.8 routes are tried first and the newer 10.9+
  routes are used automatically on HTTP 404.

## 9. Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `Kodi unreachable (…HTTP 401)` | `kodi_user`/`kodi_password` set in Kodi but not in the config |
| `Kodi returned an error (VideoLibrary.GetMovies failed: … Method not found)` | Kodi web server disabled in `Settings ▸ Services ▸ Control` |
| `Jellyfin user 'matt' not found (available users: …)` | `jellyfin_user` must be the account *name*, not its GUID |
| `unmatched_kodi` is large | Items have no TMDB/IMDb/TVDB IDs on one side — refresh metadata in Jellyfin, or rescrape in Kodi |
| Times off by 1 or 13 hours | `timezone` / `SYNC_TIMEZONE` does not match the Vero V's timezone |
| Everything looks "unwatched" after a first run | First sync has no baseline yet; set `dry_run: true`, inspect, then let it run |

## 10. Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

python -m unittest discover -s tests -t . -v            # stdlib unittest only
python -m src.main --once --dry-run --log-level DEBUG   # against your real servers
```

The test suite covers provider-ID normalisation, matching/ambiguity handling, the
3-way diff engine (conflicts, thresholds, unwatch propagation, watched-state
cleanup), SQLite baseline recording/migration, payload conversion for both APIs,
and full HTTP sync cycles against a local mock Kodi/Jellyfin server.

## 11. Home Assistant app (add-on)

When Jellyfin runs as a Home Assistant add-on, the sync service can run on the
same box as a HA app (formerly "add-on"), managed by Supervisor:

* starts on boot and restarts on failure (`boot: auto`, `restart: unless-stopped`),
* configuration through the app's **Options** form instead of a YAML file
  (Supervisor writes `/data/options.json`, which `src/config.py` reads),
* state kept in the app's persistent `/data/sync_state.db`,
* logs in *Settings ▸ Apps ▸ Kodi Jellyfin Sync ▸ Log*.

It is *not* a Jellyfin plugin or a Kodi add-on: the sync needs both APIs, so a
separate process is the only place it can live. See
`ha_addon/kodi_jellyfin_sync/README.md` for the packaging details.

### Install from the app repository (recommended)

This repo is itself a Home Assistant app repository (`repository.yaml`), so
updates arrive through Home Assistant:

```bash
# Settings > Apps > Repositories > ⋮ > Repositories > Add
#   https://github.com/matthamiltonnz/kodi-jellyfin-sync
# then install "Kodi Jellyfin Sync" from the store, or on the CLI:
TOKEN=$(cat /run/s6/container_environment/HASSIO_TOKEN)
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"repository": "https://github.com/matthamiltonnz/kodi-jellyfin-sync"}' \
     http://supervisor/store/repositories
```

The app then shows up as `<repo-id>_kodi_jellyfin_sync` (Supervisor hashes the
repository URL), with *Update* buttons when a new version is pushed.

### Install as a local app (no repository)

```bash
./scripts/prepare_ha_addon.sh                 # copy src/ into the app folder
# then on Home Assistant OS: copy ha_addon/kodi_jellyfin_sync to /addons/, and
ha apps install local_kodi_jellyfin_sync      # `ha apps` == `ha addons` (2026.x naming)
ha apps start local_kodi_jellyfin_sync
```

`scripts/check_ha_addon_sync.sh` (run in CI) fails if the committed copy in
`ha_addon/kodi_jellyfin_sync/src` drifts from `src/`.

> The example config is called `config.yaml.example`, not `config.example.yaml`:
> Supervisor's repository scanner globs `**/config.*` and would otherwise try to
> parse the example as an app manifest and warn about it.

Notes from a real Supervisor 2026.12 deployment:

* local apps live in `/addons/<slug>/` on the host (i.e. `/addons` inside the SSH
  app) and are exposed as `local_<slug>`; `config.yaml` must sit in that folder,
  the folder name must equal the `slug`, and the files should be owned by root.
* `build.yaml` / `BUILD_FROM` is deprecated: the `Dockerfile` declares
  `FROM python:3.12-slim` itself.
* Supervisor caches the app's parsed config, so after editing `config.yaml` run
  `ha apps reload` and reinstall (or restart Supervisor) before the new
  options/schema take effect.
* `libraries` is a list option in the app's option form (defaults to `[]`); it
  must stay in `options:` as well as `schema:` — Supervisor reports
  "Missing option 'libraries'" if a schema key has no default value. Each entry
  needs all three keys: `jellyfin_library`, `jellyfin_path`, `kodi_source`.
  Typical deployment (Jellyfin library locations on the left, Kodi video sources
  on the right):

  ```json
  "libraries": [
    {"jellyfin_library": "Movies", "jellyfin_path": "/media/Multimedia/Videos/Downloaded Movies", "kodi_source": "nfs://192.168.1.10/Multimedia/Videos/Downloaded Movies"},
    {"jellyfin_library": "Movies", "jellyfin_path": "/media/QNAP/Downloaded 3D Movies", "kodi_source": "nfs://192.168.1.10/Multimedia/Videos/Downloaded 3D Movies"},
    {"jellyfin_library": "Shows", "jellyfin_path": "/media/QNAP/TV", "kodi_source": "nfs://192.168.1.11/Media/TV"}
  ]
  ```

  Get the Jellyfin side from `GET /Library/VirtualFolders` (`Locations`) and the
  Kodi side from the video sources in `sources.xml` (`Files.GetSources`).
* Jellyfin API generations: 10.8 (legacy `/Users/{userId}/...` routes) and
  10.9+/12.x (`/Items?userId=`, `/UserItems/{id}/UserData`,
  `/UserPlayedItems/{id}`); the client probes once and then sticks to the style
  the server speaks. On Jellyfin 12.x `GET /Sessions` requires user
  authentication, so with an API key the active-playback guard relies on Kodi
  (`Player.GetActivePlayers`) only.






## 12. Music libraries

Set `sync_music: true` (environment: `SYNC_MUSIC`) to sync songs as well. Music
has no resume position, so the only thing kept in step is the played flag (and
the play timestamp where the API accepts one):

* Kodi side: `AudioLibrary.GetSongs` and `AudioLibrary.SetSongDetails`
  (`playcount` 0 or 1, `lastplayed`).
* Jellyfin side: `Items?IncludeItemTypes=Audio` plus the same
  `/UserPlayedItems/{id}` and `/UserItems/{id}/UserData` endpoints the video
  sync already uses.

Songs are paired on normalised metadata — album artist, album and title, with
case, accents, punctuation and `(feat. …)` / `[Remastered]` style suffixes
ignored — and whatever is left over is paired on the file name. The two music
libraries therefore do not need the same folder layout or the same share names.
When one metadata key is shared by several files (a FLAC and an MP3 rip of the
same track), both sides are sorted the same way and zipped, which keeps the
pairing — and the baseline key — stable from cycle to cycle.

The first cycle for a pair merges the two libraries: a track played on either
side is marked played on both, so a first sync never unplays a library that has
history on the other side only. After that the three-way baseline takes over,
so playing *or* unplaying a song in Kodi is applied to Jellyfin, and vice versa.
A track that is currently playing on either side is skipped for that cycle and
retried on the next one; with `dry_run: true` every push is only logged.

The music baseline is stored in `music_state.db`, next to the video
`state_db_path` file, so an unbalanced music library can never disturb the video
sync. `libraries` mappings, `kodi_maintenance` and the mirror action are
video-only: music is never cleaned, scanned or removed from either side.

