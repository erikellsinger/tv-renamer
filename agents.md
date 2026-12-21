# TV Renamer — project definition and handover

This is the working definition of TV Renamer for whoever maintains it next. It describes what the system
is, how it is built, which invariants must never break, how to verify a change, and what is still
unfinished. Read it before touching code. `README.md` is the short user-facing setup guide.

Owner: Erik Ellsinger (`erikellsinger`). Repository: <https://github.com/erikellsinger/tv-renamer>,
default branch `main`, license MIT.

## 1. What the system is

TV Renamer turns Automatic Ripping Machine (ARM) MakeMKV title files such as `Movie_t01.mkv` into
Jellyfin-style episode names — `/library/tv/Show (Year)/Season 01/Show S01E01 - Title.mkv` — but only
after a human approves a plan. It never modifies ARM, its image, or ARM's database.

```text
ARM output
   -> stable recursive scanner            (app/scanner.py)
   -> matcher subprocess + ffprobe        (app/matcher.py)
      + TVMaze / local metadata
   -> SQLite plan and settings snapshot   (app/db.py)
   -> authenticated web review            (app/web.py, templates)
   -> worker apply or undo                (app/worker.py, app/apply.py)
   -> Jellyfin library scan               (outside this project)
```

The default deployment is **one container** running two processes under `app/supervisor.py`; the split
topology in `compose.split.yaml` runs them as two services:

| Process | Started by | Media mounts | Owns |
| --- | --- | --- | --- |
| `web` | `gunicorn … app.web:create_app()` (1 worker × 4 threads, `[::]:8080`) | single mode: read-write; split mode: **read-only** | review UI, settings, approvals, CSRF, auth |
| `worker` | `python -m app.worker` | read-write in both modes | scan, matcher subprocess, moves, undo, recovery, heartbeat |

Single mode is the default because the deployment is LAN-only and one container is simpler to operate.
The cost is explicit: both processes share the container's read-write media mounts, so a compromised
web process can write media directly instead of only queueing work through SQLite. `compose.split.yaml`
restores the read-only web mounts when that boundary matters.

The matcher (`python -m app.matcher`) is both a worker subprocess and a standalone CLI. It is the only
component that probes media, and it writes a JSON plan but never touches the database.

Non-goals, do not implement them by accident: replacing ARM, calling the Jellyfin API, splitting
multi-episode files, multi-tenancy, acting as a backup system, deleting files to resolve ambiguity.

## 2. Hard constraints

1. **No data loss.** Never overwrite an existing target. Never delete a file when the source and target
   both exist. Ambiguous evidence is reported (`cleanup_failed`, `ambiguous`), never "fixed" by deletion.
2. **Rootless containers.** Every Compose service sets `user:` (`10001:10001` by default). The entrypoint
   refuses UID 0; it never starts as root and drops privileges.
3. **amd64 only.** `platform: linux/amd64`, rolling `python:3-slim`, no third-party derived images.
4. **Isolation.** External Docker network `tv-renamer`, one published host port for LAN access
   (`${RENAMER_PORT:-8080}`, never port-forwarded from the router; drop it or bind it to loopback when a
   proxy fronts the app), no Docker socket, `cap_drop: ALL`, `no-new-privileges`, read-only root
   filesystems, tmpfs `/tmp` (128 MiB), and CPU/memory/PID limits. Media and state mounts are per service;
   the default single container necessarily mounts media read-write for both processes, which
   `compose.split.yaml` avoids.
5. **Dual stack.** `docker network create --ipv6 tv-renamer`; Gunicorn binds `[::]:8080`; the proxy
   publishes A and AAAA. Example hostname `tv-renamer.ellsinger.me` is an example, not a commitment.
6. **Secrets.** Root-owned mode-0600 env files outside every bind mount and outside version control.
   Compose `environment:` uses list form and contains no secrets. `truenas-secrets.env.example` holds
   secret names only.
7. **Logging.** The Docker host uses journald. Do not add json-file `max-size`/`max-file` options.
8. **Style.** Python four-space indentation, YAML two spaces, list-form Compose environment entries,
   no escaped colons in YAML, external HTML links use `target="_blank" rel="noopener"`. Do not paste whole
   Compose files into docs — link or describe them.

## 3. Repository layout

