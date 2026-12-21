# TV Renamer agent guide

## Purpose and reconstruction status

TV Renamer is a review-first web application that turns Automatic Ripping Machine (ARM) MakeMKV title files into Jellyfin-style TV episode names. ARM remains official and untouched. The application probes title durations, matches them to TVMaze or local metadata, stores a reviewable plan in SQLite, and moves files only after explicit approval.

This document is a reconstruction specification. A previous tree historically reported `67 tests, OK, 7 skipped`; that number does not describe any new reconstruction. The actual current results are recorded in `README.md` and in the reconstruction report, and every check that did not run is named there.

The intended project name is `tv-renamer` everywhere. Do not reintroduce `arm-renamer`, `ARM Renamer`, or `disc_episode_matcher` except in explicitly documented legacy migration notes.

Non-goals:

- Replacing ARM or changing its official image.
- Calling Jellyfin's API. Jellyfin discovers changes on its next library scan.
- Splitting multi-episode files.
- Becoming a multi-tenant service or a backup system.

## Non-negotiable constraints

1. **No data loss.** Never overwrite an existing target. Never automatically delete ambiguous source/target duplicates. Keep independent backups of incoming media, the Jellyfin library, and state.
2. **Rootless containers.** Every service has an explicit Compose `user:`. The default dedicated identity is UID/GID `10001:10001`, not ARM's `3010:3011` and not the user's personal UID. Entrypoints must refuse UID 0, not start as root and drop privileges later.
3. **Platform and images.** Build and run `linux/amd64` only. Use rolling latest images and automated upstream-tracking builds. Do not adopt new third-party derived or fork images. Use FOSS components.
4. **Isolation.** Use a dedicated external Docker network named `tv-renamer`, separate bind mounts, dropped capabilities, `no-new-privileges`, read-only root filesystems, resource limits, and no published host ports. Never mount the Docker socket.
5. **Dual stack.** Create the service network with `docker network create --ipv6 tv-renamer`. Internet publication needs A and AAAA records, proxy listening on both families, and real client IP logging for both.
6. **Domain rule.** This is a personal-use service, so the example hostname is `tv-renamer.ellsinger.me`. Treat that hostname as an example until the user confirms the real deployment.
7. **Secrets.** Keep secrets in root-owned mode-0600 env files outside every container bind mount and outside version control. Non-secret Compose environment entries use list form. For TrueNAS GUI apps, use an absolute `env_file` path on a regular dataset outside `.ix-apps`; do not paste secrets into GUI compose text.
8. **Logging.** The target Docker host uses journald. Do not add json-file `max-size` or `max-file` logging options.
9. **Authorization.** Creating or publishing the repository, pushing an image, changing DNS or Nginx Proxy Manager, deploying to TrueNAS or external01, and shared-system changes all require explicit current authorization.
10. **Style.** Python uses four-space indentation. YAML and Compose use two spaces and list-form environment entries. Do not escape YAML colons unnecessarily. Documents do not duplicate full Compose files that already exist in the repository. External HTML links use `target="_blank" rel="noopener"`.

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

Components:

- `web`: Flask behind one Gunicorn worker with four threads, bound to `[::]:8080`. It receives read-only media mounts and read-write state.
- `worker`: polling scanner, matcher subprocess runner, file applier, undo queue, crash recovery, heartbeat, and healthcheck. It alone receives read-write media mounts.
- `matcher`: standalone-capable Python CLI and module. It uses duration/chapter costs, a Hungarian assignment solver, and dynamic programming for contiguous disc layouts.
- `SQLite`: jobs, per-file plans, settings snapshots, exclusions, and separate apply/undo action journals. Use WAL and local storage with hard-link support, not NFS or SMB.
- `ffprobe`: probes format, streams, chapters, duration, and size with a hard per-file timeout and local protocols only.
- `TVMaze`: outbound HTTPS metadata source with an on-disk cache. Local `metadata.json` supports offline matching.
- `Nginx Proxy Manager`: the intended TLS reverse proxy. The app itself publishes no host port.

## File tree

