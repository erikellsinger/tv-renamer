"""Duration and chapter matching of ARM title files to TV episodes.

The module is both a worker subprocess (``python -m app.matcher``) and a
standalone CLI. It probes media with ffprobe, reads TVMaze or local metadata,
solves the assignment with a Hungarian solver and, for discs with an explicit
layout, dynamic programming over contiguous episode runs, and writes a
reviewable JSON plan. Every discovered title stays in the plan.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import apply as apply_module
from . import naming, scanner

USER_AGENT = "tv-renamer/1.0 (+https://tv-renamer.ellsinger.me; metadata matching)"

TVMAZE_TIMEOUT = 25.0
TVMAZE_SEARCH_URL = "https://api.tvmaze.com/singlesearch/shows?q={query}&embed=episodes"

DEFAULT_PROBE_TIMEOUT = 60
DEFAULT_MAX_COST = 6.0
DEFAULT_CACHE_TTL = 86400

CHAPTER_BONUS = 0.5
DISC_GAP_COST = 1.5

STATUS_MATCHED = "matched"
STATUS_UNMATCHED = "unmatched"
STATUS_EXTRA = "extra"
STATUS_PROBE_FAILED = "probe_failed"
STATUS_EXCLUDED = "excluded"
STATUS_OUT_OF_SCOPE = "out_of_scope"

STATUSES = (
    STATUS_MATCHED,
    STATUS_UNMATCHED,
    STATUS_EXTRA,
    STATUS_PROBE_FAILED,
    STATUS_EXCLUDED,
    STATUS_OUT_OF_SCOPE,
)

MARGIN_REFERENCE = 1.0

HIGH_CONFIDENCE = 0.80
MEDIUM_CONFIDENCE = 0.55

BIG_COST = 1e6

TITLE_EXTENSIONS = (".mkv", ".mp4", ".m4v", ".ts")

YEAR_PATTERN = re.compile(r"(?:^|[\s._(\[-])((?:19|20)\d{2})(?=$|[\s._)\]-])")
TITLE_INDEX_PATTERN = re.compile(r"_t(\d{1,3})(?=\.(?:mkv|mp4|m4v|ts)$)", re.IGNORECASE)
SEASON_PATTERNS = (
    re.compile(r"(?:^|[\s._-]+)s(\d{1,2})(?:e\d{1,3})?(?=$|[\s._-])", re.IGNORECASE),
    re.compile(r"(?:^|[\s._-]+)season[\s._-]*(\d{1,2})(?=$|[\s._-])", re.IGNORECASE),
)
DISC_PATTERN = re.compile(r"(?:^|[\s._-]+)(?:disc|d)[\s._-]*(\d{1,2})(?=$|[\s._-])", re.IGNORECASE)
SEASON_SUFFIX = re.compile(
    r"(?:^|[\s._-]+)(?:s\d{1,2}(?:e\d{1,3})?|season[\s._-]*\d{1,2})$", re.IGNORECASE
)
YEAR_SUFFIX = re.compile(r"(?:^|[\s._-]+)\(?(?:19|20)\d{2}\)?$")
DISC_SUFFIX = re.compile(r"(?:^|[\s._-]+)(?:disc|d)[\s._-]*\d{1,2}$", re.IGNORECASE)
EDGE_SEPARATORS = re.compile(r"^[\s._\-]+|[\s._\-]+$")


class MatchError(RuntimeError):
    """Raised when a plan cannot be produced at all."""


class MatcherTimeout(MatchError):
    """Raised when the matcher exceeds its total timeout."""


@dataclass
class ProbeResult:
    path: str
    ok: bool
    duration: float = 0.0
    chapters: int = 0
    size: int = 0
    error: str = ""

    @property
    def minutes(self):
        return self.duration / 60.0


@dataclass
class Episode:
    number: int
    title: str = ""
    runtime: float | None = None
    season: int | None = None


@dataclass
class Metadata:
    show: str
    season: int | None
    episodes: list
    discs: dict = field(default_factory=dict)
    show_runtime: float | None = None
    source: str = "none"
    year: int | None = None


class Deadline:
    def __init__(self, seconds):
        self.seconds = float(seconds or 0)
        self.started = time.monotonic()

    @property
    def active(self):
        return self.seconds > 0

    def elapsed(self):
        return time.monotonic() - self.started

    def remaining(self):
        if not self.active:
            return None
        return max(0.0, self.seconds - self.elapsed())

    def check(self, label="matcher"):
        if not self.active:
            return
        if self.elapsed() > self.seconds:
            raise MatcherTimeout(f"{label} exceeded {self.seconds:g}s total timeout")


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- probing --------------------------------------------------------------


def probe_file(path, probe_bin="ffprobe", timeout=DEFAULT_PROBE_TIMEOUT):
    """Probe one file with a hard timeout and local protocols only."""

    command = [
        probe_bin,
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        "-print_format",
        "json",
        str(path),
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return ProbeResult(str(path), False, error=f"cannot start ffprobe: {exc}")

    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        stdout, stderr = b"", b""
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return ProbeResult(
            str(path),
            False,
            error=f"ffprobe timed out after {timeout:g}s",
        )

    if process.returncode != 0:
        detail = (stderr or b"").decode("utf-8", "replace").strip()[:400]
        return ProbeResult(str(path), False, error=f"ffprobe exited {process.returncode}: {detail}")

    try:
        payload = json.loads((stdout or b"").decode("utf-8", "replace"))
    except ValueError as exc:
        return ProbeResult(str(path), False, error=f"unreadable ffprobe output: {exc}")

    duration = _duration_seconds(payload)
    size = _size_bytes(payload, path)
    chapters = len(payload.get("chapters") or [])
    if duration <= 0:
        return ProbeResult(str(path), False, duration=duration, chapters=chapters, size=size, error="zero duration")
    return ProbeResult(str(path), True, duration=duration, chapters=chapters, size=size)


def _kill_group(process):
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.kill()
        except OSError:
            pass


def _duration_seconds(payload):
    candidates = [((payload.get("format") or {}).get("duration"))]
    for stream in payload.get("streams") or []:
        candidates.append(stream.get("duration"))
    for candidate in candidates:
        try:
            value = float(candidate)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            return value
    return 0.0


def _size_bytes(payload, path):
    try:
        return int((payload.get("format") or {}).get("size"))
    except (TypeError, ValueError):
        try:
            return Path(path).stat().st_size
        except OSError:
            return 0


# -- show name parsing ----------------------------------------------------


def _strip_suffixes(text):
    name = text
    for _ in range(8):
        before = name
        name = re.sub(r"_t\d{1,3}$", "", name, flags=re.IGNORECASE)
        name = SEASON_SUFFIX.sub("", name)
        name = YEAR_SUFFIX.sub("", name)
        name = DISC_SUFFIX.sub("", name)
        name = EDGE_SEPARATORS.sub("", name)
        if name == before:
            break
    return name


def guess_show_name(media_name, parents=()):
    """Guess a show name from a filename, then from its parent folders."""

    stem = Path(media_name).stem
    for candidate in (stem, *reversed(tuple(parents))):
        cleaned = _strip_suffixes(candidate)
        cleaned = re.sub(r"[._]+", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned and not re.fullmatch(r"\d+", cleaned):
            return cleaned
    return ""


def parse_show_info(media_name, parents=()):
    """Parse season, disc, title index, year, and the guessed show name."""

    stem = Path(media_name).stem
    joined = " ".join([stem, *parents])
    title_match = TITLE_INDEX_PATTERN.search(media_name)
    season = None
    for pattern in SEASON_PATTERNS:
        match = pattern.search(stem)
        if match:
            season = int(match.group(1))
            break
    if season is None:
        for parent in reversed(tuple(parents)):
            for pattern in SEASON_PATTERNS:
                match = pattern.search(parent)
                if match:
                    season = int(match.group(1))
                    break
            if season is not None:
                break
    disc = None
    for parent in reversed(tuple(parents)):
        match = DISC_PATTERN.search(parent)
        if match:
            disc = int(match.group(1))
            break
    if disc is None:
        match = DISC_PATTERN.search(stem)
        if match:
            disc = int(match.group(1))
    year = None
    for source in (stem, *reversed(tuple(parents))):
        match = YEAR_PATTERN.search(source)
        if match:
            year = int(match.group(1))
            break
    return {
        "show": guess_show_name(media_name, parents),
        "series": guess_show_name(media_name, parents),
        "year": year,
        "season": season,
        "disc": disc,
        "title_index": int(title_match.group(1)) if title_match else None,
        "haystack": joined,
    }


# -- metadata -------------------------------------------------------------


def load_local_metadata(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MatchError(f"cannot read metadata {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise MatchError("metadata must be a JSON object")
    seed_time = payload.get("seed_time")
    if seed_time is not None:
        payload["seed_time"] = _finite_or_raise(seed_time, "seed_time", None)
    return payload


def _finite_or_raise(value, label, default=None):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        raise MatchError(f"{label} must be finite")
    return number


def metadata_from_payload(payload, fallback_season, source):
    """Convert local or TVMaze metadata into :class:`Episode` objects."""

    show = str(payload.get("show") or payload.get("name") or "")
    if "season" in payload and payload.get("season") is not None:
        season = int(payload["season"])
    elif fallback_season is not None:
        season = int(fallback_season)
    else:
        season = None
    raw_episodes = payload.get("episodes") or []
    if isinstance(raw_episodes, dict):
        raw_episodes = list(raw_episodes.values())
    episodes = []
    for raw in raw_episodes:
        if not isinstance(raw, dict):
            continue
        try:
            number = int(raw.get("number"))
        except (TypeError, ValueError):
            continue
        runtime = raw.get("runtime")
        try:
            runtime_value = None if runtime is None else float(runtime)
        except (TypeError, ValueError):
            runtime_value = None
        if runtime_value is not None and (not math.isfinite(runtime_value) or runtime_value <= 0):
            runtime_value = None
        episodes.append(
            Episode(
                number=number,
                title=str(raw.get("title") or raw.get("name") or ""),
                runtime=runtime_value,
                season=int(raw["season"]) if raw.get("season") is not None else season,
            )
        )
    episodes.sort(key=lambda episode: episode.number)
    discs = {}
    for key, value in (payload.get("discs") or {}).items():
        try:
            discs[str(int(key))] = [int(number) for number in value]
        except (TypeError, ValueError):
            continue
    show_runtime = None
    if payload.get("runtime") is not None:
        show_runtime = _finite_or_raise(payload.get("runtime"), "runtime", None)
    return Metadata(
        show=show,
        season=season,
        episodes=episodes,
        discs=discs,
        show_runtime=show_runtime,
        source=source,
        year=metadata_year(payload),
    )


def metadata_year(payload):
    """Return the show year from an explicit ``year`` or TVMaze's ``premiered`` date."""

    raw = payload.get("year")
    if raw is not None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = None
        if value is not None and 1900 <= value <= 2999:
            return value
    premiered = payload.get("premiered")
    if isinstance(premiered, str):
        match = YEAR_PATTERN.search(premiered)
        if match:
            return int(match.group(1))
    return None