```text
agents.md                              this file
README.md                              short setup and operation guide
SECURITY.md                            reporting and deployment duties
THREAT_MODEL.md                        assets, trust boundaries, advisories, residual risk
LICENSE                                MIT
Dockerfile                             linux/amd64 python:3-slim, ffmpeg, tini, nonroot UID/GID
docker-entrypoint.sh                   refuses UID 0, requires writable /state, applies umask, execs
requirements.txt                       Flask>=3.1.3,<4 and gunicorn>=27.0.1,<28
compose.yaml                           default single-container stack from GHCR (build context included)
compose.split.yaml                     optional two-container stack with read-only web media mounts
compose.truenas.example.yaml           TrueNAS GUI example, /mnt/POOL placeholders
.env.example                           non-secret host paths, UID/GID, flags
truenas-secrets.env.example            secret names and guidance only
.github/workflows/build.yml            tests, Compose validation, amd64 build + GHCR push
.github/dependabot.yml                 pip, docker, github-actions, weekly
app/__init__.py                        package, __version__
app/config.py                          env parsing, Config, stable secret-key creation
app/naming.py                          templates, sanitising, target building, root enforcement
app/scanner.py                         ARM title rule, snapshots, fingerprints, stability tracker
app/apply.py                           no-overwrite publish, verified copy, undo, reconciliation
app/db.py                              schema and every state transition
app/matcher.py                         ffprobe wrapper, metadata, assignment, plan JSON, CLI
app/supervisor.py                      runs gunicorn + worker in one container, combined healthcheck
app/worker.py                          loop, matcher subprocess, apply/undo, recovery, heartbeat
app/web.py                             Flask app factory, auth, CSRF, headers, routes
app/templates/*.html                   base, index, jobs, job, history, settings, error
app/static/style.css                   dark/light theme, keep the `:root` block
tests/test_*.py                        stdlib unittest only, one file per module area
```

The tree is deliberately flat; there are no packaging files, no `setup.py`, and no third-party test
runner. `python3 -m unittest discover -s tests` must keep working from the repository root.

## 4. Module contracts

Names below are the public seams. Tests and the worker depend on them; renaming requires updating both.

### `app/config.py`

- `ConfigError(ValueError)`, `Config(state_dir, db_path, secret_key, proxy_fix=1, secure_cookies=True,
  allow_unauthenticated=False, umask=0o002, user="", password="", output_mode="library")`.
- Properties: `auth_configured` (both credentials non-empty), `auth_required` (not
  `allow_unauthenticated`), `cache_dir`, `heartbeat_path`, `lock_path`, `as_dict()`.
- Helpers: `env_path`, `env_bool`, `env_int(environ, name, default, minimum, maximum)`, `env_umask`,
  `apply_umask`, `build_config(environ=None)`, `load_secret_key(state_dir, environ=None)`.
- Invalid booleans/integers/umask raise `ConfigError`; nothing silently weakens security.
- `load_secret_key`: `SECRET_KEY` wins; otherwise a stable key in `<state>/secret_key`, written to a
  mode-0600 temp file, fsynced, published with a no-overwrite hard link. Concurrent creators converge on
  one key (`FileExistsError` → read the winner).
- Constants: `DEFAULT_SETTINGS`, `NUMERIC_BOUNDS`, `INTEGER_SETTINGS`, `BOOLEAN_SETTINGS`,
  `TEMPLATE_SETTINGS`, `PATH_SETTINGS`, `OUTPUT_MODES`, `CONFLICT_POLICIES`, `PROXY_FIX_MAX` (5).

### `app/naming.py`

- `validate_template(template, kind="filename")` accepts only `{show} {year} {season} {episode} {title}
  {ext}`, rejects conversions (`!r`), rejects specs on text fields, and for integer fields allows only
  `d`, `2d`, `02d`-shaped specs (`ALLOWED_INT_SPECS`). Also rejects path separators, empty templates, and
  templates that render to nothing.
- `sanitize_component`: replaces reserved characters `< > : " / \ | ? *` with spaces, drops control
  characters, collapses whitespace and repeated ` - `, removes empty `()[]{}`, trims separators, and
  prefixes Windows reserved names (`con`, `prn`, `aux`, `nul`, `com1-9`, `lpt1-9`) with `_`.
- `build_library_target(root, settings, show, year, season, episode, title, ext)` →
  `root/Show (Year)/Season 01/Show S01E01 - Title.mkv`. A missing year renders as nothing, never `()`.
- `build_in_place_target(source, settings, ...)` → sibling of the source; ignores
  `create_season_folders`, never creates a `Season XX` directory.
- `build_target(settings, entry)` dispatches on `output_mode` and appends the real extension when the
  template omits `{ext}`.
- `resolve_target(root, target)` resolves both sides (following symlinks) and raises `NamingError` when
  the target equals or escapes the root. Every target build is validated; the web process never creates
  directories.

### `app/scanner.py`

- `ARM_TITLE_PATTERN = r"_t\d{1,3}\.(?:mkv|mp4|m4v|ts)$"` (case-insensitive), `is_arm_title`.
  The matcher must use this same function, not a second copy of the rule.
- `is_ignored_directory`: hidden names, `.Trash`/`.trash`, `@eaDir`, `#recycle`, `lost+found`; symlinked
  files and directories are always skipped.
- `scan(root)` → `Snapshot(root, fingerprint, newest_mtime_ns, titles, title_directories)`.
  `fingerprint` is the SHA-256 of the sorted `[relative_path, size, mtime_ns]` list, so probe-failed and
  unrunnable files still participate.
- `title_roots(root)` returns the highest directories that directly contain titles and stops descending,
  which keeps job roots from overlapping.
- `StabilityTracker.observe(root, snapshot, settle_seconds, stable_scans, now)` requires a changed-or-not
  fingerprint streak **and** `now - newest_mtime_ns/1e9 >= settle_seconds`; `forget(root)` after match or
  apply; `reset()`, `count(root)` for tests. State survives across worker loops by design.

### `app/apply.py`