```text
tv-renamer/
  agents.md
  README.md
  SECURITY.md
  THREAT_MODEL.md
  LICENSE
  Dockerfile
  docker-entrypoint.sh
  requirements.txt
  compose.yaml
  compose.build.yaml
  compose.in-place.yaml
  compose.truenas.example.yaml
  .env.example
  truenas-secrets.env.example
  .gitignore
  .dockerignore
  .github/
    workflows/build.yml
    dependabot.yml
  app/
    __init__.py
    config.py
    naming.py
    scanner.py
    apply.py
    db.py
    matcher.py
    worker.py
    web.py
    templates/
      base.html
      index.html
      jobs.html
      job.html
      history.html
      settings.html
      error.html
    static/
      style.css
  tests/
    test_config.py
    test_naming.py
    test_scanner.py
    test_apply.py
    test_db.py
    test_matcher.py
    test_worker.py
    test_recovery.py
    test_web.py
```

`LICENSE` is MIT. `README.md` documents architecture and operation without pasting full Compose files. `SECURITY.md` documents reporting and deployment duties. `THREAT_MODEL.md` is required and must not be omitted while README links to it.

## File contracts

### `app/config.py`

- Resolve `STATE_DIR`, default `/state`, and `DB_PATH`, default `<STATE_DIR>/renamer.sqlite3`.
- Provide environment helpers for paths, booleans, proxy hops, secure cookies, and explicit unauthenticated mode. Invalid values must not silently weaken security.
- `RENAMER_PROXY_FIX` defaults to `1`; `0` disables ProxyFix. Accept only a sensible bounded integer range.
- `RENAMER_SECURE_COOKIES` defaults to true. `RENAMER_ALLOW_UNAUTHENTICATED` defaults to false.
- If `SECRET_KEY` is blank, create a stable random key in the state directory. Write a mode-0600 temporary file, fsync it, and publish with a no-overwrite hard link. Concurrent web/worker creators must converge on one key. Do not fall back to a new random key on every restart.
- Apply `UMASK`, default `002`.

Default database settings:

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

### `app/naming.py`

- Support only `{show}`, `{year}`, `{season}`, `{episode}`, `{title}`, and `{ext}`. Validate fields and format specs with `string.Formatter` when settings are saved.
- Remove reserved path characters, collapse whitespace, remove empty year parentheses, and preserve season and episode zero.
- Library output defaults to `/library/tv/Show (Year)/Season 01/Show S01E01 - Episode Title.mkv`.
- In-place output renames beside the source and never adds an implicit `Season XX` folder, even if the library season-folder option remains enabled.
- Resolve roots and targets and reject targets outside the allowed root, including symlink escapes.
- Validate templates on save and when building targets. Missing years must not leave empty punctuation.

### `app/scanner.py`

- Match ARM titles case-insensitively with `_t\d{1,3}\.(?:mkv|mp4|m4v|ts)$`. The matcher `--arm-only` mode must use the same rule.
- Ignore symlinks, hidden directories, `.Trash`, `@eaDir`, `#recycle`, and `lost+found`.
- Fingerprint the recursive title set using relative path, size, and `mtime_ns`. Probe-failed files remain part of the fingerprint.
- Yield the highest title-containing directory and do not descend below it, preventing overlapping job roots.
- Require both the settle window and a configurable number of identical consecutive recursive fingerprints. Keep tracker state across worker loops.
- Compute settle time from the newest recursive title, not only files directly in the job root.

### `app/apply.py`

- Reject source and target symlinks and enforce optional source and target roots.
- Same-filesystem moves use an atomic no-overwrite hard link followed by source unlink. Do not use `os.replace` on an existing target.
- Cross-device copies use a temporary file in the target directory, source stat-stability checks, SHA-256 verification, file fsync, no-overwrite atomic publication, and directory fsync where supported.
- Conflict policy is only `skip` or `suffix`. Suffix allocation must also be race-safe.
- If publication succeeds but source or temporary cleanup fails, return `cleanup_failed` and preserve evidence for manual review.
- Undo restores the original path without overwriting. If the original is already restored and the target is absent, report idempotent success. If both exist, do not choose one to delete.
- `reconcile_paths(source, target)` returns evidence: both present means `cleanup_failed`; only target means `published`; only source means `not_published`; neither means `failed`.

### `app/db.py`

Use five main tables plus indexes:

- `settings(key, value)`.
- `jobs`: source path, current fingerprint, show/year/season/confidence, status, run, plan JSON, settings snapshot JSON, remaining fingerprint, error, overrides, timestamps, and applied timestamp.
- `files`: job ID, source path, filename, disc/title index, duration, episode fields, target path, status, and message.
- `actions`: job ID, optional file ID, `parent_action_id`, `operation` (`apply` or `undo`), actual operation source and target, status, message, run, and timestamps.
- `exclusions`: job ID and source path for files handled by earlier runs.

