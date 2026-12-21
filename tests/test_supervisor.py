import os
import shlex
import signal
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from app import config, supervisor, worker

SLEEPER = [sys.executable, "-c", "import time; time.sleep(30)"]


def exit_with(code):
    return [sys.executable, "-c", f"import sys; sys.exit({code})"]


class FakeResponse:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, _size=None):
        return b"{}"

    def getcode(self):
        return self.status


class CommandTests(unittest.TestCase):
    def test_default_commands(self):
        web, worker_command = supervisor.build_commands({})
        self.assertEqual(web, supervisor.GUNICORN_COMMAND)
        self.assertEqual(worker_command, [sys.executable, "-m", "app.worker"])
        self.assertIn("app.web:create_app()", web)
        self.assertIn("--threads=4", web)
        self.assertIn("--max-requests=1000", web)

    def test_overrides_are_shell_split(self):
        env = {
            "RENAMER_WEB_COMMAND": "python -c 'print(1)'",
            "RENAMER_WORKER_COMMAND": "python -m app.worker --once",
        }
        web, worker_command = supervisor.build_commands(env)
        self.assertEqual(web, ["python", "-c", "print(1)"])
        self.assertEqual(worker_command, ["python", "-m", "app.worker", "--once"])

    def test_blank_overrides_fall_back(self):
        web, worker_command = supervisor.build_commands(
            {"RENAMER_WEB_COMMAND": "   ", "RENAMER_WORKER_COMMAND": ""}
        )
        self.assertEqual(web, supervisor.GUNICORN_COMMAND)
        self.assertEqual(worker_command, [sys.executable, "-m", "app.worker"])


class SupervisorTests(unittest.TestCase):
    def test_child_failure_propagates_and_stops_the_other(self):
        sup = supervisor.Supervisor(
            web_command=SLEEPER, worker_command=exit_with(3), poll_interval=0.05
        )
        started = time.monotonic()
        code = sup.run()
        self.assertEqual(code, 3)
        self.assertLess(time.monotonic() - started, 20)
        self.assertIsNotNone(sup._children["web"].poll())

    def test_unexpected_zero_exit_is_reported_as_failure(self):
        sup = supervisor.Supervisor(
            web_command=SLEEPER, worker_command=exit_with(0), poll_interval=0.05
        )
        self.assertEqual(sup.run(), 1)
        self.assertIsNotNone(sup._children["web"].poll())

    def test_stop_terminates_children(self):
        sup = supervisor.Supervisor(web_command=SLEEPER, worker_command=SLEEPER, shutdown_grace=10)
        sup.start()
        self.assertTrue(all(sup.running().values()))
        sup.stop()
        self.assertFalse(any(sup.running().values()))

    def test_request_stop_sets_the_flag(self):
        sup = supervisor.Supervisor()
        self.assertFalse(sup._stop_requested)
        sup.request_stop(signal.SIGTERM, None)
        self.assertTrue(sup._stop_requested)

    def test_run_returns_cleanly_when_stop_is_requested_first(self):
        sup = supervisor.Supervisor(
            web_command=SLEEPER,
            worker_command=SLEEPER,
            shutdown_grace=10,
            poll_interval=0.05,
        )
        original_start = sup.start

        def start_and_request_stop():
            children = original_start()
            sup.request_stop()
            return children

        sup.start = start_and_request_stop
        self.assertEqual(sup.run(), 0)
        self.assertFalse(any(sup.running().values()))

    def test_main_uses_environment_commands(self):
        env = {
            "RENAMER_WEB_COMMAND": shlex.join(SLEEPER),
            "RENAMER_WORKER_COMMAND": shlex.join(exit_with(4)),
        }
        with mock.patch.dict(os.environ, env):
            self.assertEqual(supervisor.main(["--log-level", "CRITICAL"]), 4)