def season_episodes(metadata, season):
    if season is None:
        return list(metadata.episodes)
    selected = [episode for episode in metadata.episodes if episode.season is None or episode.season == season]
    if not selected:
        selected = list(metadata.episodes)
    return selected


def fill_missing_runtimes(metadata, episodes, warnings):
    known = [episode.runtime for episode in episodes if episode.runtime]
    fallback = metadata.show_runtime
    if fallback is None and known:
        ordered = sorted(known)
        middle = len(ordered) // 2
        fallback = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    missing = [episode for episode in episodes if not episode.runtime]
    if not missing:
        return episodes, fallback
    if fallback is None:
        warnings.append(
            "no episode runtimes and no show runtime available; duration matching will be unreliable"
        )
        return episodes, None
    origin = "show runtime" if metadata.show_runtime is not None else "median runtime"
    for episode in missing:
        episode.runtime = float(fallback)
    warnings.append(
        "missing runtimes for episode(s) "
        + ", ".join(str(episode.number) for episode in missing)
        + f"; used {origin} of {fallback:g} minutes"
    )
    return episodes, fallback


# -- TVMaze ---------------------------------------------------------------


def _http_get_json(url, timeout=TVMAZE_TIMEOUT):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed HTTPS host
        payload = json.loads(response.read().decode("utf-8", "replace"))
    return payload


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "show"