- `MoveResult(status, source, target, method, message, suffixed)` with `ok` (`published`, `skipped`,
  `already_restored`) and `needs_review` (`cleanup_failed`, `ambiguous`, `failed`).
- `move_file(source, target, source_root=None, target_root=None, on_conflict="skip")`:
  rejects symlinked sources/targets and root escapes; creates the parent; same filesystem uses
  `os.link` then `os.unlink` (atomic no-overwrite, never `os.replace`); cross-device copies to
  `.<name>.<token>.tmp` in the target directory, checks source size/mtime stability, verifies SHA-256
  of both, fsyncs file and directory, then publishes with `os.link`.
- `candidates(target, on_conflict)` yields `name (1..999).ext` for `suffix`; allocation stays race-safe
  because every candidate is claimed with a failing-if-exists link.
- `undo_move(original, current, target_root=None)` → `published` when it moves back, `already_restored`
  when the original is back and the current path is gone, `ambiguous` when both exist (nothing deleted),
  `failed` when neither exists.
- `reconcile_paths(source, target)` → `cleanup_failed` (both), `published` (only target),
  `not_published` (only source), `failed` (neither). Recovery is built on this.
- `same_device(source, target_directory)` is patchable in tests.

### `app/db.py`

- `Database(path)` connects lazily: WAL, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=30s`,
  schema created on connect; `transaction()` is `BEGIN IMMEDIATE`. `close()` for tests.
- Settings: `get_settings()` (defaults merged with stored), `stored_settings()`, `save_settings(values)`.
- Jobs: `create_job(source_path, fingerprint, overrides=None)` (idempotent per source path),
  `get_job`, `get_job_by_source`, `list_jobs`, `status_counts()` (one SQL `GROUP BY` for the overview,
  statuses with no jobs absent), `jobs_with_status`, `update_job`,
  `transition(job_id, expected, new, expected_run=None, **fields)` (the only safe way for web and worker
  to change state; accepts a tuple of expected statuses), `save_matcher_result(job_id, run, plan,
  snapshot, show, year, season, confidence)` (requires `status='probing' AND run=?`), `fail_probe`,
  `requeue_job(job_id, clear_exclusions=False)`, `set_fingerprint`, `set_remaining_fingerprint`.
- Files: `replace_files(job_id, entries)`, `get_files`, `get_file`, `update_file` (unconditional, worker
  use only), `set_file_episode(file_id, season, episode, episode_title=None, target_path=None)`,
  ready-only by SQL subquery, which also moves an `unmatched` row to `pending` in that same guarded
  statement so the flip cannot land after the job left `ready`.
- Actions: `journal_action(job_id, operation, source_path, target_path, file_id=None,
  parent_action_id=None, status="interrupted", run=1, filename=None, size=None)`, `finish_action`,
  `get_action`, `list_actions`, `interrupted_actions`, `undo_children`,
  `current_run_apply_actions(job_id, run)`. `filename` and `size` keep the file identity after
  `requeue_job` deletes the file rows (`actions.file_id` is `ON DELETE SET NULL`), and `size` lets undo
  detect a replaced renamed file. `_add_missing_action_columns(conn)` adds both to a database created by
  an older release on connect.
- Exclusions: `add_exclusion`, `get_exclusions`, `clear_exclusions`.
- Module helpers: `utcnow`, `loads`, `job_plan(job)`, `job_snapshot(job)`, `_dumps`.
- `requeue_job` increments `run`, deletes file rows, clears plan, snapshot, remaining fingerprint, show,
  year, season, confidence, error, applied_at, and preserves exclusions unless asked to clear them.

### `app/matcher.py`

- Probing: `probe_file(path, probe_bin="ffprobe", timeout=60)` runs
  `ffprobe -v error -protocol_whitelist file,pipe -show_format -show_streams -show_chapters
  -print_format json`, in its own session so a timeout can `killpg`; zero or unparseable duration is a
  failure with a message, never a silent drop.
- Parsing: `guess_show_name(media_name, parents)`, `parse_show_info(...)` → show, year, season, disc,
  title_index; suffixes (`_tNN`, season, year, disc) are stripped iteratively and parent folders are used
  as fallbacks. Season `0` is a real season (`S00`).
- Metadata: `load_local_metadata`, `metadata_from_payload(payload, fallback_season, source)` (an explicit
  `"season": 0` beats any override), `metadata_year(payload)`, `season_episodes`, `fill_missing_runtimes`
  (show runtime, else median, always with a warning).
- TVMaze: `fetch_tvmaze(show, cache_dir, ttl=86400, timeout=25, http_get=None, now=None)` returns
  `(payload, source, warnings)` where source is `cache`, `tvmaze`, or `stale-cache` (only when fresh cache
  expired and the network or the response failed). `write_cache`/`read_cache`/`cache_path_for` handle the
  raw JSON plus `fetched_at`.
- TVMaze wire shape: `singlesearch/shows?q=…&embed=episodes` nests episodes under `_embedded.episodes`,
  never at the top level. `normalize_tvmaze_payload(payload)` copies them to `episodes` and is applied
  after a live fetch (so the cache stores the normalized payload), to `stale-cache` results through
  `tvmaze_payload_to_metadata`, and again in `tvmaze_payload_to_metadata(payload, season, show_name)`
  itself, which keeps older cache files readable. Tests must mock this shape, not a top-level `episodes`.
- Assignment: `duration_cost(minutes, runtime, chapters)` subtracts `CHAPTER_BONUS` (0.5);
  `hungarian(cost)` is the solver; `improve_assignment` is a 2-opt tie-breaker (deterministic diagonals);
  `dp_assign` is the contiguous disc DP with `DISC_GAP_COST` (1.5); `margin_for` measures separation.
- `build_plan(options)` is the whole pipeline and returns the plan dict. `options` keys:
  `input, show, year, season, metadata, exclude_files, path_context, arm_only, output_mode, library_root,
  show_folder_template, season_folder_template, filename_template, create_season_folders, on_conflict,
  probe_bin, probe_timeout, total_timeout, cache_dir, cache_ttl, max_cost, http_get`.
- Path context: the folder names above `--input` arrive as `path_context` (`--path-context`, repeatable,
  outermost first) and every title is parsed as `(*path_context, input.name, *relative_parents)`. The
  job root itself is therefore part of the haystack, so `Show (Year)/Season NN` layouts keep their year
  and season instead of losing them. `worker.path_context(incoming_root, source_path)` produces the
  flag values from the job path.
- Show year resolution: `--year`, then the metadata year (`Metadata.year`, from a local `year` key or
  TVMaze's `premiered` through `metadata_year(payload)`), then the first year parsed out of a filename or
  folder name. Season resolution: metadata season, `--season`, the first season parsed from the path, a
  single season declared by the metadata episodes, and finally season `1` with a warning.
- Plan keys: `version, show, year, season, episodes, entries, metadata_source, confidence,
  confidence_level, warnings, unassigned_episodes, gaps, output_mode, on_conflict, max_cost, created_at,
  matched, total_titles` (plus `apply_results` when `--apply` ran).
- Entry statuses: `matched`, `unmatched`, `extra`, `probe_failed`, `excluded`, `out_of_scope`. Every
  discovered title is kept, and each non-matched status also produces a warning.
- Confidence: `0.55*coverage + 0.25*(1 - cost/max_cost) + 0.20*min(1, margin)` minus 0.10 per probe
  failure, 0.10 per extra, 0.05 per layout gap, 0.02 per unassigned episode, 0.01 per warning. `high`
  additionally requires no probe failures/extras/gaps/unassigned episodes, average cost ≤ half of
  `max_cost`, a margin ≥ 0.25, and at least one match.
- `Deadline` enforces the total timeout: checked before and after each probe, and the per-probe timeout is
  capped by the remaining budget (`max(1, min(probe_timeout, ceil(remaining)))`).
- `write_plan` is atomic (temp file + fsync + replace) and `_assert_finite` rejects NaN/Infinity anywhere.
- `apply_plan` reuses `apply.move_file`; conflicts are only `skip` or `suffix`.
- CLI (`build_parser`, `main`): `--input --output --show --year --season --metadata --exclude-file
  (repeatable) --path-context (repeatable) --arm-only --output-mode --library-root --show-folder-template
  --season-folder-template --filename-template --create-season-folders --on-conflict --probe-bin
  --probe-timeout --total-timeout --cache-dir --cache-ttl --max-cost --apply`. Exit `0` success,
  `2` `MatchError`, `3` `MatcherTimeout`.

### `app/worker.py`

- Logger name is `tv-renamer.worker`; `StateLock(path)` uses nonblocking `flock`.
- `sanitize_settings(settings)` drops unknown keys, clamps `NUMERIC_BOUNDS` (0-86400 seconds, 1-100
  stable scans, 1-3600 scan interval, 1-3600 probe timeout, 10-86400 matcher timeout, 0-2592000 cache TTL,
  0-1440 max cost), coerces booleans, and falls back on `skip`/`library`.
- `build_matcher_command(settings, source_path, output_path, base_command=None, extra_arguments=None,
  exclusions=None, overrides=None)` is the single place matcher arguments are composed; `--arm-only` is
  always present and `--path-context` carries the folders between `incoming_root` and the job root.
- `path_context(incoming_root, source_path)` returns those folder names outermost first, and an empty
  tuple when the job root is not below the incoming root.
- `heartbeat_tolerance(settings) = matcher_timeout + 4*scan_interval + 30`;
  `write_heartbeat` is atomic and mode 0600; `healthcheck(path, settings, now=None)` → `(ok, message)`.
- `recover(database, reconciler=apply.reconcile_paths)` reconciles every `interrupted|moving|copying`
  action against the filesystem, maps `probing→new`, `applying→approved` (only when no `cleanup_failed`
  or `ambiguous` row is left for that job), `undoing→undo_requested`.
- `Worker(cfg, database=None, matcher_command=None, sleep=None, extra_matcher_args=None)`; `run_once()`
  recovers once, scans, applies approved jobs, processes undo requests, and beats the heartbeat. `loop()`
  takes the lock and repeats.
  `extra_matcher_args` exists so tests can inject `--probe-bin`/`--metadata`; `sanitize_settings` would
  otherwise strip those keys.
- Scan decision table (per stable root): unknown → `create_job`; `probing|applying|undoing` → skip;
  `ready` → refresh fingerprint only; `ignored` → skip; terminal (`done|partial|failed|undone`) → requeue
  only when the current fingerprint differs from `remaining_fingerprint` (and not when the stored
  fingerprint already equals the current one with no remaining fingerprint); `new` → wait for stability,
  then match.
- `match` journals nothing itself; it transitions `new→probing`, writes
  `<state>/plans/job-<id>-run-<run>.json`, runs the subprocess with `matcher_timeout + 60`, calls
  `save_matcher_result` (a stale run is discarded), then `replace_files` with `PLAN_TO_FILE_STATUS`
  mapping (`matched→pending`, `unmatched|extra|out_of_scope→unmatched`, `probe_failed→failed`,
  `excluded→excluded`).
- `apply_job` uses the **job snapshot**, journals an `apply` row per file before touching the disk, sets
  `moving`/`copying`, isolates per-file exceptions, records `moved|copied|skipped|failed|cleanup_failed`,
  adds every not-moved file to exclusions, stores the remaining fingerprint, and ends `done|partial|failed`.
- `undo_job` takes `current_run_apply_actions`, skips actions with a `published|cleanup_failed|ambiguous`
  undo child, journals an `undo` row with `parent_action_id`, uses `job["source_path"]` as the undo target
  root (the original lives in the incoming tree), and ends `undone|partial|failed`. Apply rows are never
  rewritten.
- `main()`: `--once`, `--healthcheck`, `--log-level`; `--healthcheck` exits non-zero on a stale or missing
  heartbeat.

### `app/web.py`

- `create_app(cfg=None, database=None)`; there is **no module-level `app`** on purpose, so importing the
  module in tests has no side effects and Gunicorn loads `app.web:create_app()`.
- Fail closed: `auth_required` plus missing credentials → every route except `/healthz` returns 503;
  wrong or absent Basic credentials → 401 with `WWW-Authenticate`.
- CSRF: a session token is issued on any request and compared with `hmac.compare_digest` on
  POST/PUT/PATCH/DELETE; open (unauthenticated) mode does not disable it.
- Session cookies: HttpOnly, SameSite=Lax, `Secure` by default, `MAX_CONTENT_LENGTH = 64 KiB`,
  ProxyFix applied for exactly `cfg.proxy_fix` hops.
- Headers on every response: `Cache-Control: no-store, private`, `Vary: Cookie`,
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and the CSP
  `default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; base-uri 'none';
  frame-ancestors 'none'`; HSTS only on secure requests.
- `/healthz` never touches the session, so health probes cannot create a session cookie; every other
  route issues the CSRF token through `issue_csrf_token` as before.
- Routes: GET `/`, `/jobs`, `/jobs/<int:job_id>`, `/history`, `/settings`, `/healthz`; POST
  `/jobs/<int:job_id>/approve|ignore|rescan|rematch|undo`, `/files/<int:file_id>/episode`, `/settings`.
  Approve requires `ready`; undo requires `done|partial`; ignore and reset refuse busy jobs
  (`probing|applying|undoing`); rescan/rematch `requeue_job(clear_exclusions=True)`; episode edits are
  ready-only, rebuild the target from the snapshot, and run through `set_file_episode`, which turns a
  manually assigned `unmatched` file into `pending` so approve can move it. The review UI offers the edit
  form for `pending` and `unmatched` rows only, flashes a warning when another file in the job already
  holds the rendered target, and keeps `probe_failed`, `extra`, `excluded`, and `out_of_scope` rows
  uneditable, so a job that still has one of those ends in `partial`.
- Episode edits accept only 1-4 ASCII digits, so seasons and episodes are whole numbers in 0-9999. Signed
  values, Unicode digits, digit separators, and longer strings are rejected with a flash instead of
  reaching SQLite, which would raise `OverflowError` for values beyond a 64-bit INTEGER.
- `settings_save` normalises the `create_season_folders` checkbox with `_normalise_checkbox`: absent,
  empty, or known-false values become `0`, `1`/`on`/`true`/`yes` become `1`, and anything else is passed
  through so validation still rejects it. HTML forms cannot submit `0` for an unchecked box.
- `validate_settings(submitted)` requires absolute, existing media directories, valid templates, valid
  enums, finite in-range numbers, and never creates directories. Numeric settings reject `_` digit
  separators outright, because `float("1_0")` is `10`. Returns a list of messages (400 on error).
- `/healthz` reports `{status, worker, heartbeat_age}` and returns 503 when the worker heartbeat is stale.

### `app/supervisor.py`

- `build_commands(environ=None)` → `(web_command, worker_command)`: Gunicorn defaults from
  `GUNICORN_COMMAND` and `python -m app.worker`, overridable with `RENAMER_WEB_COMMAND` /
  `RENAMER_WORKER_COMMAND` (shell-split).
- `Supervisor(web_command, worker_command, shutdown_grace=30, poll_interval=1)`: `start()`, `running()`,
  `stop(sig=SIGTERM)` (graceful, then kill), `request_stop()` as the signal handler, and `run()`, which
  installs SIGTERM/SIGINT handlers, starts both children, returns `0` on a requested shutdown, and
  otherwise stops the survivor and returns the failing child's code (a surprise `0` maps to `1`).
- `open_local(url, timeout)` opens loopback URLs with an empty `ProxyHandler`, so `HTTP_PROXY` in the
  environment cannot turn a healthy service into a failed probe.
- `check_web(url=None, timeout=5, opener=None)` → `(ok, message)`, trying `http://[::1]:8080/healthz`
  and then `http://127.0.0.1:8080/healthz` so an IPv4-only namespace still passes;
  `healthcheck(cfg, settings, ...)` combines that with `worker.healthcheck`, so a healthy container means
  both the UI answered and the worker heartbeat is fresh. CLI: `--healthcheck`, `--health-url`,
  `--log-level`; the healthcheck exits 0/1.

