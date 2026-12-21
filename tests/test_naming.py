import os
import tempfile
import unittest
from pathlib import Path

from app import naming

SETTINGS = {
    "library_root": "/library/tv",
    "output_mode": "library",
    "show_folder_template": "{show} ({year})",
    "season_folder_template": "Season {season:02d}",
    "filename_template": "{show} S{season:02d}E{episode:02d} - {title}{ext}",
    "create_season_folders": "1",
}


class SanitizeTests(unittest.TestCase):
    def test_reserved_characters_are_removed(self):
        result = naming.sanitize_component('Bad: Name/With\\Slashes|And?More*"<>')
        for char in '<>:"/\\|?*':
            self.assertNotIn(char, result)
        self.assertTrue(result.startswith("Bad Name"))

    def test_whitespace_is_collapsed_and_edges_trimmed(self):
        self.assertEqual(naming.sanitize_component("  A\t \n B  "), "A B")
        self.assertEqual(naming.sanitize_component("Trailing dot. "), "Trailing dot")

    def test_control_characters_are_dropped(self):
        self.assertEqual(naming.sanitize_component("A\x00B\x1fC"), "ABC")


class LibraryTargetTests(unittest.TestCase):
    def test_default_library_layout(self):
        target = naming.build_library_target(
            "/library/tv", SETTINGS, "The Expanse", 2015, 1, 1, "Dulcinea", ".mkv"
        )
        self.assertEqual(
            str(target),
            "/library/tv/The Expanse (2015)/Season 01/The Expanse S01E01 - Dulcinea.mkv",
        )

    def test_missing_year_leaves_no_empty_punctuation(self):
        target = naming.build_library_target(
            "/library/tv", SETTINGS, "Unknown Show", None, 2, 3, "Pilot", ".mkv"
        )
        self.assertEqual(
            str(target),
            "/library/tv/Unknown Show/Season 02/Unknown Show S02E03 - Pilot.mkv",
        )
        self.assertNotIn("()", str(target))

    def test_missing_year_with_bare_year_template(self):
        settings = dict(SETTINGS, show_folder_template="{show} {year}")
        target = naming.build_library_target("/library/tv", settings, "Show", None, 1, 1, "T", ".mkv")
        self.assertEqual(str(target), "/library/tv/Show/Season 01/Show S01E01 - T.mkv")

    def test_season_zero_is_preserved(self):
        target = naming.build_library_target("/library/tv", SETTINGS, "Show", 2020, 0, 5, "Special", ".mkv")
        self.assertEqual(str(target), "/library/tv/Show (2020)/Season 00/Show S00E05 - Special.mkv")

    def test_extension_is_appended_when_template_omits_it(self):
        settings = dict(SETTINGS, filename_template="{show} S{season:02d}E{episode:02d}")
        target = naming.build_library_target("/library/tv", settings, "Show", 2020, 1, 2, "Title", ".mkv")
        self.assertTrue(target.name.endswith("Show S01E02.mkv"))

    def test_season_folders_can_be_disabled(self):
        settings = dict(SETTINGS, create_season_folders="0")
        target = naming.build_library_target("/library/tv", settings, "Show", 2020, 1, 2, "Title", ".mkv")
        self.assertEqual(str(target), "/library/tv/Show (2020)/Show S01E02 - Title.mkv")

    def test_title_reserved_characters_are_removed(self):
        target = naming.build_library_target(
            "/library/tv", SETTINGS, "Show", 2020, 1, 2, 'Part 1: A/B "Story"', ".mkv"
        )
        self.assertNotIn(":", target.name)
        self.assertNotIn("/", target.name)