Required behavior:

- Store a settings snapshot with every plan. Apply and ready-only web edits use that snapshot, not later global settings.
- Automatic requeue increments `run`, preserves exclusions, deletes old file rows, and clears every stale field: plan, snapshot, remaining fingerprint, show, year, season, confidence, error, and applied timestamp.
- Manual reset/rematch clears previous-run exclusions.
- Use conditional transitions with expected status and, for matcher completion, expected run. A stale web request or matcher subprocess must not overwrite a newer run.
- File edits succeed only while the parent job is `ready`.
- Journal an action before filesystem work. Apply and undo are separate rows. Undo links to its apply row through `parent_action_id` and never rewrites apply history.
- Action source/target fields describe the actual operation. For undo, source is the current renamed file and target is the original path.
- Recovery maps interrupted `probing` to `new`, `applying` to `approved`, and `undoing` to `undo_requested`. Reconcile action evidence before processing any queue.
- After apply, store the fingerprint of remaining files as `remaining_fingerprint` to prevent unchanged leftovers from causing requeue loops.

### `app/matcher.py`

- Preserve the standalone CLI and the `python -m app.matcher` worker entry point.
- Parse season/disc and title indexes from filenames and parent folder names. Strip season and year suffixes iteratively when guessing show names.
- Accept local metadata with `show`, `season`, `episodes`, and optional `discs`. An explicit `season: 0` must not be replaced by an override. Runtimes are minutes.
- Fetch TVMaze with a descriptive User-Agent and a 25-second network timeout. Cache raw responses in the state volume. Use fresh cache within TTL; use stale cache only when TVMaze is unreachable or returns an unreadable response, with a visible warning.
- Missing episode runtimes use the show runtime or median known runtime with a visible warning. Do not fail the entire season solely because some runtimes are missing.
- Invoke ffprobe with `-protocol_whitelist file,pipe`, JSON format/stream/chapter output, and a hard per-file timeout. Kill the timed-out process group and collect its output.
- Keep every discovered title in the plan. Entry statuses include `matched`, `unmatched`, `extra`, `probe_failed`, `excluded`, and `out_of_scope`. Never silently drop probe failures, zero durations, extras, exclusions, or other seasons.
- `--exclude-file` is repeatable. Excluded files remain visible but do not participate in assignment.
- Confidence includes coverage. High confidence requires acceptable duration cost and margin, no unassigned feature files, no explicit-layout gaps, and no probe failures. Explicit-layout gap and bonus costs must affect confidence.
- Write JSON atomically and reject NaN/Infinity in the final plan.
- Standalone `--apply` uses the same no-overwrite move implementation as the worker. Conflict choices are `skip` and `suffix`, never `overwrite`.

Example local metadata:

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

### `app/worker.py`

- Use logger name `tv-renamer.worker` and a single nonblocking state-directory lock.
- Run recovery after acquiring the lock and before scanning or processing queues.
- Run the matcher as a real subprocess with `--arm-only`, probe timeout, total timeout, cache directory/TTL, metadata path, overrides, and exclusions.
- Capture settings when saving the plan. Apply uses the job snapshot even if global settings change while approval is pending.
- Isolate per-file exceptions so one failure does not abort remaining files.
- Set file and action states to `moving` or `copying` before work, then record the final result and actual target.
- After apply, store the remaining recursive fingerprint and previous-run exclusions. Changed leftovers can trigger a new run; unchanged leftovers cannot.
- Undo only current-run apply actions that do not already have a completed or ambiguous undo child. Preserve apply rows unchanged.
- Write an atomic heartbeat. Healthcheck tolerance must include the configured total matcher timeout plus scan intervals, so a long valid match is not declared dead.
- Invalid numeric settings fall back to safe defaults and are clamped to documented ranges.

### `app/web.py` and UI