## 5. Data model

Five tables, all created in `db.SCHEMA`:

| Table | Purpose | Notable columns |
| --- | --- | --- |
| `settings` | `key`, `value` pairs, merged over `DEFAULT_SETTINGS` | `key` primary key |
| `jobs` | one row per job root | `source_path` unique, `fingerprint`, `remaining_fingerprint`, `status`, `run`, `plan_json`, `snapshot_json`, `show/year/season/confidence`, `error`, `overrides_json`, `created_at`, `updated_at`, `applied_at` |
| `files` | plan rows for one job | `job_id`, `source_path`, `filename`, `disc`, `title_index`, `duration`, `season`, `episode`, `episode_title`, `target_path`, `status`, `message` |
| `actions` | apply/undo journal | `job_id`, `file_id`, `parent_action_id`, `operation`, `source_path`, `target_path`, `filename`, `size`, `status`, `message`, `run` |
| `exclusions` | files handled by earlier runs | unique `(job_id, source_path)` |

Indexes: `jobs(status)`, `files(job_id)`, `files(job_id, status)`, `actions(job_id)`,
`actions(operation, status)`, `actions(parent_action_id)`, `exclusions(job_id)`.

Job states: `new, probing, ready, approved, applying, done, partial, failed, ignored, undo_requested,
undoing, undone`. File states: `pending, moving, copying, moved, copied, skipped, failed, cleanup_failed,
unmatched, excluded, undone`. Action states: `interrupted, moving, copying, published, cleanup_failed,
failed, skipped, ambiguous, already_restored, undone`.

