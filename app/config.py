"""Configuration loading for TV Renamer.

Invalid values raise :class:`ConfigError` instead of silently weakening
security. Paths, booleans, proxy hop counts, cookie flags, and the explicit
unauthenticated opt-in all resolve through this module so the web and worker
processes agree on one interpretation.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

DEFAULT_STATE_DIR = "/state"

SECRET_KEY_FILENAME = "secret_key"

UMASK_DEFAULT = 0o002

PROXY_FIX_DEFAULT = 1
PROXY_FIX_MAX = 5

TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
FALSE_VALUES = frozenset({"0", "false", "no", "off"})

OUTPUT_MODES = ("library", "in_place")
CONFLICT_POLICIES = ("skip", "suffix")

DEFAULT_SETTINGS = {
    "incoming_root": "/incoming/tv",
    "library_root": "/library/tv",
    "output_mode": "library",
    "show_folder_template": "{show} ({year})",
    "season_folder_template": "Season {season:02d}",
    "filename_template": "{show} S{season:02d}E{episode:02d} - {title}{ext}",
    "settle_seconds": "120",
    "stable_scans": "3",
    "scan_interval": "30",
    "probe_timeout": "60",
    "matcher_timeout": "1800",
    "metadata_cache_ttl": "86400",
    "max_cost": "6.0",
    "on_conflict": "skip",
    "create_season_folders": "1",
}

NUMERIC_BOUNDS = {
    "settle_seconds": (0, 86400),
    "stable_scans": (1, 100),
    "scan_interval": (1, 3600),
    "probe_timeout": (1, 3600),
    "matcher_timeout": (10, 86400),
    "metadata_cache_ttl": (0, 2592000),
    "max_cost": (0.0, 1440.0),
}

INTEGER_SETTINGS = frozenset(
    {"settle_seconds", "stable_scans", "scan_interval", "probe_timeout", "matcher_timeout", "metadata_cache_ttl"}
)

BOOLEAN_SETTINGS = frozenset({"create_season_folders"})

TEMPLATE_SETTINGS = ("show_folder_template", "season_folder_template", "filename_template")

PATH_SETTINGS = ("incoming_root", "library_root")


class ConfigError(ValueError):
    """Raised when an environment value cannot be used safely."""


def env_path(environ, name, default):
    raw = environ.get(name, "")
    if raw is None or str(raw).strip() == "":
        return Path(default)
    return Path(str(raw).strip()).expanduser()


def env_bool(environ, name, default):
    raw = environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    value = str(raw).strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ConfigError(f"{name} must be one of {sorted(TRUE_VALUES | FALSE_VALUES)}, got {raw!r}")


def env_int(environ, name, default, minimum, maximum):
    raw = environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip(), 10)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum or value > maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}, got {value}")
    return value


def env_umask(environ, name="UMASK", default=UMASK_DEFAULT):
    raw = environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    text = str(raw).strip()
    try:
        value = int(text, 8)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an octal mask, got {raw!r}") from exc
    if value < 0 or value > 0o777:
        raise ConfigError(f"{name} must be between 000 and 777, got {raw!r}")
    return value


def apply_umask(mask):
    os.umask(mask)
    return mask


def load_secret_key(state_dir, environ=None):
    """Return the application signing key, creating a stable state-file key.

    An explicit ``SECRET_KEY`` wins. Otherwise the key lives in
    ``<state_dir>/secret_key`` with mode 0600. Creation writes a temporary
    file, fsyncs it, and publishes it with a no-overwrite hard link, so
    concurrent web and worker processes converge on a single key instead of
    each generating a fresh one per restart.
    """

    environ = os.environ if environ is None else environ
    explicit = (environ.get("SECRET_KEY") or "").strip()
    if explicit:
        return explicit

    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    key_path = state / SECRET_KEY_FILENAME
    existing = _read_secret_key(key_path)
    if existing is not None:
        return existing

    candidate = secrets.token_urlsafe(48) + "\n"
    tmp_path = state / f".{SECRET_KEY_FILENAME}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(candidate)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, key_path)
        except FileExistsError:
            return _read_secret_key(key_path, required=True)
        os.chmod(key_path, 0o600)
        _fsync_dir(state)
        return candidate.strip()
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _read_secret_key(key_path, required=False):
    try:
        content = key_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        if required:
            raise ConfigError(f"secret key file vanished: {key_path}")
        return None
    except OSError as exc:
        raise ConfigError(f"cannot read secret key {key_path}: {exc}") from exc
    if not content:
        if required:
            raise ConfigError(f"secret key file is empty: {key_path}")
        return None
    return content


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def build_config(environ=None):
    environ = os.environ if environ is None else environ
    state_dir = env_path(environ, "STATE_DIR", DEFAULT_STATE_DIR)
    db_path = env_path(environ, "DB_PATH", str(state_dir / "renamer.sqlite3"))
    output_mode = (environ.get("OUTPUT_MODE") or "library").strip().lower()
    if output_mode not in OUTPUT_MODES:
        raise ConfigError(f"OUTPUT_MODE must be one of {OUTPUT_MODES}, got {output_mode!r}")
    return Config(
        state_dir=state_dir,
        db_path=db_path,
        secret_key=load_secret_key(state_dir, environ),
        proxy_fix=env_int(environ, "RENAMER_PROXY_FIX", PROXY_FIX_DEFAULT, 0, PROXY_FIX_MAX),
        secure_cookies=env_bool(environ, "RENAMER_SECURE_COOKIES", True),
        allow_unauthenticated=env_bool(environ, "RENAMER_ALLOW_UNAUTHENTICATED", False),
        umask=env_umask(environ),
        user=(environ.get("RENAMER_USER") or "").strip(),
        password=(environ.get("RENAMER_PASSWORD") or "").strip(),
        output_mode=output_mode,
    )


class Config:
    """Resolved process configuration."""

    def __init__(
        self,
        state_dir,
        db_path,
        secret_key,
        proxy_fix=PROXY_FIX_DEFAULT,
        secure_cookies=True,
        allow_unauthenticated=False,
        umask=UMASK_DEFAULT,
        user="",
        password="",
        output_mode="library",
    ):
        self.state_dir = Path(state_dir)
        self.db_path = Path(db_path)
        self.secret_key = secret_key
        self.proxy_fix = proxy_fix
        self.secure_cookies = secure_cookies
        self.allow_unauthenticated = allow_unauthenticated
        self.umask = umask
        self.user = user
        self.password = password
        self.output_mode = output_mode

    @property
    def auth_configured(self):
        return bool(self.user) and bool(self.password)

    @property
    def auth_required(self):
        return not self.allow_unauthenticated

    @property
    def cache_dir(self):
        return self.state_dir / "metadata-cache"

    @property
    def heartbeat_path(self):
        return self.state_dir / "heartbeat"

    @property
    def lock_path(self):
        return self.state_dir / "worker.lock"

    def as_dict(self):
        return {
            "state_dir": str(self.state_dir),
            "db_path": str(self.db_path),
            "proxy_fix": self.proxy_fix,
            "secure_cookies": self.secure_cookies,
            "allow_unauthenticated": self.allow_unauthenticated,
            "umask": self.umask,
            "auth_configured": self.auth_configured,
            "output_mode": self.output_mode,
        }

    def __repr__(self):
        return f"Config(state_dir={str(self.state_dir)!r}, auth_configured={self.auth_configured!r})"
