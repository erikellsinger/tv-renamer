"""Run the web server and the worker inside one container.

The worker and Gunicorn are independent processes that share one state
directory. This supervisor starts both, forwards termination signals, and
exits when either child exits so the container restart policy applies. It also
provides the combined healthcheck used by ``docker compose``.
"""

from __future__ import annotations

import argparse
import logging
import os
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import config as config_module
from . import db as db_module
from . import worker

LOGGER_NAME = "tv-renamer.supervisor"
logger = logging.getLogger(LOGGER_NAME)

GUNICORN_COMMAND = [
    "gunicorn",
    "--bind=[::]:8080",
    "--workers=1",
    "--threads=4",
    "--timeout=120",
    "--graceful-timeout=30",
    "--max-requests=1000",
    "--max-requests-jitter=100",
    "--access-logfile=-",
    "--error-logfile=-",
    "--log-level=info",
    "app.web:create_app()",
]

HEALTH_URL = "http://[::1]:8080/healthz"
HEALTH_URLS = ("http://[::1]:8080/healthz", "http://127.0.0.1:8080/healthz")

SHUTDOWN_GRACE = 30.0
POLL_INTERVAL = 1.0


def build_commands(environ=None):
    """Return the web and worker argument vectors."""

    environ = os.environ if environ is None else environ
    web_override = (environ.get("RENAMER_WEB_COMMAND") or "").strip()
    worker_override = (environ.get("RENAMER_WORKER_COMMAND") or "").strip()
    web_command = shlex.split(web_override) if web_override else list(GUNICORN_COMMAND)
    worker_command = (
        shlex.split(worker_override) if worker_override else [sys.executable, "-m", "app.worker"]
    )
    return web_command, worker_command


class Supervisor:
    """Start both processes, stop them together, and report why it exited."""

    def __init__(
        self,
        web_command=None,
        worker_command=None,
        shutdown_grace=SHUTDOWN_GRACE,
        poll_interval=POLL_INTERVAL,
    ):
        self.web_command = list(web_command or GUNICORN_COMMAND)
        self.worker_command = list(worker_command or [sys.executable, "-m", "app.worker"])
        self.shutdown_grace = shutdown_grace
        self.poll_interval = poll_interval
        self._children = {}
        self._stop_requested = False

    def start(self):
        self._children["web"] = subprocess.Popen(self.web_command)
        self._children["worker"] = subprocess.Popen(self.worker_command)
        return self._children

    def running(self):
        return {name: child.poll() is None for name, child in self._children.items()}

    def stop(self, sig=signal.SIGTERM):
        for child in self._children.values():
            if child.poll() is None:
                try:
                    child.send_signal(sig)
                except OSError:
                    pass
        deadline = time.monotonic() + self.shutdown_grace
        for child in self._children.values():
            remaining = max(0.0, deadline - time.monotonic())
            try:
                child.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    child.kill()
                except OSError:
                    pass
                child.wait(timeout=5)

    def request_stop(self, *_args):
        self._stop_requested = True

    def run(self):
        previous = {}
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.signal(signum, self.request_stop)
        try:
            self.start()
            while True:
                if self._stop_requested:
                    logger.info("shutdown requested")
                    self.stop()
                    return 0
                for name, child in self._children.items():
                    code = child.poll()
                    if code is not None:
                        logger.error("%s process exited with code %s; stopping the other", name, code)
                        self.stop()
                        return code if code else 1
                time.sleep(self.poll_interval)
        finally:
            for signum, handler in previous.items():
                try:
                    signal.signal(signum, handler)
                except (ValueError, OSError):
                    pass


def open_local(url, timeout=5.0):
    """Open a loopback URL without consulting HTTP_PROXY/NO_PROXY."""

    handler = urllib.request.ProxyHandler({})
    return urllib.request.build_opener(handler).open(url, timeout=timeout)


def check_web(url=None, timeout=5.0, opener=None):
    """Probe the web endpoint, trying IPv6 then IPv4 loopback."""

    opener = opener or open_local
    candidates = [url] if url else list(HEALTH_URLS)
    problems = []
    for candidate in candidates:
        try:
            with opener(candidate, timeout=timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
        except urllib.error.HTTPError as exc:
            problems.append(f"{candidate} returned {exc.code}")
            continue
        except (urllib.error.URLError, OSError, ValueError) as exc:
            problems.append(f"{candidate} unreachable: {exc}")
            continue
        if status != 200:
            problems.append(f"{candidate} returned {status}")
            continue
        return True, f"web is serving on {candidate}"
    return False, "web health endpoint failed: " + "; ".join(problems)


def healthcheck(cfg=None, settings=None, url=None, timeout=5.0, opener=None):
    """Return ``(ok, message)`` for the web endpoint and the worker heartbeat."""

    cfg = cfg or config_module.build_config()
    settings = settings if settings is not None else config_module.DEFAULT_SETTINGS
    web_ok, web_message = check_web(url=url, timeout=timeout, opener=opener)
    worker_ok, worker_message = worker.healthcheck(cfg.heartbeat_path, settings)
    ok = web_ok and worker_ok
    return ok, f"{web_message}; {worker_message}"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tv-renamer-supervisor", description="TV Renamer process supervisor")
    parser.add_argument("--healthcheck", action="store_true", help="check the web endpoint and worker heartbeat")
    parser.add_argument("--health-url", default=None)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )

    if args.healthcheck:
        database = db_module.Database(config_module.build_config().db_path)
        ok, message = healthcheck(
            settings=worker.sanitize_settings(database.get_settings()),
            url=args.health_url,
        )
        print(message)
        return 0 if ok else 1

    web_command, worker_command = build_commands()
    return Supervisor(web_command=web_command, worker_command=worker_command).run()


if __name__ == "__main__":
    sys.exit(main())