- Missing either Basic-auth credential returns HTTP 503, failing closed. `/healthz` is the only unauthenticated route.
- Require Basic authentication and CSRF tokens for normal operation. Unauthenticated mode is an explicit trusted-network opt-in and does not disable CSRF.
- Configure HttpOnly, SameSite=Lax session cookies and Secure cookies by default. Apply ProxyFix only for the configured number of real proxy hops.
- Limit request bodies to 64 KiB.
- Add `Cache-Control: no-store, private`, `Vary: Cookie`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, a restrictive CSP with `frame-ancestors 'none'`, and HSTS on secure requests.
- Approve, ignore, rescan, rematch, and undo use conditional state transitions. Busy jobs cannot be edited or reset.
- File episode edits are ready-only and use the plan's settings snapshot.
- Settings validate absolute existing media paths, templates, conflict policy, and all numeric ranges. The web process must not create library directories through a read-only mount.
- Templates show snapshot warnings, coverage, warnings, file messages, operation type, parent action links, and season zero correctly. Restrict forms to valid states.
- Rename all visible branding to TV Renamer and keep the stylesheet's `:root` block intact.

Routes:

- GET `/`, `/jobs`, `/jobs/<int:job_id>`, `/history`, `/settings`, `/healthz`.
- POST `/jobs/<int:job_id>/approve`, `/ignore`, `/rescan`, `/rematch`, `/undo`.
- POST `/files/<int:file_id>/episode`.
- POST `/settings`.

## State model

Normal apply flow:

```text
new -> probing -> ready -> approved -> applying -> done | partial | failed
```

Undo flow:

```text
done | partial -> undo_requested -> undoing -> undone | partial
```

Other rules:

- `ignored` is manual and is not automatically requeued.
- Interrupted `probing` returns to `new`.
- Interrupted `applying` returns to `approved` only after evidence reconciliation.
- Interrupted `undoing` returns to `undo_requested` only after evidence reconciliation.
- File states include `pending`, `moving`, `copying`, `moved`, `copied`, `skipped`, `failed`, `cleanup_failed`, `unmatched`, `excluded`, and `undone`.
- `interrupted` is an action-journal state meaning no target was published and a retry may be queued. It is not permission to delete anything.

## Environment and deployment contracts

Environment variables include:

| Variable | Purpose |
| --- | --- |
| `INCOMING_HOST_PATH` | Host ARM TV inbox mounted at `/incoming/tv` |
| `LIBRARY_HOST_PATH` | Host Jellyfin TV root mounted at `/library/tv` |
| `STATE_HOST_PATH` | Local host state directory mounted at `/state` |
| `RENAMER_UID`, `RENAMER_GID` | Dedicated identity, default `10001:10001` |
| `RENAMER_USER`, `RENAMER_PASSWORD` | Required Basic credentials unless explicitly disabled |
| `SECRET_KEY` | Optional signing key; blank creates a stable state-file key |
| `RENAMER_PROXY_FIX` | Trusted proxy hop count, default `1` |
| `RENAMER_SECURE_COOKIES` | Secure session cookie, default `1` |
| `RENAMER_ALLOW_UNAUTHENTICATED` | Explicit trusted-network opt-in, default `0` |
| `OUTPUT_MODE` | Fresh-database bootstrap mode, `library` or `in_place` |
| `TZ` | Container timezone, example `Europe/Stockholm` |

`OUTPUT_MODE` only bootstraps a fresh database. Existing installations must also change Settings and rematch ready jobs so their snapshots use the new mode.

### Compose files

- `compose.yaml`: production GHCR image `ghcr.io/erikellsinger/tv-renamer:latest`, `linux/amd64`, `pull_policy: always`, explicit rootless user, no ports, separate web/worker mount permissions, healthchecks, read-only roots, a 128 MiB `/tmp` tmpfs, dropped capabilities, `no-new-privileges`, and CPU/memory/PID limits.
- The external `tv-renamer` network is not internal because the worker needs outbound HTTPS to TVMaze unless all folders use local metadata. No subnet pin is needed unless another configuration references the CIDR.
- `compose.build.yaml`: local development override using `tv-renamer:local`.
- `compose.in-place.yaml`: in-place override and read-only unused library mount. Verify environment and volume merging with `docker compose config`; do not assume the override is correct without running it.
- `compose.truenas.example.yaml`: GUI-specific example with literal nonsecret configuration and an absolute secrets-only env file. Replace every `/mnt/POOL` placeholder before use.
- `truenas-secrets.env.example`: contains only secret variable names and format guidance, never real credentials.

### Container build

