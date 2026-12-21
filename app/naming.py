"""Template rendering and target path construction.

Only ``{show}``, ``{year}``, ``{season}``, ``{episode}``, ``{title}``, and
``{ext}`` are supported. Templates are validated when settings are saved and
again whenever a target is built, and every rendered target must resolve
inside its allowed root.
"""

from __future__ import annotations

import re
import string
from pathlib import Path

ALLOWED_FIELDS = ("show", "year", "season", "episode", "title", "ext")

INTEGER_FIELDS = frozenset({"year", "season", "episode"})
TEXT_FIELDS = frozenset({"show", "title", "ext"})

ALLOWED_INT_SPECS = re.compile(r"^(?:0?\d{0,2}d)?$")

RESERVED_CHARS = frozenset('<>:"/\\|?*')

EMPTY_PARENS = re.compile(r"\(\s*\)|\[\s*\]|\{\s*\}")
WHITESPACE = re.compile(r"\s+")
SEPARATOR_EDGES = re.compile(r"^[\s._-]+|[\s._-]+$")
DOUBLE_SEPARATORS = re.compile(r"\s+-\s+-\s+")

WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


class NamingError(ValueError):
    """Raised for invalid templates or unsafe target paths."""


class _SafeFormatter(string.Formatter):
    """Formatter that renders a missing year as nothing at all."""

    def format_field(self, value, format_spec):
        if value is None or value == "":
            return ""
        return super().format_field(value, format_spec)

    def convert_field(self, value, conversion):
        if value is None:
            return ""
        return super().convert_field(value, conversion)


FORMATTER = _SafeFormatter()


def sanitize_component(value):
    """Remove reserved path characters and collapse whitespace."""

    text = "" if value is None else str(value)
    cleaned = []
    for char in text:
        if char in RESERVED_CHARS:
            cleaned.append(" ")
            continue
        if ord(char) < 32 or ord(char) == 127:
            continue
        cleaned.append(char)
    text = "".join(cleaned)
    text = WHITESPACE.sub(" ", text)
    text = DOUBLE_SEPARATORS.sub(" - ", text)
    text = EMPTY_PARENS.sub("", text)
    text = SEPARATOR_EDGES.sub("", text)
    text = text.strip()
    if text.lower().split(".")[0] in WINDOWS_RESERVED_NAMES:
        text = f"_{text}"
    return text


def validate_template(template, kind="filename"):
    """Validate a credential-free naming template.

    ``kind`` is ``filename`` or ``folder``. Raises :class:`NamingError` for
    unknown fields, unsupported conversion or format specs, path separators,
    or templates that render to nothing.
    """

    if not isinstance(template, str):
        raise NamingError("template must be a string")
    text = template.strip()
    if not text:
        raise NamingError("template must not be empty")
    if "/" in text or "\\" in text:
        raise NamingError("template must not contain path separators")
    fields = []
    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError as exc:
        raise NamingError(f"malformed template: {exc}") from exc
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if not field_name:
            raise NamingError("template contains an empty field")
        if field_name not in ALLOWED_FIELDS:
            raise NamingError(
                f"unsupported field {{{field_name}}}; allowed fields are "
                + ", ".join("{%s}" % name for name in ALLOWED_FIELDS)
            )
        if conversion:
            raise NamingError(f"conversion specifiers are not allowed: !{conversion}")
        if field_name in TEXT_FIELDS:
            if format_spec:
                raise NamingError(f"format spec {{{{:{format_spec}}}}} is not allowed for {{{field_name}}}")
        else:
            if not ALLOWED_INT_SPECS.match(format_spec or ""):
                raise NamingError(
                    f"unsupported format spec {{{{{field_name}:{format_spec}}}}}; "
                    "use d, 2d, or 02d"
                )
        fields.append(field_name)
    if not fields:
        raise NamingError("template must contain at least one field")
    sample = render_template(
        text,
        {
            "show": "Sample Show",
            "year": 2020,
            "season": 1,
            "episode": 2,
            "title": "Pilot",
            "ext": ".mkv" if kind == "filename" else "",
        },
    )
    if not sample or sample in {".", ".."}:
        raise NamingError("template renders to an unusable name")
    return text