Invariants:

- A plan and its snapshot are written together, and only for the run that requested them.
- Apply and ready edits read the job snapshot, never current settings.
- `interrupted` means "nothing was published, a retry is allowed"; it is never permission to delete.
- Undo rows describe the actual operation (`source` = current renamed file, `target` = original path) and
  link to their apply row; apply history is immutable.
- Undo journals the apply `size` and refuses (status `ambiguous`, file `cleanup_failed`) to move a renamed
  file whose size no longer matches the one that was applied, so a replaced library file is never pushed
  back into the inbox.
- Exclusions plus `remaining_fingerprint` are what stop unchanged leftovers from requeueing; a finished
  undo stores the restored fingerprint, so an unchanged set of restored sources stays `undone` and only a
  changed folder requeues.
- Busy jobs accept no edits and no resets.

## 6. Settings and environment

Stored settings (defaults): `incoming_root=/incoming/tv`, `library_root=/library/tv`,
`output_mode=library`, `show_folder_template={show} ({year})`,
`season_folder_template=Season {season:02d}`,
`filename_template={show} S{season:02d}E{episode:02d} - {title}{ext}`, `settle_seconds=120`,
`stable_scans=3`, `scan_interval=30`, `probe_timeout=60`, `matcher_timeout=1800`,
`metadata_cache_ttl=86400`, `max_cost=6.0`, `on_conflict=skip`, `create_season_folders=1`.