class WebCheckTests(unittest.TestCase):
    def test_ok_response(self):
        ok, message = supervisor.check_web(opener=lambda url, timeout: FakeResponse(200))
        self.assertTrue(ok, message)

    def test_non_200_is_failure(self):
        ok, message = supervisor.check_web(opener=lambda url, timeout: FakeResponse(503))
        self.assertFalse(ok)
        self.assertIn("503", message)

    def test_http_error_is_failure(self):
        def opener(url, timeout):
            raise urllib.error.HTTPError(url, 503, "unavailable", {}, None)

        ok, message = supervisor.check_web(opener=opener)
        self.assertFalse(ok)
        self.assertIn("503", message)

    def test_unreachable_is_failure(self):
        def opener(url, timeout):
            raise urllib.error.URLError("connection refused")

        ok, message = supervisor.check_web(opener=opener)
        self.assertFalse(ok)
        self.assertIn("unreachable", message)

    def test_refused_port_is_failure(self):
        ok, message = supervisor.check_web(url="http://127.0.0.1:9/healthz", timeout=2)
        self.assertFalse(ok)


class ProxyIndependenceTests(unittest.TestCase):
    def test_default_opener_ignores_environment_proxies(self):
        captured = {}

        class FakeOpener:
            def open(self, url, timeout=None):
                captured["url"] = url
                return FakeResponse(200)

        def build_opener(handler):
            captured["handler"] = handler
            return FakeOpener()

        with mock.patch.object(supervisor.urllib.request, "build_opener", side_effect=build_opener):
            with supervisor.open_local("http://[::1]:8080/healthz", timeout=1) as response:
                self.assertEqual(response.status, 200)

        self.assertIsInstance(captured["handler"], supervisor.urllib.request.ProxyHandler)
        self.assertEqual(captured["handler"].proxies, {})
        self.assertEqual(captured["url"], "http://[::1]:8080/healthz")

    def test_falls_back_to_ipv4_loopback(self):
        seen = []

        def opener(url, timeout):
            seen.append(url)
            if "[::1]" in url:
                raise urllib.error.URLError("no ipv6 loopback")
            return FakeResponse(200)

        ok, message = supervisor.check_web(opener=opener)
        self.assertTrue(ok, message)
        self.assertEqual(len(seen), 2)
        self.assertIn("127.0.0.1", message)

    def test_check_web_uses_open_local_by_default(self):
        with mock.patch.object(supervisor, "open_local", return_value=FakeResponse(200)) as patched:
            ok, message = supervisor.check_web()
        self.assertTrue(ok, message)
        patched.assert_called_once()


class CombinedHealthcheckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = config.Config(
            state_dir=Path(self._tmp.name),
            db_path=Path(self._tmp.name) / "renamer.sqlite3",
            secret_key="test",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_healthy_web_and_worker(self):
        worker.write_heartbeat(self.cfg.heartbeat_path, {"pid": 1})
        ok, message = supervisor.healthcheck(
            cfg=self.cfg,
            settings={"matcher_timeout": "1800", "scan_interval": "30"},
            opener=lambda url, timeout: FakeResponse(200),
        )
        self.assertTrue(ok, message)
        self.assertIn("web is serving", message)
        self.assertIn("heartbeat", message)

    def test_stale_heartbeat_fails_even_when_web_is_up(self):
        worker.write_heartbeat(self.cfg.heartbeat_path, {"pid": 1, "updated_at": 0})
        ok, message = supervisor.healthcheck(
            cfg=self.cfg,
            settings={"matcher_timeout": "60", "scan_interval": "1"},
            opener=lambda url, timeout: FakeResponse(200),
        )
        self.assertFalse(ok)
        self.assertIn("web is serving", message)
        self.assertIn("old", message)

    def test_dead_web_fails_even_when_worker_is_fresh(self):
        worker.write_heartbeat(self.cfg.heartbeat_path, {"pid": 1})

        def opener(url, timeout):
            raise urllib.error.URLError("connection refused")

        ok, message = supervisor.healthcheck(
            cfg=self.cfg,
            settings={"matcher_timeout": "1800", "scan_interval": "30"},
            opener=opener,
        )
        self.assertFalse(ok)
        self.assertIn("unreachable", message)

    def test_cli_healthcheck_fails_without_a_live_stack(self):
        with mock.patch.dict(os.environ, {"STATE_DIR": self._tmp.name}):
            code = supervisor.main(
                ["--healthcheck", "--health-url", "http://127.0.0.1:9/healthz", "--log-level", "CRITICAL"]
            )
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
