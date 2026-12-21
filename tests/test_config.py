import stat
import tempfile
import threading
import unittest
from pathlib import Path

from app import config


class SecretKeyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_stable_key_is_created_once_with_mode_0600(self):
        first = config.load_secret_key(self.state, environ={})
        second = config.load_secret_key(self.state, environ={})
        self.assertEqual(first, second)
        key_path = self.state / config.SECRET_KEY_FILENAME
        self.assertTrue(key_path.exists())
        mode = stat.S_IMODE(key_path.stat().st_mode)
        self.assertEqual(mode, 0o600)
        self.assertGreaterEqual(len(first), 32)
        leftovers = [p.name for p in self.state.iterdir() if p.name != config.SECRET_KEY_FILENAME]
        self.assertEqual(leftovers, [])

    def test_concurrent_creators_converge_on_one_key(self):
        results = []
        errors = []
        barrier = threading.Barrier(8)

        def worker():
            try:
                barrier.wait(timeout=10)
                results.append(config.load_secret_key(self.state, environ={}))
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertEqual(len(set(results)), 1)
        key_files = [p for p in self.state.iterdir() if p.name == config.SECRET_KEY_FILENAME]
        self.assertEqual(len(key_files), 1)
        self.assertEqual(key_files[0].read_text(encoding="utf-8").strip(), results[0])

    def test_explicit_secret_key_wins_and_creates_no_file(self):
        key = config.load_secret_key(self.state, environ={"SECRET_KEY": "  provided  "})
        self.assertEqual(key, "provided")
        self.assertFalse((self.state / config.SECRET_KEY_FILENAME).exists())

    def test_blank_secret_key_falls_back_to_state_file(self):
        key = config.load_secret_key(self.state, environ={"SECRET_KEY": "   "})
        self.assertTrue(key)
        self.assertTrue((self.state / config.SECRET_KEY_FILENAME).exists())


class EnvironmentParsingTests(unittest.TestCase):
    def test_boolean_parsing_accepts_documented_values(self):
        for raw in ("1", "true", "TRUE", "yes", "on"):
            self.assertTrue(config.env_bool({"X": raw}, "X", False))
        for raw in ("0", "false", "No", "off"):
            self.assertFalse(config.env_bool({"X": raw}, "X", True))

    def test_boolean_parsing_rejects_garbage(self):
        with self.assertRaises(config.ConfigError):
            config.env_bool({"X": "maybe"}, "X", True)

    def test_blank_values_use_defaults(self):
        self.assertTrue(config.env_bool({"X": ""}, "X", True))
        self.assertEqual(config.env_int({"X": "  "}, "X", 7, 0, 10), 7)

    def test_proxy_fix_validation(self):
        self.assertEqual(config.env_int({"RENAMER_PROXY_FIX": "0"}, "RENAMER_PROXY_FIX", 1, 0, 5), 0)
        self.assertEqual(config.env_int({"RENAMER_PROXY_FIX": "5"}, "RENAMER_PROXY_FIX", 1, 0, 5), 5)
        for bad in ("-1", "6", "abc", "1.5"):
            with self.assertRaises(config.ConfigError):
                config.env_int({"RENAMER_PROXY_FIX": bad}, "RENAMER_PROXY_FIX", 1, 0, config.PROXY_FIX_MAX)

    def test_umask_parsing(self):
        self.assertEqual(config.env_umask({"UMASK": "002"}, default=0o022), 0o002)
        self.assertEqual(config.env_umask({"UMASK": "027"}), 0o027)
        for bad in ("999", "abc", "1000"):
            with self.assertRaises(config.ConfigError):
                config.env_umask({"UMASK": bad})


class BuildConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_defaults(self):
        cfg = config.build_config({"STATE_DIR": str(self.state)})
        self.assertEqual(cfg.state_dir, self.state)
        self.assertEqual(cfg.db_path, self.state / "renamer.sqlite3")
        self.assertEqual(cfg.proxy_fix, 1)
        self.assertTrue(cfg.secure_cookies)
        self.assertFalse(cfg.allow_unauthenticated)
        self.assertEqual(cfg.umask, 0o002)
        self.assertFalse(cfg.auth_configured)
        self.assertTrue(cfg.auth_required)
        self.assertEqual(cfg.output_mode, "library")

    def test_explicit_paths_and_flags(self):
        cfg = config.build_config(
            {
                "STATE_DIR": str(self.state),
                "DB_PATH": str(self.state / "custom.sqlite3"),
                "RENAMER_PROXY_FIX": "0",
                "RENAMER_SECURE_COOKIES": "0",
                "RENAMER_ALLOW_UNAUTHENTICATED": "1",
                "RENAMER_USER": "review",
                "RENAMER_PASSWORD": "secret-value",
                "OUTPUT_MODE": "in_place",
                "UMASK": "077",
            }
        )
        self.assertEqual(cfg.db_path, self.state / "custom.sqlite3")
        self.assertEqual(cfg.proxy_fix, 0)
        self.assertFalse(cfg.secure_cookies)
        self.assertTrue(cfg.allow_unauthenticated)
        self.assertFalse(cfg.auth_required)
        self.assertTrue(cfg.auth_configured)
        self.assertEqual(cfg.output_mode, "in_place")
        self.assertEqual(cfg.umask, 0o077)
        self.assertEqual(cfg.cache_dir, self.state / "metadata-cache")

    def test_invalid_output_mode_is_rejected(self):
        with self.assertRaises(config.ConfigError):
            config.build_config({"STATE_DIR": str(self.state), "OUTPUT_MODE": "overwrite"})

    def test_half_configured_credentials_are_not_auth(self):
        cfg = config.build_config({"STATE_DIR": str(self.state), "RENAMER_USER": "review"})
        self.assertFalse(cfg.auth_configured)
        self.assertTrue(cfg.auth_required)

    def test_default_settings_cover_contract(self):
        expected = {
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
        self.assertEqual(config.DEFAULT_SETTINGS, expected)


if __name__ == "__main__":
    unittest.main()