Environment: `INCOMING_HOST_PATH`, `LIBRARY_HOST_PATH`, `STATE_HOST_PATH` (Compose inputs);
`RENAMER_UID`/`RENAMER_GID` (10001); `RENAMER_USER`/`RENAMER_PASSWORD` (required unless explicitly
disabled); `SECRET_KEY` (optional, blank → stable state-file key); `RENAMER_PROXY_FIX` (1, 0 disables);
`RENAMER_SECURE_COOKIES` (1); `RENAMER_ALLOW_UNAUTHENTICATED` (0); `OUTPUT_MODE` (fresh-database bootstrap
only — existing installs must change Settings and rematch); `TZ`; inside the container also `STATE_DIR`
(`/state`), `DB_PATH` (`<STATE_DIR>/renamer.sqlite3`), `UMASK` (`002`).

`OUTPUT_MODE` deliberately does not rewrite stored settings: snapshots are what apply honors, so changing
mode on a live install requires rematching ready jobs.

## 7. Deployment and CI

- `Dockerfile`: `FROM python:3-slim` with no `--platform` flag: buildx rejects a constant value and treats
  `$TARGETPLATFORM` as redundant, so the amd64 pin lives in Compose `platforms` and the CI `build-push`
  step. Installs `ca-certificates` + `ffmpeg` + `tini` with apt lists removed, nonroot
  UID/GID built from build args, `/app` holds only `app/` and `LICENSE`, `USER` set in the image, entrypoint
  through `tini`, default CMD is `python -m app.supervisor` (override the child commands with
  `RENAMER_WEB_COMMAND` / `RENAMER_WORKER_COMMAND`).