def render_template(template, values):
    try:
        rendered = FORMATTER.vformat(template, (), values)
    except (KeyError, ValueError, TypeError) as exc:
        raise NamingError(f"cannot render template {template!r}: {exc}") from exc
    return sanitize_component(rendered)


def split_extension(filename):
    suffix = Path(filename).suffix
    if not suffix:
        return filename, ""
    return filename[: -len(suffix)], suffix


def _values(show, year, season, episode, title, ext):
    return {
        "show": show or "",
        "year": None if year in (None, "") else int(year),
        "season": int(season or 0),
        "episode": int(episode or 0),
        "title": title or "",
        "ext": ext or "",
    }


def _render_filename(filename_template, values, fallback_stem, ext):
    filename_values = dict(values)
    filename_values["ext"] = ""
    name = render_template(filename_template, filename_values)
    if not name:
        name = sanitize_component(fallback_stem)
    if ext and not name.lower().endswith(ext.lower()):
        name = f"{name}{ext}"
    return name


def build_library_target(root, settings, show, year, season, episode, title, ext):
    """Build ``<root>/Show (Year)/Season 01/Show S01E01 - Title.mkv``."""

    values = _values(show, year, season, episode, title, ext)
    show_folder = render_template(settings.get("show_folder_template", "{show} ({year})"), values)
    if not show_folder:
        show_folder = sanitize_component(show) or "Unknown Show"
    season_folder = ""
    if _as_bool(settings.get("create_season_folders", 1)):
        season_folder = render_template(
            settings.get("season_folder_template", "Season {season:02d}"), values
        )
        if not season_folder:
            season_folder = f"Season {int(season or 0):02d}"
    filename = _render_filename(
        settings.get("filename_template", "{show} S{season:02d}E{episode:02d} - {title}{ext}"),
        values,
        f"{show} S{int(season or 0):02d}E{int(episode or 0):02d}",
        ext,
    )
    target = Path(root) / show_folder
    if season_folder:
        target = target / season_folder
    return target / filename


def build_in_place_target(source, settings, show, year, season, episode, title, ext):
    """Rename beside the source; never add an implicit season folder."""

    values = _values(show, year, season, episode, title, ext)
    filename = _render_filename(
        settings.get("filename_template", "{show} S{season:02d}E{episode:02d} - {title}{ext}"),
        values,
        f"{show} S{int(season or 0):02d}E{int(episode or 0):02d}",
        ext,
    )
    return Path(source).parent / filename


def build_target(settings, entry):
    """Build the plan target for one matcher entry."""

    source = entry["source"]
    ext = entry.get("ext") or Path(source).suffix
    mode = settings.get("output_mode", "library")
    if mode not in ("library", "in_place"):
        raise NamingError(f"unsupported output mode {mode!r}")
    if mode == "in_place":
        return build_in_place_target(
            source,
            settings,
            entry.get("show"),
            entry.get("year"),
            entry.get("season"),
            entry.get("episode"),
            entry.get("episode_title") or entry.get("title"),
            ext,
        )
    root = settings.get("library_root")
    if not root:
        raise NamingError("library_root is not configured")
    return build_library_target(
        root,
        settings,
        entry.get("show"),
        entry.get("year"),
        entry.get("season"),
        entry.get("episode"),
        entry.get("episode_title") or entry.get("title"),
        ext,
    )


def resolve_target(root, target):
    """Resolve ``target`` and require it to stay inside ``root``.

    Symlinks anywhere in the existing prefix are resolved, so a link pointing
    out of the media root is rejected rather than followed.
    """

    root_path = Path(root)
    try:
        root_resolved = root_path.resolve(strict=False)
    except OSError as exc:
        raise NamingError(f"cannot resolve root {root_path}: {exc}") from exc
    try:
        target_resolved = Path(target).resolve(strict=False)
    except OSError as exc:
        raise NamingError(f"cannot resolve target {target}: {exc}") from exc
    if target_resolved == root_resolved:
        raise NamingError("target must not be the root directory itself")
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise NamingError(f"target {target_resolved} escapes root {root_resolved}") from exc
    return target_resolved


def _as_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}