class InPlaceTargetTests(unittest.TestCase):
    def test_in_place_never_adds_season_folder(self):
        settings = dict(SETTINGS, output_mode="in_place", create_season_folders="1")
        target = naming.build_in_place_target(
            "/incoming/tv/Disc1/Movie_t01.mkv", settings, "Show", 2020, 1, 2, "Title", ".mkv"
        )
        self.assertEqual(str(target), "/incoming/tv/Disc1/Show S01E02 - Title.mkv")
        self.assertNotIn("Season", str(target))

    def test_build_target_dispatches_on_mode(self):
        entry = {
            "source": "/incoming/tv/Movie_t01.mkv",
            "show": "Show",
            "year": 2020,
            "season": 1,
            "episode": 1,
            "episode_title": "Pilot",
            "ext": ".mkv",
        }
        in_place = naming.build_target(dict(SETTINGS, output_mode="in_place"), entry)
        self.assertEqual(str(in_place), "/incoming/tv/Show S01E01 - Pilot.mkv")
        library = naming.build_target(SETTINGS, entry)
        self.assertEqual(str(library), "/library/tv/Show (2020)/Season 01/Show S01E01 - Pilot.mkv")

    def test_unknown_output_mode_is_rejected(self):
        entry = {"source": "/incoming/tv/Movie_t01.mkv", "show": "Show", "season": 1, "episode": 1}
        with self.assertRaises(naming.NamingError):
            naming.build_target({"output_mode": "overwrite"}, entry)


class TemplateValidationTests(unittest.TestCase):
    def test_accepts_documented_defaults(self):
        for template in (
            "{show} ({year})",
            "Season {season:02d}",
            "{show} S{season:02d}E{episode:02d} - {title}{ext}",
            "{episode:03d}",
        ):
            self.assertEqual(naming.validate_template(template), template)

    def test_rejects_unknown_fields(self):
        with self.assertRaises(naming.NamingError):
            naming.validate_template("{show} {bogus}")

    def test_rejects_attribute_access(self):
        with self.assertRaises(naming.NamingError):
            naming.validate_template("{show.__class__}")

    def test_rejects_conversion(self):
        with self.assertRaises(naming.NamingError):
            naming.validate_template("{show!r}")

    def test_rejects_bad_format_specs(self):
        for template in ("{show:>10}", "{season:x}", "{episode:.2f}", "{year:--d}"):
            with self.assertRaises(naming.NamingError):
                naming.validate_template(template)

    def test_rejects_path_separators_and_empty_templates(self):
        for template in ("{show}/{title}", "{show}\\{title}", "", "   ", "no-fields"):
            with self.assertRaises(naming.NamingError):
                naming.validate_template(template)

    def test_unmatched_brace_is_rejected(self):
        with self.assertRaises(naming.NamingError):
            naming.validate_template("{show")

    def test_rendering_an_invalid_template_raises(self):
        with self.assertRaises(naming.NamingError):
            naming.render_template("{missing}", {"show": "Show"})


class RootEnforcementTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "library"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_target_inside_root_resolves(self):
        resolved = naming.resolve_target(self.root, self.root / "Show" / "Season 01" / "x.mkv")
        self.assertTrue(str(resolved).startswith(str(self.root.resolve())))

    def test_parent_traversal_is_rejected(self):
        with self.assertRaises(naming.NamingError):
            naming.resolve_target(self.root, self.root / ".." / "outside.mkv")

    def test_absolute_escape_is_rejected(self):
        with self.assertRaises(naming.NamingError):
            naming.resolve_target(self.root, "/etc/passwd")

    def test_root_itself_is_rejected(self):
        with self.assertRaises(naming.NamingError):
            naming.resolve_target(self.root, self.root)

    def test_symlink_escape_is_rejected(self):
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        link = self.root / "linked"
        os.symlink(outside, link)
        with self.assertRaises(naming.NamingError):
            naming.resolve_target(self.root, link / "target.mkv")

    def test_symlink_target_inside_root_is_allowed(self):
        inside = self.root / "real"
        inside.mkdir()
        link = self.root / "alias"
        os.symlink(inside, link)
        resolved = naming.resolve_target(self.root, link / "target.mkv")
        self.assertTrue(str(resolved).startswith(str(self.root.resolve())))


if __name__ == "__main__":
    unittest.main()
