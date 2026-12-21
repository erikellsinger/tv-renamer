# TV Renamer

TV Renamer turns Automatic Ripping Machine (ARM) MakeMKV title files into Jellyfin-style episode
names, but only after you review the plan. ARM and its official image stay untouched: TV Renamer
watches the ARM TV inbox, probes each title's duration and chapters, matches titles to episodes from
local metadata or TVMaze, stores a reviewable plan in SQLite, and moves files only when you approve
that plan.

- [Security policy](SECURITY.md)
- [Threat model](THREAT_MODEL.md)
- [Agent and reconstruction guide](agents.md)
- [License](LICENSE)

## What it does and does not do

It does:

- Scan `INCOMING_HOST_PATH` recursively for files matching `_t\d{1,3}\.(mkv|mp4|m4v|ts)`, ignoring
  symlinks, hidden directories, `.Trash`, `@eaDir`, `#recycle`, and `lost+found`.
- Wait for a settle window and a configurable number of identical recursive fingerprints before a
  folder becomes a job.
- Probe durations, streams, chapters, and sizes with `ffprobe` using local protocols and a hard
  per-file timeout.
- Match durations to TVMaze or a local `metadata.json`, using a Hungarian solver plus dynamic
  programming for explicit disc layouts.
- Keep every discovered title in the plan, including probe failures, extras, exclusions, and other
  seasons.
- Publish files with atomic no-overwrite moves and journal every apply and undo.
- Restore original paths on request, without overwriting and without deleting ambiguous duplicates.

It does not:

- Replace ARM, call the Jellyfin API, split multi-episode files, or act as a backup system.
- Overwrite an existing target, ever.
- Delete a file when both the source and the target exist; it reports `cleanup_failed` for review.
- Expose a port on the Docker host. A TLS reverse proxy publishes it.

## Architecture

```text
ARM output
   -> stable recursive scanner
   -> matcher subprocess + ffprobe + TVMaze/local metadata
   -> SQLite plan and settings snapshot
   -> authenticated web review
   -> worker apply or undo
   -> Jellyfin library scan
```

| Component | Responsibility |
| --- | --- |
| `web` | Flask behind one Gunicorn worker with four threads on `[::]:8080`; read-only media mounts, read-write state |
| `worker` | Scanner, matcher runner, file applier, undo queue, crash recovery, heartbeat; the only service with read-write media mounts |
| `matcher` | Standalone Python CLI and worker subprocess; duration/chapter costs, Hungarian assignment, disc DP, JSON plans |
| SQLite | Jobs, per-file plan rows, settings snapshots, exclusions, and separate apply/undo action journals (WAL) |
| `ffprobe` | Format, stream, chapter, duration, and size probing with a per-file timeout |
| TVMaze | Outbound HTTPS metadata with an on-disk cache; local `metadata.json` works offline |

Job states:

```text
new -> probing -> ready -> approved -> applying -> done | partial | failed

done | partial -> undo_requested -> undoing -> undone | partial
```

Interrupted `probing` returns to `new`, interrupted `applying` returns to `approved` only after
evidence reconciliation, and interrupted `undoing` returns to `undo_requested`. `ignored` is manual
and never requeued automatically.

## Quick start

Requirements: a Linux Docker host with the Compose v2 plugin, an ARM TV inbox, a Jellyfin TV library,
a local state directory on the same filesystem family as the library (hard links need one filesystem;
do not use NFS or SMB), and a TLS reverse proxy.

```sh
docker network create --ipv6 tv-renamer
cp .env.example .env
chmod 600 .env
```

Set `INCOMING_HOST_PATH`, `LIBRARY_HOST_PATH`, `STATE_HOST_PATH`, `RENAMER_USER`, and
`RENAMER_PASSWORD` in `.env`. Keep that file root-owned, mode 0600, outside version control and
outside every container bind mount.

```sh
docker compose pull
docker compose up -d
docker compose ps
```

The app publishes no host port. Point Nginx Proxy Manager (or another TLS proxy) at
`tv-renamer-web:8080` on the `tv-renamer` network, force HTTPS, and publish `tv-renamer.ellsinger.me`
with both A and AAAA records if you use the example hostname. The process trusts one proxy hop by
default (`RENAMER_PROXY_FIX=1`); raise it only for the real number of proxies in front of the app.

Local build instead of the published image:

```sh
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

In-place renaming instead of the library layout:

```sh
docker compose -f compose.yaml -f compose.in-place.yaml up -d
```

`OUTPUT_MODE` only bootstraps a fresh database. On an existing installation, change output mode in
Settings and rematch ready jobs so their snapshots use the new mode.

## Review workflow

1. ARM writes a new folder of title files. The worker waits for the settle window and the required
   number of identical recursive fingerprints.
2. The matcher probes every title and writes a plan. The job becomes `ready`.
3. Open the job in the web UI. Check the show, season, confidence, warnings, coverage, file statuses,
   and any unassigned episodes or explicit-layout gaps.
4. Edit an episode number while the job is `ready` if the match is close but wrong.
5. Approve. The worker moves the files without overwriting anything.
6. Trigger a Jellyfin library scan; TV Renamer never calls the Jellyfin API.

Undo restores the original paths for the current run only. Apply rows are never rewritten: each undo
is its own action row linked to the apply it reverses.

## Settings

Defaults are created on first run and stored in SQLite. Each plan stores a snapshot; apply and
ready-only edits use that snapshot, not later global settings.

| Key | Default |
| --- | --- |
| `incoming_root` | `/incoming/tv` |
| `library_root` | `/library/tv` |
| `output_mode` | `library` |
| `show_folder_template` | `{show} ({year})` |
| `season_folder_template` | `Season {season:02d}` |
| `filename_template` | `{show} S{season:02d}E{episode:02d} - {title}{ext}` |
| `settle_seconds` | `120` |
| `stable_scans` | `3` |
| `scan_interval` | `30` |
| `probe_timeout` | `60` |
| `matcher_timeout` | `1800` |
| `metadata_cache_ttl` | `86400` |
| `max_cost` | `6.0` |
| `on_conflict` | `skip` |
| `create_season_folders` | `1` |

Templates accept only `{show}`, `{year}`, `{season}`, `{episode}`, `{title}`, and `{ext}`. Integer
fields accept `d`, `2d`, or `02d`-style specs; text fields accept no spec. Targets must resolve inside
their allowed root, including through symlinks. A missing year leaves no empty parentheses.

In-place output renames beside the source and never adds an implicit `Season XX` folder.

Local metadata for offline matching:

```json
{
  "show": "The Expanse",
  "season": 1,
  "episodes": [
    {"number": 1, "title": "Dulcinea", "runtime": 46},
    {"number": 2, "title": "The Big Empty", "runtime": 45}
  ],
  "discs": {
    "1": [1, 2]
  }
}
```

Point the job at it with a matcher metadata path; an explicit `"season": 0` is never replaced by a
season override. Runtimes are minutes. Missing runtimes fall back to the show runtime or the median
known runtime and produce a visible warning.

## Environment

| Variable | Purpose |
| --- | --- |
| `INCOMING_HOST_PATH` | Host ARM TV inbox mounted at `/incoming/tv` |
| `LIBRARY_HOST_PATH` | Host Jellyfin TV root mounted at `/library/tv` |
| `STATE_HOST_PATH` | Local host state directory mounted at `/state` |
| `RENAMER_UID`, `RENAMER_GID` | Dedicated identity, default `10001:10001` |
| `RENAMER_USER`, `RENAMER_PASSWORD` | Required Basic credentials unless explicitly disabled |
| `SECRET_KEY` | Optional signing key; blank creates a stable state-file key |
| `RENAMER_PROXY_FIX` | Trusted proxy hop count, default `1`; `0` disables ProxyFix |
| `RENAMER_SECURE_COOKIES` | Secure session cookie, default `1` |
| `RENAMER_ALLOW_UNAUTHENTICATED` | Explicit trusted-network opt-in, default `0` |
| `OUTPUT_MODE` | Fresh-database bootstrap mode, `library` or `in_place` |
| `TZ` | Container timezone, example `Europe/Stockholm` |
| `STATE_DIR` | State directory inside the container, default `/state` |
| `DB_PATH` | SQLite path, default `<STATE_DIR>/renamer.sqlite3` |
| `UMASK` | File creation mask, default `002` |

Without both credential values and without the opt-in, every route except `/healthz` returns 503.
`/healthz` is the only unauthenticated route.

## Operations

- **Healthchecks.** The web service checks `/healthz`; the worker runs `python -m app.worker
  --healthcheck`, which compares the heartbeat age against the matcher timeout plus scan intervals.
- **Logs.** Both services log to stdout and stderr and inherit the host's journald driver. No
  json-file size options are configured.
- **State.** Back up the state directory (SQLite, WAL, secret key, heartbeat, metadata cache)
  independently from the incoming media and the Jellyfin library.
- **Recovery.** On start, the worker reconciles interrupted action rows against the filesystem, then
  returns interrupted jobs to their retry queues. `cleanup_failed` rows stay for manual review and are
  never auto-deleted.
- **Leftovers.** After apply, the remaining recursive fingerprint and the exclusions for files this
  run did not handle are stored, so unchanged leftovers cannot requeue a job. New or changed titles
  can.
- **Numeric settings.** Invalid numeric values fall back to safe defaults and are clamped to
  documented ranges.

## Tests

```sh
python3 -m pip install -r requirements.txt
python3 -m compileall -q app tests
python3 -m unittest discover -s tests -v
sh -n docker-entrypoint.sh
git diff --check
```

Locally recorded on 2026-12-21 (Python 3.12.14, Flask 3.1.3, Gunicorn 27.0.1):

- `python3 -m unittest discover -s tests` — **212 tests, OK**, no skips; the cross-device copy test
  ran against `/dev/shm`.
- `python3 -m compileall -q app tests` — clean.
- `sh -n docker-entrypoint.sh` — clean.
- `git diff --check` — clean.

Not run in that environment, and therefore not claimed: `docker compose config` for any combination
(the host Docker CLI has no Compose plugin), `docker build`, GHCR publication, Nginx Proxy Manager,
DNS, IPv6 publication, real `ffprobe`/`ffmpeg` media parsing, and Jellyfin library scans. The matcher
tests use a fake `ffprobe` script, which is not a real media-parser test.

CI (`.github/workflows/build.yml`) runs the same unit tests plus Compose validation with dummy host
paths, and builds a `linux/amd64` image with SBOM and provenance. Pull requests build without
pushing; `main` and semantic-version tags push to GHCR, plus a weekly rebuild.

## Deployment files

| File | Purpose |
| --- | --- |
| `compose.yaml` | Production stack from `ghcr.io/erikellsinger/tv-renamer:latest` |
| `compose.build.yaml` | Local build override using `tv-renamer:local` |
| `compose.in-place.yaml` | In-place override with a read-only unused library mount |
| `compose.truenas.example.yaml` | TrueNAS GUI example; replace every `/mnt/POOL` placeholder |
| `.env.example` | Non-secret template; the secrets file stays outside version control |
| `truenas-secrets.env.example` | Secret variable names and format guidance only |

Read each file for the exact mounts, resource limits, and commands; this README does not duplicate
them.