def cache_path_for(cache_dir, show):
    return Path(cache_dir) / "tvmaze" / f"{_slug(show)}.json"


def read_cache(cache_path):
    try:
        payload = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or "payload" not in payload:
        return None
    return payload


def write_cache(cache_path, show, payload, now=None):
    cache_path = Path(cache_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    document = {"show": show, "fetched_at": time.time() if now is None else now, "payload": payload}
    fd, tmp_name = tempfile.mkstemp(prefix=".tvmaze-", dir=str(cache_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, cache_path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def normalize_tvmaze_payload(payload):
    """Copy ``_embedded.episodes`` to ``episodes`` like the live API returns."""

    if not isinstance(payload, dict) or payload.get("episodes"):
        return payload
    embedded = payload.get("_embedded")
    if isinstance(embedded, dict) and embedded.get("episodes"):
        payload = dict(payload)
        payload["episodes"] = embedded["episodes"]
    return payload


def fetch_tvmaze(show, cache_dir, ttl=DEFAULT_CACHE_TTL, timeout=TVMAZE_TIMEOUT, http_get=None, now=None):
    """Return ``(payload, source, warnings)`` from TVMaze with an on-disk cache."""

    http_get = http_get or _http_get_json
    cache_file = cache_path_for(cache_dir, show)
    cached = read_cache(cache_file)
    current = time.time() if now is None else now
    warnings = []
    if cached is not None:
        age = current - float(cached.get("fetched_at") or 0)
        if 0 <= age <= float(ttl):
            return cached["payload"], "cache", warnings

    url = TVMAZE_SEARCH_URL.format(query=urllib.parse.quote(show, safe=""))
    try:
        payload = http_get(url, timeout)
        payload = normalize_tvmaze_payload(payload)
        if not isinstance(payload, dict) or not payload.get("episodes"):
            raise MatchError("TVMaze response has no episodes")
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError, MatchError, TimeoutError) as exc:
        if cached is not None:
            warnings.append(f"TVMaze unavailable ({exc}); using stale cache from {cached.get('show', show)}")
            return cached["payload"], "stale-cache", warnings
        raise MatchError(f"TVMaze unavailable and no cache for {show!r}: {exc}") from exc

    try:
        write_cache(cache_file, show, payload, now=current)
    except OSError as exc:
        warnings.append(f"could not write metadata cache: {exc}")
    return payload, "tvmaze", warnings


def tvmaze_payload_to_metadata(payload, season, show_name):
    payload = normalize_tvmaze_payload(payload)
    episodes = []
    for raw in payload.get("episodes") or []:
        if not isinstance(raw, dict):
            continue
        episodes.append(
            {
                "number": raw.get("number"),
                "season": raw.get("season"),
                "title": raw.get("name"),
                "runtime": raw.get("runtime"),
            }
        )
    return {
        "show": payload.get("name") or show_name,
        "season": season,
        "episodes": episodes,
        "runtime": payload.get("averageRuntime") or payload.get("runtime"),
        "year": metadata_year(payload),
    }


# -- assignment -----------------------------------------------------------


def duration_cost(duration_minutes, runtime_minutes, chapters=0):
    difference = abs(float(duration_minutes) - float(runtime_minutes))
    bonus = CHAPTER_BONUS if chapters else 0.0
    return max(0.0, difference - bonus)


def hungarian(cost):
    """Minimum-cost assignment (``(row, column)`` pairs) for a cost matrix."""

    rows = len(cost)
    if rows == 0:
        return []
    columns = len(cost[0])
    if columns == 0:
        return []
    size = max(rows, columns)
    matrix = [[BIG_COST] * (size + 1) for _ in range(size + 1)]
    for i in range(size):
        for j in range(size):
            if i < rows and j < columns:
                matrix[i + 1][j + 1] = float(cost[i][j])
    u = [0.0] * (size + 1)
    v = [0.0] * (size + 1)
    p = [0] * (size + 1)
    way = [0] * (size + 1)
    for i in range(1, size + 1):
        p[0] = i
        j0 = 0
        minv = [float("inf")] * (size + 1)
        used = [False] * (size + 2)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = float("inf")
            j1 = 0
            for j in range(1, size + 1):
                if used[j]:
                    continue
                current = matrix[i0][j] - u[i0] - v[j]
                if current < minv[j]:
                    minv[j] = current
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(size + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    result = []
    for j in range(1, size + 1):
        if p[j] == 0:
            continue
        row = p[j] - 1
        column = j - 1
        if row < rows and column < columns:
            result.append((row, column))
    return result


def dp_assign(durations, chapters, episodes, max_cost):
    """Contiguous dynamic-programming assignment for one disc layout.

    Returns ``(assignments, gaps, unmatched_rows)`` where ``assignments`` maps
    row index to episode index.
    """

    rows = len(durations)
    columns = len(episodes)
    infinity = float("inf")
    best = [[infinity] * (columns + 1) for _ in range(rows + 1)]
    choice = [[None] * (columns + 1) for _ in range(rows + 1)]
    best[0][0] = 0.0
    for i in range(rows + 1):
        for j in range(columns + 1):
            current = best[i][j]
            if current == infinity:
                continue
            candidates = []
            if i < rows:
                candidates.append((i + 1, j, max_cost, "skip"))
            if j < columns:
                candidates.append((i, j + 1, DISC_GAP_COST, "gap"))
            if i < rows and j < columns:
                cost = duration_cost(durations[i], episodes[j].runtime, chapters[i])
                if cost <= max_cost:
                    candidates.append((i + 1, j + 1, cost, "match"))
            for next_i, next_j, cost, label in candidates:
                if current + cost < best[next_i][next_j]:
                    best[next_i][next_j] = current + cost
                    choice[next_i][next_j] = label

    target_i, target_j = rows, columns
    if best[target_i][target_j] == infinity:
        for j in range(columns, -1, -1):
            if best[rows][j] != infinity:
                target_j = j
                break
    assignments = {}
    gaps = []
    matched_rows = set()
    i, j = target_i, target_j
    while i > 0 or j > 0:
        label = choice[i][j]
        if label is None:
            break
        if label == "match":
            assignments[i - 1] = j - 1
            matched_rows.add(i - 1)
            i -= 1
            j -= 1
        elif label == "gap":
            gaps.append(j - 1)
            j -= 1
        elif label == "skip":
            i -= 1
        else:
            break
    unmatched = [row for row in range(rows) if row not in matched_rows]
    return assignments, gaps, unmatched


def improve_assignment(matrix, pairs):
    """Break ties toward cheaper rows with a 2-opt pass over the assignment."""

    pairs = list(pairs)
    improved = True
    while improved:
        improved = False
        for first in range(len(pairs)):
            for second in range(first + 1, len(pairs)):
                row_a, column_a = pairs[first]
                row_b, column_b = pairs[second]
                current = matrix[row_a][column_a] + matrix[row_b][column_b]
                swapped = matrix[row_a][column_b] + matrix[row_b][column_a]
                if swapped < current - 1e-9:
                    pairs[first] = (row_a, column_b)
                    pairs[second] = (row_b, column_a)
                    improved = True
    return pairs


def margin_for(cost_row, chosen):
    others = [cost for index, cost in enumerate(cost_row) if index != chosen]
    if not others:
        return 1.0
    second = min(others)
    return max(0.0, second - cost_row[chosen])


# -- plan -----------------------------------------------------------------


def _iter_media(root, arm_only):
    root_path = Path(root)
    for current, dirnames, filenames in os.walk(root_path, topdown=True, followlinks=False):
        current_path = Path(current)
        kept = []
        for name in sorted(dirnames):
            if scanner.is_ignored_directory(name):
                continue
            if (current_path / name).is_symlink():
                continue
            kept.append(name)
        dirnames[:] = kept
        relative_parents = ()
        try:
            relative_parents = current_path.relative_to(root_path).parts
        except ValueError:
            relative_parents = ()
        for name in sorted(filenames):
            path = current_path / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
            except OSError:
                continue
            if arm_only:
                if not scanner.is_arm_title(name):
                    continue
            elif Path(name).suffix.lower() not in TITLE_EXTENSIONS:
                continue
            yield path, relative_parents


def _resolve_show_name(entries, override):
    if override:
        return override, ""
    guessed = ""
    for entry in entries:
        if entry["show"]:
            guessed = entry["show"]
            break
    warning = ""
    if not guessed:
        warning = "could not guess the show name; pass --show or local metadata"
    return guessed, warning


def build_plan(options):
    """Probe, match, and return a plan dictionary."""

    deadline = Deadline(options.get("total_timeout") or 0)
    input_root = Path(options["input"])
    if not input_root.is_dir():
        raise MatchError(f"input directory does not exist: {input_root}")
    arm_only = bool(options.get("arm_only"))
    exclusions = {str(Path(path).resolve()) for path in options.get("exclude_files") or []}
    warnings = []
    probe_timeout = int(options.get("probe_timeout") or DEFAULT_PROBE_TIMEOUT)
    max_cost = float(options.get("max_cost") or DEFAULT_MAX_COST)
    probe_bin = options.get("probe_bin") or "ffprobe"

    discovered = list(_iter_media(input_root, arm_only))
    if not discovered:
        warnings.append(f"no title files found under {input_root}")

    context = tuple(str(part) for part in options.get("path_context") or () if str(part))
    chain = (*context, input_root.name)
    entries = []
    for path, parents in discovered:
        info = parse_show_info(path.name, (*chain, *parents))
        entries.append(
            {
                "source": str(path),
                "filename": path.name,
                "show": info["show"],
                "year": info["year"],
                "season": info["season"],
                "disc": info["disc"],
                "title_index": info["title_index"],
                "ext": path.suffix,
                "chapters": 0,
                "duration": 0.0,
                "status": STATUS_UNMATCHED,
                "message": "",
                "cost": None,
                "episode": None,
                "episode_title": None,
                "target": None,
            }
        )

    show_name, show_warning = _resolve_show_name(entries, options.get("show"))
    if show_warning:
        warnings.append(show_warning)

    metadata_source = "none"
    metadata = Metadata(show=show_name, season=options.get("season"), episodes=[], source="none")
    if options.get("metadata"):
        payload = load_local_metadata(options["metadata"])
        metadata = metadata_from_payload(payload, options.get("season"), "local")
        metadata_source = "local"
        if not show_name:
            show_name = metadata.show
    elif show_name:
        try:
            payload, source, fetch_warnings = fetch_tvmaze(
                show_name,
                options.get("cache_dir") or "/state/metadata-cache",
                ttl=float(options.get("cache_ttl") or DEFAULT_CACHE_TTL),
                http_get=options.get("http_get"),
            )
            warnings.extend(fetch_warnings)
            metadata = metadata_from_payload(
                tvmaze_payload_to_metadata(payload, options.get("season"), show_name),
                options.get("season"),
                source,
            )
            metadata_source = source
            show_name = metadata.show or show_name
        except MatchError as exc:
            warnings.append(str(exc))
    else:
        warnings.append("no metadata source available; every title will be unmatched")

    season = metadata.season if metadata.season is not None else options.get("season")
    if season is None and entries:
        for entry in entries:
            if entry["season"] is not None:
                season = entry["season"]
                break
    if season is None and metadata.episodes:
        declared = {episode.season for episode in metadata.episodes if episode.season is not None}
        if len(declared) == 1:
            season = declared.pop()
    if season is None:
        season = 1
        warnings.append(
            "no season in the metadata or the input path; planning season 1 (pass --season or keep a "
            "season folder in the path)"
        )
    if metadata.season is not None and options.get("season") is not None and int(metadata.season) != int(
        options["season"]
    ):
        warnings.append(
            f"metadata declares season {metadata.season}; the requested season {options['season']} is ignored"
        )

    episodes = season_episodes(metadata, season)
    episodes, _fallback_runtime = fill_missing_runtimes(metadata, episodes, warnings)

    year = options.get("year")
    if year is None:
        year = metadata.year
    if year is None:
        for entry in entries:
            if entry["year"] is not None:
                year = entry["year"]
                break

    for entry in entries:
        resolved = str(Path(entry["source"]).resolve())
        if resolved in exclusions:
            entry["status"] = STATUS_EXCLUDED
            entry["message"] = "excluded by --exclude-file"
            continue
        if entry["season"] is not None and int(entry["season"]) != int(season):
            entry["status"] = STATUS_OUT_OF_SCOPE
            entry["message"] = f"season {entry['season']} is out of scope for season {season}"
            continue
        deadline.check("probing")
        budget = deadline.remaining()
        timeout = math.ceil(budget) if budget is not None else probe_timeout
        probe = probe_file(entry["source"], probe_bin=probe_bin, timeout=max(1, min(probe_timeout, timeout)))
        deadline.check("probing")
        entry["duration"] = probe.duration
        entry["chapters"] = probe.chapters
        if not probe.ok:
            entry["status"] = STATUS_PROBE_FAILED
            entry["message"] = probe.error or "probe failed"
            continue
        entry["status"] = STATUS_UNMATCHED
        entry["message"] = ""

    candidates = [
        entry
        for entry in entries
        if entry["status"] == STATUS_UNMATCHED and entry["duration"] > 0 and episodes
    ]

    percent_gaps = []
    assigned_episode_numbers = set()
    if metadata.discs and any(entry["disc"] is not None for entry in candidates):
        by_disc = {}
        for entry in candidates:
            layout = metadata.discs.get(str(entry["disc"])) if entry["disc"] is not None else None
            if layout:
                by_disc.setdefault(entry["disc"], []).append(entry)
        for disc in sorted(by_disc):
            layout = metadata.discs[str(disc)]
            disc_episodes = [episode for episode in episodes if episode.number in layout]
            disc_episodes.sort(key=lambda episode: layout.index(episode.number))
            rows = sorted(by_disc[disc], key=lambda item: (item["title_index"] or 0, item["filename"]))
            assignments, gaps, unmatched_rows = dp_assign(
                [row["duration"] / 60.0 for row in rows],
                [row["chapters"] for row in rows],
                disc_episodes,
                max_cost,
            )
            for row_index, episode_index in assignments.items():
                entry = rows[row_index]
                episode = disc_episodes[episode_index]
                entry["status"] = STATUS_MATCHED
                entry["episode"] = episode.number
                entry["episode_title"] = episode.title
                entry["cost"] = round(
                    duration_cost(entry["duration"] / 60.0, episode.runtime, entry["chapters"]), 3
                )
                entry["margin"] = 1.0
                assigned_episode_numbers.add(episode.number)
            for gap_index in gaps:
                percent_gaps.append(disc_episodes[gap_index].number)
                warnings.append(
                    f"explicit disc {disc} layout leaves episode {disc_episodes[gap_index].number} unassigned"
                )
            for row_index in unmatched_rows:
                rows[row_index]["status"] = STATUS_UNMATCHED
                rows[row_index]["message"] = "no episode within the disc layout fits this duration"
            for entry in rows:
                entry["handled"] = True

    remaining_entries = [
        entry
        for entry in candidates
        if not entry.get("handled") and entry["status"] == STATUS_UNMATCHED and entry["duration"] > 0
    ]
    remaining_episodes = [
        episode for episode in episodes if episode.number not in assigned_episode_numbers
    ]
    if remaining_entries and remaining_episodes:
        matrix = [
            [
                duration_cost(entry["duration"] / 60.0, episode.runtime, entry["chapters"])
                for episode in remaining_episodes
            ]
            for entry in remaining_entries
        ]
        for row_index, column_index in improve_assignment(matrix, hungarian(matrix)):
            entry = remaining_entries[row_index]
            episode = remaining_episodes[column_index]
            cost = matrix[row_index][column_index]
            if cost > max_cost:
                entry["status"] = STATUS_UNMATCHED
                entry["message"] = f"best duration difference {cost:.1f} min exceeds max cost {max_cost:g}"
                entry["cost"] = round(cost, 3)
                continue
            margin = margin_for(matrix[row_index], column_index)
            entry["status"] = STATUS_MATCHED
            entry["episode"] = episode.number
            entry["episode_title"] = episode.title
            entry["cost"] = round(cost, 3)
            entry["margin"] = round(margin, 3)
            assigned_episode_numbers.add(episode.number)

    for entry in entries:
        if entry["status"] == STATUS_MATCHED:
            continue
        if entry["status"] == STATUS_UNMATCHED and not entry.get("message"):
            entry["message"] = "no episode left for this title"

    feature_statuses = (STATUS_MATCHED, STATUS_UNMATCHED)
    matched_count = sum(1 for entry in entries if entry["status"] == STATUS_MATCHED)
    feature_entries = [entry for entry in entries if entry["status"] in feature_statuses]
    extras = [entry for entry in feature_entries if entry["status"] == STATUS_UNMATCHED]
    for entry in extras:
        entry["status"] = STATUS_EXTRA
        if not entry["message"]:
            entry["message"] = "no free episode for this feature title"
    for entry in entries:
        entry.pop("handled", None)

    unmatched_episode_numbers = [
        episode.number for episode in episodes if episode.number not in assigned_episode_numbers
    ]

    entries.sort(key=lambda entry: (entry["disc"] or 0, entry["title_index"] or 0, entry["filename"]))

    settings = {
        "output_mode": options.get("output_mode") or "library",
        "library_root": options.get("library_root") or "/library/tv",
        "show_folder_template": options.get("show_folder_template") or "{show} ({year})",
        "season_folder_template": options.get("season_folder_template") or "Season {season:02d}",
        "filename_template": options.get("filename_template")
        or "{show} S{season:02d}E{episode:02d} - {title}{ext}",
        "create_season_folders": options.get("create_season_folders", "1"),
    }
    for entry in entries:
        if entry["status"] != STATUS_MATCHED:
            continue
        try:
            target = naming.build_target(
                settings,
                {
                    "source": entry["source"],
                    "show": show_name,
                    "year": year,
                    "season": season,
                    "episode": entry["episode"],
                    "episode_title": entry["episode_title"],
                    "ext": entry["ext"],
                },
            )
        except naming.NamingError as exc:
            entry["status"] = STATUS_UNMATCHED
            entry["message"] = f"cannot build target: {exc}"
            continue
        if settings["output_mode"] == "library":
            try:
                naming.resolve_target(settings["library_root"], target)
            except naming.NamingError as exc:
                entry["status"] = STATUS_UNMATCHED
                entry["message"] = str(exc)
                continue
        entry["target"] = str(target)

    for entry in entries:
        if entry["status"] == STATUS_PROBE_FAILED:
            warnings.append(f"probe failed for {entry['filename']}: {entry['message']}")
        elif entry["status"] == STATUS_OUT_OF_SCOPE:
            warnings.append(f"{entry['filename']}: {entry['message']}")
        elif entry["status"] == STATUS_EXCLUDED:
            warnings.append(f"{entry['filename']}: {entry['message']}")
        elif entry["status"] == STATUS_EXTRA:
            warnings.append(f"{entry['filename']}: {entry['message']}")

    confidence, level = confidence_score(entries, episodes, percent_gaps, unmatched_episode_numbers, warnings, max_cost)

    plan = {
        "version": 1,
        "show": show_name,
        "year": year,
        "season": int(season),
        "episodes": [
            {"number": episode.number, "title": episode.title, "runtime": episode.runtime}
            for episode in episodes
        ],
        "entries": entries,
        "metadata_source": metadata_source,
        "confidence": confidence,
        "confidence_level": level,
        "warnings": warnings,
        "unassigned_episodes": unmatched_episode_numbers,
        "gaps": percent_gaps,
        "output_mode": settings["output_mode"],
        "on_conflict": options.get("on_conflict") or "skip",
        "max_cost": max_cost,
        "created_at": utcnow(),
        "matched": matched_count,
        "total_titles": len(entries),
    }
    _assert_finite(plan)
    return plan


def confidence_score(entries, episodes, gaps, unmatched_episodes, warnings, max_cost):
    matched = [entry for entry in entries if entry["status"] == STATUS_MATCHED]
    probe_failed = [entry for entry in entries if entry["status"] == STATUS_PROBE_FAILED]
    extras = [entry for entry in entries if entry["status"] == STATUS_EXTRA]
    expected = max(len(episodes), 1)
    coverage = len({entry["episode"] for entry in matched if entry["episode"] is not None}) / expected
    costs = [entry["cost"] for entry in matched if entry.get("cost") is not None]
    cost_ratio = (sum(costs) / len(costs) / max_cost) if costs and max_cost else 1.0
    margins = [entry.get("margin", 1.0) for entry in matched]
    margin_ratio = min(1.0, (sum(margins) / len(margins)) / MARGIN_REFERENCE) if margins else 0.0

    score = 0.55 * coverage + 0.25 * max(0.0, 1.0 - min(1.0, cost_ratio)) + 0.20 * min(1.0, margin_ratio)
    score -= 0.10 * len(probe_failed)
    score -= 0.10 * len(extras)
    score -= 0.05 * len(gaps)
    score -= 0.02 * len(unmatched_episodes)
    score -= 0.01 * len(warnings)
    score = max(0.0, min(1.0, score))

    high = (
        score >= HIGH_CONFIDENCE
        and not probe_failed
        and not extras
        and not gaps
        and not unmatched_episodes
        and cost_ratio <= 0.5
        and (margin_ratio >= 0.25 or not margins)
        and bool(matched)
    )
    if high:
        return round(score, 3), "high"
    if score >= MEDIUM_CONFIDENCE:
        return round(score, 3), "medium"
    return round(score, 3), "low"


def _assert_finite(value, path="plan"):
    if isinstance(value, float):
        if not math.isfinite(value):
            raise MatchError(f"non-finite number in {path}")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_finite(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _assert_finite(item, f"{path}[{index}]")


def write_plan(plan, output):
    _assert_finite(plan)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".plan-", dir=str(output.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(plan, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, output)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    return output


def apply_plan(plan, options):
    """Standalone ``--apply`` using the shared no-overwrite mover."""

    on_conflict = options.get("on_conflict") or "skip"
    source_root = str(options.get("input") or "")
    target_root = None
    if (options.get("output_mode") or plan.get("output_mode")) == "library":
        target_root = options.get("library_root") or "/library/tv"
    results = []
    for entry in plan["entries"]:
        if entry["status"] != STATUS_MATCHED or not entry.get("target"):
            continue
        result = apply_module.move_file(
            entry["source"],
            entry["target"],
            source_root=source_root or None,
            target_root=target_root,
            on_conflict=on_conflict,
        )
        entry["apply_status"] = result.status
        if result.status == apply_module.PUBLISHED:
            entry["target"] = result.target
        elif result.status in (apply_module.CLEANUP_FAILED, apply_module.FAILED):
            entry["message"] = result.message
        results.append((entry["source"], entry["target"], result.status))
    return results


def build_parser():
    parser = argparse.ArgumentParser(prog="tv-renamer-matcher", description="Match ARM titles to TV episodes")
    parser.add_argument("--input", required=True, help="directory containing title files")
    parser.add_argument("--output", required=True, help="plan JSON output path")
    parser.add_argument("--show", default=None, help="show name override")
    parser.add_argument("--year", type=int, default=None, help="show year override")
    parser.add_argument("--season", type=int, default=None, help="season number override")
    parser.add_argument("--metadata", default=None, help="local metadata JSON file")
    parser.add_argument("--exclude-file", action="append", default=[], help="title file to exclude (repeatable)")
    parser.add_argument(
        "--path-context",
        action="append",
        default=None,
        help="folder name above --input, outermost first, used for show/year/season parsing (repeatable)",
    )
    parser.add_argument("--arm-only", action="store_true", help="only consider ARM title files")
    parser.add_argument("--output-mode", choices=("library", "in_place"), default="library")
    parser.add_argument("--library-root", default="/library/tv")
    parser.add_argument("--show-folder-template", default="{show} ({year})")
    parser.add_argument("--season-folder-template", default="Season {season:02d}")
    parser.add_argument(
        "--filename-template", default="{show} S{season:02d}E{episode:02d} - {title}{ext}"
    )
    parser.add_argument("--create-season-folders", default="1", choices=("0", "1"))
    parser.add_argument("--on-conflict", choices=apply_module.CONFLICT_POLICIES, default="skip")
    parser.add_argument("--probe-bin", default="ffprobe")
    parser.add_argument("--probe-timeout", type=int, default=DEFAULT_PROBE_TIMEOUT)
    parser.add_argument("--total-timeout", type=float, default=0)
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--cache-ttl", type=float, default=DEFAULT_CACHE_TTL)
    parser.add_argument("--max-cost", type=float, default=DEFAULT_MAX_COST)
    parser.add_argument("--apply", action="store_true", help="apply the plan with no-overwrite moves")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    options = {
        "input": args.input,
        "show": args.show,
        "year": args.year,
        "season": args.season,
        "metadata": args.metadata,
        "exclude_files": args.exclude_file,
        "path_context": args.path_context or [],
        "arm_only": args.arm_only,
        "output_mode": args.output_mode,
        "library_root": args.library_root,
        "show_folder_template": args.show_folder_template,
        "season_folder_template": args.season_folder_template,
        "filename_template": args.filename_template,
        "create_season_folders": args.create_season_folders,
        "on_conflict": args.on_conflict,
        "probe_bin": args.probe_bin,
        "probe_timeout": args.probe_timeout,
        "total_timeout": args.total_timeout,
        "cache_dir": args.cache_dir,
        "cache_ttl": args.cache_ttl,
        "max_cost": args.max_cost,
    }
    try:
        plan = build_plan(options)
        if args.apply:
            plan["apply_results"] = [
                {"source": source, "target": target, "status": status}
                for source, target, status in apply_plan(plan, options)
            ]
        write_plan(plan, args.output)
    except MatcherTimeout as exc:
        print(f"matcher timed out: {exc}", file=sys.stderr)
        return 3
    except MatchError as exc:
        print(f"matcher failed: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "output": str(args.output),
                "confidence": plan["confidence"],
                "confidence_level": plan["confidence_level"],
                "matched": plan["matched"],
                "total_titles": plan["total_titles"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