- `docker-entrypoint.sh`: exits 1 as root, when `STATE_DIR` is missing, or when it is not writable; applies
  `UMASK`; `exec "$@"`.
- Compose: read the three files rather than copying them into prose.
  `compose.yaml` is the default single-container stack: one service named `web` (hostname `tv-renamer-web`,
  so a proxy upstream `tv-renamer-web:8080` stays valid), media and state mounted read-write,
  healthcheck `python -m app.supervisor --healthcheck`, limits 3 CPU / 1536 MiB / 768 PIDs, `build:`
  context included so `docker compose up --build` works without an override file, and
  `ports: "${RENAMER_PORT:-8080}:8080"` for LAN access. Plain-HTTP deployments must set
  `RENAMER_SECURE_COOKIES=0` and, without a proxy, `RENAMER_PROXY_FIX=0`; the Secure cookie default
  otherwise breaks CSRF because the browser withholds the session cookie over http.
  `compose.split.yaml` keeps the two-service layout with read-only web media mounts and separate limits.
  `compose.truenas.example.yaml` is the GUI example with `/mnt/POOL` placeholders and an absolute secrets
  `env_file`. All three declare image, platform, `pull_policy: always`, explicit `user`, read-only root,
  dropped capabilities, `no-new-privileges`, tmpfs `/tmp` (128 MiB), list-form environment, and the external
  network. `OUTPUT_MODE` comes from the environment, so in-place mode needs no override file.
  Express the PID limit as `deploy.resources.limits.pids`, never as a top-level `pids_limit`: Compose v2
  normalises both into the same field and rejects the project with "can't set distinct values on
  'pids_limit' and 'deploy.resources.limits.pids'".
  A missing `env_file` is fatal to `docker compose config`, which is why the TrueNAS example is not part of
  the CI validation matrix.
- `.github/workflows/build.yml`: `test` job installs requirements, runs `compileall`, the unit suite,
  `sh -n`, `git diff --check`, and `docker compose config` for `compose.yaml`, `compose.split.yaml`, and
  `compose.yaml` with `OUTPUT_MODE=in_place`, using dummy host paths and a dummy `ENV_FILE`; `build` job builds `linux/amd64` with SBOM and `provenance: mode=max`, pushes on
  `main`/semver tags and weekly schedule, never on pull requests. Action majors verified on 2026-12-21:
  checkout v7, setup-python v7, buildx v4, login v4, metadata v6, build-push v7. Re-verify before changing.
- GHCR package `ghcr.io/erikellsinger/tv-renamer`, published as `latest` on every push to `main` and as
  `X`, `X.Y`, `X.Y.Z` on semver tags (main run `50899452586` published it for the first time). A new package
  starts private, so consumers may need `docker login ghcr.io` first. The session that wrote this cannot read
  package metadata (`Resource not accessible by integration`), so record visibility from the maintainer, not
  from a token. Changing visibility or registry credentials is deployment work that needs explicit
  authorization.

## 8. Testing

Commands (all required before a change is delivered):

```sh
python3 -m pip install -r requirements.txt
python3 -m compileall -q app tests
python3 -m unittest discover -s tests -v
sh -n docker-entrypoint.sh
git diff --check
```

Per-file coverage, so a new test goes in the right place:

| File | Covers |
| --- | --- |
| `test_config.py` | secret key stability, mode 0600, concurrent creation, explicit key, proxy/boolean/umask parsing, defaults |
| `test_naming.py` | reserved characters, missing year, season zero, template rejection, in-place layout, symlink and root escapes |
| `test_scanner.py` | ARM suffix rule, recursive fingerprints, settle time from the newest nested title, stability streaks, non-overlapping roots, ignored dirs and symlinks |
| `test_apply.py` | no overwrite, suffix allocation, root enforcement, symlink rejection, cleanup failures, real cross-device copy on `/dev/shm`, hash mismatch, idempotent undo, duplicate reconciliation |
| `test_db.py` | snapshots, stale-field clearing, conditional transitions, stale matcher completion, ready-only edits, unmatched revival, status counts, journal filename/size, legacy-schema migration, exclusions, recovery transitions, linked undo history, WAL/indexes |
| `test_matcher.py` | show parsing, season zero, path context for year and season, metadata year, season-default warning, runtime fallback, fresh/stale cache, ffprobe arguments and timeout, every plan status, coverage-aware confidence, exclusions, no-overwrite CLI apply, real CLI subprocess, in-place targets |
| `test_worker.py` | match then apply, snapshot isolation, per-file failure isolation, exclusions, leftover suppression, requeue on new titles, separate job per folder, undo history and undo guards (no requeue after undo, replaced-file refusal), matcher arguments including path context, settings clamping, heartbeat, lock |
| `test_recovery.py` | apply/undo crash windows, published/not-published/ambiguous evidence, legacy rows, idempotency, no automatic deletion |
| `test_web.py` | fail-closed auth, `/healthz`, Basic auth, CSRF (including open mode), headers, 64 KiB limit, ready-only edits, settings validation, busy-state restrictions, season zero rendering, snapshot warnings |
| `test_supervisor.py` | default and overridden child commands, child failure propagation, zero-exit mapping, stop/termination, web endpoint checks, IPv4 fallback, proxy independence, combined healthcheck, CLI healthcheck exit codes |