- Use a rolling official `python:3-slim` base for `linux/amd64`.
- Install `ca-certificates`, `ffmpeg`, and `tini` with apt metadata cleaned afterward.
- Create the configured nonroot UID/GID, copy only application code and LICENSE, and set the nonroot `USER` in the Dockerfile as well as Compose.
- `docker-entrypoint.sh` refuses UID 0 and an absent or unwritable state directory, applies umask, and execs the command.
- Dependency floor established on 2026-12-21: `Flask>=3.1.3` and `gunicorn>=27.0.1`. Recheck advisories before every publication.
- Gunicorn binds `[::]:8080`; the intended command uses one worker, four threads, bounded timeouts, request recycling, and stdout/stderr logs.

### Proxy and DNS

The example deployment creates `tv-renamer.ellsinger.me` with A and AAAA records, connects NPM to the `tv-renamer` network, forwards to `tv-renamer-web:8080` over HTTP, and forces HTTPS. Use an NPM IP allowlist where possible. Do not stack two Basic-auth layers unless the first preserves the original `Authorization` header.

### CI and image publication

`.github/workflows/build.yml` must:

- Install requirements and run compileall, unittest, `sh -n docker-entrypoint.sh`, and `git diff --check`.
- Validate base, local-build, and in-place Compose combinations with dummy host paths.
- Build only `linux/amd64`, with SBOM and provenance.
- Push on main and semantic-version tags, rebuild weekly for base/dependency updates, and build pull requests without pushing.
- Use the currently verified official action majors: checkout v7, setup-python v7, Buildx v4, login v4, metadata v6, and build-push v7. Reverify these before reconstructing CI.

`.github/dependabot.yml` covers pip, Docker, and Actions weekly. A first GHCR package can be private; changing visibility and registry credentials are deployment actions requiring authorization.

## Threat model requirements

Create `THREAT_MODEL.md` with fresh advisory research dated at reconstruction time. Cover all of these areas:

1. **Storage and execution:** who can alter SQLite, request moves, write media, or influence ffprobe and metadata parsing.
2. **C2, exfiltration, and relay:** outbound TVMaze HTTPS, metadata cache contents, logs, and whether any endpoint can proxy attacker data.
3. **Domain content:** authenticated metadata rendering, phishing or QR-content potential, Safe Browsing reputation, CSP, framing, CORS, and embed exposure.
4. **Advisories:** Flask, Gunicorn, Python base image, FFmpeg/ffprobe, and action dependencies. Always-latest reduces exposure but does not prove all issues are fixed.
5. **DoS and bandwidth:** large folders, recursive scans, ffprobe crashes or hangs, hashing large files, request bodies, missing application rate limits, and Compose resource limits.
6. **AI-agent abuse:** prompt injection through episode titles or metadata, fraudulent approve/undo requests, secret exfiltration, and unsafe autonomous deployment. Require explicit user authorization for shared-system actions.
7. **Mitigations and monitoring:** authentication, IP allowlisting, read-only web mounts, no-overwrite moves, journals, backups, security headers, outbound restrictions, and host-level rate limiting.

Watch reverse-proxy 401/429/5xx responses, worker heartbeat age, `cleanup_failed` and `interrupted` actions, ffprobe timeouts, unexpected outbound traffic, CPU/memory/PID limits, and duplicate source/target paths.

Advisory baseline links for reconstruction research:

- [Flask GHSA-68rp-wp8r-4726](https://github.com/pallets/flask/security/advisories/GHSA-68rp-wp8r-4726), fixed in Flask 3.1.3.
- [Gunicorn 27.0.0 release](https://github.com/benoitc/gunicorn/releases/tag/27.0.0).
- [Gunicorn CVE-2026-134820 advisory](https://www.vulncheck.com/advisories/gunicorn-25.2.0-before-27.0.0-http-request-smuggling-via-asgi-python-parser) and [CVE-2026-134821 advisory](https://www.vulncheck.com/advisories/gunicorn-25.2.0-before-27.0.0-memory-exhaustion-via-asgi-http-1-parser). These concern the pure-Python ASGI parser; TV Renamer intends WSGI, but the dependency floor was still raised.
- [FFmpeg security](https://ffmpeg.org/security.html) and [Debian FFmpeg tracker](https://security-tracker.debian.org/tracker/source-package/ffmpeg). Do not claim affected or unaffected status without checking the actual base-image package version. Timeouts and resource limits mitigate availability impact, not every memory-safety risk.

Residual risk to document honestly: a compromised web process can alter the shared SQLite queue and ask the worker to perform approved operations. FFmpeg parsing of malicious media remains a native-code risk. The app has no built-in account system, full rate limiting, malware scanning, or multi-tenant isolation.

## Test reconstruction

Use only stdlib unit tests, temporary directories, and a fake `ffprobe` for local tests. Include a real matcher subprocess test. Flask tests may skip locally only when Flask is unavailable; CI installs requirements and must run them.

Required coverage:

- `test_config.py`: stable mode-0600 secret, concurrent secret creation, explicit key, proxy validation, boolean parsing, and defaults.
- `test_naming.py`: reserved characters, missing year, season zero, template rejection, in-place behavior, and symlink/root escape.
- `test_scanner.py`: suffix alignment, recursive fingerprints, settle time, consecutive stability, non-overlapping roots, and symlink exclusion.
- `test_apply.py`: no overwrite, suffixes, root enforcement, symlinks, cleanup failure, real cross-device copy when available, hash mismatch, idempotent undo, and duplicate reconciliation.
- `test_db.py`: snapshots, stale-field clearing, conditional transitions, stale matcher completion, ready-only edits, exclusions, recovery states, and linked undo history.
- `test_matcher.py`: show-name parsing, season zero, runtime fallback, fresh/stale cache, ffprobe timeout and protocol arguments, complete plan statuses, coverage-aware confidence, exclusions, no-overwrite CLI apply, and real CLI subprocess integration with fake ffprobe.
- `test_worker.py`: match/apply, leftover suppression, new-disc requeue, snapshot isolation, per-file failure continuation, undo history, matcher arguments, numeric fallback, and heartbeat healthcheck.
- `test_recovery.py`: apply and undo crash windows, published/not-published/ambiguous evidence, legacy rows, and no automatic duplicate deletion.
- `test_web.py`: fail-closed auth, health endpoint, Basic auth, CSRF, security headers, ready-only editing, settings validation, busy-state restrictions, and season-zero handling.

Run:

```sh
python3 -m pip install -r requirements.txt
python3 -m compileall -q app tests
python3 -m unittest discover -s tests -v
sh -n docker-entrypoint.sh
git diff --check
```

Validate deployment syntax with dummy host paths:

```sh
docker compose -f compose.yaml config --quiet
docker compose -f compose.yaml -f compose.build.yaml config --quiet
docker compose -f compose.yaml -f compose.in-place.yaml config --quiet
```

Do not claim Flask, Gunicorn, Docker, Compose, GHCR, NPM, DNS, IPv6, real ffprobe, or Jellyfin runtime verification unless those checks actually ran. A fake ffprobe test is not a real media-parser test.

## Reconstruction order

1. Create the file tree, LICENSE, ignore files, and this guide. Preserve the naming, rootless, dual-stack, secrets, and authorization constraints.
2. Implement `config.py`, `naming.py`, `scanner.py`, and `apply.py` with their unit tests first.
3. Implement `db.py`, then worker snapshots, conditional transitions, action journaling, recovery, and undo tests.
4. Implement the matcher CLI, cache, ffprobe wrapper, complete plan statuses, and real subprocess integration tests.
5. Implement the worker loop and remaining-fingerprint/exclusion behavior.
6. Implement Flask security and routes, templates, and Flask tests. Ensure CI cannot skip them.
7. Add Compose overrides, Dockerfile, entrypoint, CI, Dependabot, README, SECURITY, and THREAT_MODEL. Validate every Compose combination with Docker when available.
8. Run the full suite and static checks. Record the actual test count and every unrun runtime check.
9. Package only a clean source archive. Exclude `.env`, real secret files, SQLite databases, state, heartbeats, caches, generated plans, `__pycache__`, and temporary files.
10. Stop before repository creation, image publication, DNS/proxy changes, or deployment unless the user explicitly authorizes those actions in the current conversation.

## Definition of done

A reconstruction is complete only when:

- Every file in the tree exists and uses the `tv-renamer` name.
- No move can overwrite a target or automatically delete an ambiguous duplicate.
- Apply and undo survive the tested crash windows with intact history.
- Plans retain settings snapshots and all discovered files, including failures and exclusions.
- Scanner and matcher title rules match, and unchanged leftovers do not requeue.
- Web authentication fails closed and file edits are ready-only.
- Containers are rootless, amd64-only, dual-stack-ready, isolated, and publish no ports.
- Compose syntax, shell syntax, compileall, and all unit tests have actual recorded results.
- README links resolve, including `THREAT_MODEL.md`.
- The final report states exactly which runtime checks remain unrun.