Test conventions that matter:

- Stdlib `unittest` only, temp directories, no network, no Docker, no real `ffprobe`. Each test module that
  needs probing writes its own fake `ffprobe` script into a temp dir, driven by a JSON duration map in
  `FAKE_FFPROBE_MAP`; `tests/test_matcher.py` additionally logs argv to `FAKE_FFPROBE_ARGS` and supports
  `"fail"`, `"slow"` (30 s), and `"slow:<seconds>"`.
- Never build a test on wall-clock racing. `test_cli_total_timeout_exit_code` used to pass a 1 ms total
  timeout and rely on startup slowness; on a fast CI runner it finished before the first deadline check and
  the run failed. It now uses `slow:2` with a 0.5 s budget, so the capped probe timeout always trips the
  deadline. Follow that pattern for any timeout test.
- CSRF helpers must issue a GET before reading `session["csrf_token"]` in a fresh test client.
- Flask tests may skip only when Flask is genuinely absent (`importlib.util.find_spec`); CI installs it.

Recorded results (2026-12-21, Python 3.12.14, Flask 3.1.3, Gunicorn 27.0.1): 261 tests, OK, no skips; the
cross-device copy test ran against `/dev/shm`; `compileall`, `sh -n`, `git diff --check`, and `pyflakes` are
clean; `gunicorn --check-config "app.web:create_app()"` loads; a loopback Gunicorn run served `/healthz`
(200), `/` (401 without credentials, 200 with) with the expected headers; `python -m app.worker
--healthcheck` exited 1 without a heartbeat and 0 with a fresh one.

The single-container path was also exercised directly: `python -m app.supervisor` started Gunicorn and
the worker, `python -m app.supervisor --healthcheck` exited 0 reporting the web endpoint and a fresh
heartbeat, `/healthz` returned 200 while `/` returned 401 without credentials and 200 with them, and
SIGTERM stopped both children.

CI has since verified what a local host could not (run `50898117596` on pull request #1): `docker compose
config` for the base, build, and in-place combinations, and a `linux/amd64` image build with SBOM and
provenance, both green with no build annotations.

The first push to `main` after the merge (run `50899452586`) also completed the GHCR login, metadata, and
push steps, so `ghcr.io/erikellsinger/tv-renamer:latest` now exists.

Still never claim, without running it: Nginx Proxy Manager and TLS, DNS/IPv6 publication, real
`ffmpeg`/`ffprobe` media parsing, or Jellyfin scans. The fake-ffprobe tests are not media-parser tests.

## 9. Making a change

1. Branch from `main` as `vibe/<slug>-<suffix>` (the session branch suffix comes from
   `git config --global vibe.branch-suffix`).
2. Keep the change focused; preserve unrelated work.
3. Update the test that owns the behavior, plus `THREAT_MODEL.md` when trust boundaries, outbound traffic,
   headers, or dependencies move.
4. Run every command in section 8; do not skip with `--no-verify` or by disabling hooks.
5. Open a draft pull request with a Summary and the actual Verification output. There is no PR template in
   this repository; do not invent one.
6. After merge, watch CI: the `test` job must be green before trusting the image build.

## 10. Known gaps and risks

- No application rate limiting, no account system, no malware scanning, single tenant. Relies on the proxy
  IP allowlist and host limits. Documented in `THREAT_MODEL.md` and `SECURITY.md`.
- A compromised `web` process can edit SQLite and ask the worker to execute approved moves; there is no
  per-process authorization boundary in SQLite.
- FFmpeg/ffprobe parse untrusted media in native code. Timeouts and limits address availability only. The
  Debian package version inside a built image has not been verified against the 2026 FFmpeg advisories.
- No automated handling of `cleanup_failed`/`ambiguous` rows: they are intentionally manual.
- Compose interpolation, the amd64 image build, and GHCR publication are verified by CI; dual-stack
  publication, Jellyfin pickup, and any real-media run remain unverified.
- Package visibility is unknown to this session (package API is refused), so the pull instructions stay
  conditional in `README.md`.
- Single-container mode gives the web process write access to media; that is a deliberate trade for a
  LAN-only deployment. Use `compose.split.yaml` when the boundary matters.
- In-place mode is validated only by `docker compose config`; nobody has run it against real media yet.
- Time-based behavior (settle windows, heartbeats) is unit-tested with injected `now`; no soak test exists.

## 11. Handover checklist

- [ ] `main` CI green (test job, then build job).
- [ ] 261 tests pass locally with the commands in section 8.
- [ ] `agents.md`, `README.md`, `SECURITY.md`, `THREAT_MODEL.md` still describe the code.
- [ ] Secrets remain outside the repository: no `.env`, no `secret_key`, no `*.sqlite3`, no state files.
- [ ] Advisories rechecked (Flask, Gunicorn, FFmpeg, base image, action majors) before publishing an image.
- [ ] Backups of incoming media, library, and state exist independently.
