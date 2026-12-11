#!/usr/bin/env python3
"""Tests for --widescreen's Gecko code and Dolphin settings (no Dolphin needed).

    python3 tools/slp2alpha/test_widescreen.py
"""

from __future__ import annotations

import argparse
import configparser
import tempfile
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from slp2alpha import camera, config, gecko, locate  # noqa: E402
from slp2alpha.__main__ import _render_codes  # noqa: E402

BATTLEFIELD = 31
# Slippi's "Normal Lag Reduction" lines, bundled into its widescreen code: with them nothing is recorded.
NORMAL_LAG_REDUCTION = ("043761EC", "04376238")


def render_args(**kw):
    base = dict(keep_background=False, characters_only=False, hide_items=False, hide_effects=False,
                static_camera=False, hud=None, widescreen=False)
    base.update(kw)
    return argparse.Namespace(**base)


class Code(unittest.TestCase):
    def setUp(self):
        self.codes = gecko.load_codes(*(locate.RESOURCES / f for f in config.CODE_FILES))

    def test_the_code_is_loaded_by_name(self):
        self.assertIn(config.WIDESCREEN_CODE, self.codes)

    def test_without_the_lag_reduction_lines(self):
        lines = self.codes[config.WIDESCREEN_CODE].lines
        self.assertTrue(any(line.startswith("C236A4A8") for line in lines))   # the camera's aspect
        for address in NORMAL_LAG_REDUCTION:
            self.assertFalse(any(line.startswith(address) for line in lines), address)

    def test_it_shares_no_address_with_the_other_codes(self):
        def addresses(code):
            """The addresses a code writes (04: a word, C2: a branch), skipping the C2 codes' own instructions."""
            out, skip = set(), 0
            for line in code.lines:
                parts = line.split()
                if line.startswith("*") or len(parts) != 2:
                    continue
                if skip:
                    skip -= 1
                    continue
                kind, address = parts[0][:2].upper(), parts[0][2:].upper()
                if kind in ("04", "C2"):
                    out.add(address)
                if kind == "C2":
                    skip = int(parts[1], 16)
            return out
        ours = addresses(self.codes[config.WIDESCREEN_CODE])
        self.assertEqual(len(ours), 13)
        for name, code in self.codes.items():
            if name != config.WIDESCREEN_CODE:
                self.assertFalse(ours & addresses(code), name)


class Aspect(unittest.TestCase):
    def test_the_widescreen_codes_aspect(self):
        a = camera.drawn_aspect(1.2173333, True)
        self.assertAlmostEqual(a, 1.2173333 * 320 / 219, places=6)
        self.assertAlmostEqual(a, 16 / 9, places=2)   # 73:60 x 320/219 is exactly 16:9; the game's 1.2173333 not quite
        self.assertEqual(camera.aspect_bits(False), camera.ASPECT_BITS)
        self.assertEqual(camera.aspect_bits(True), "3fe3ae24")

    def test_the_logo_stage_has_the_same(self):
        sys.path.insert(0, str(HERE.parent / "logo-stage"))
        import projection
        self.assertEqual(projection.WIDESCREEN_ASPECT, camera.drawn_aspect(projection.ASPECT, True))
        self.assertEqual(projection.camera_aspect(False), projection.ASPECT)


class Settings(unittest.TestCase):
    def gfx(self, **kw):
        with tempfile.TemporaryDirectory() as d:
            config.write_user_dir(Path(d), {}, enabled=[], engine=config.MAINLINE, **kw)
            ini = configparser.ConfigParser()
            ini.optionxform = str
            ini.read(Path(d) / "Config" / "GFX.ini")
            return dict(ini["Settings"])

    def test_widescreen_is_stretched_to_exactly_16_9(self):
        s = self.gfx(widescreen=True)
        self.assertEqual((s["AspectRatio"], s["CustomAspectRatioWidth"], s["CustomAspectRatioHeight"]),
                         ("6", "16", "9"))
        self.assertEqual(s["FrameDumpsResolutionType"], str(config.MAINLINE_DUMP_XFB_ASPECT_CORRECTED))

    def test_otherwise_the_vis_own_aspect(self):
        s = self.gfx()
        self.assertEqual(s["AspectRatio"], "0")
        self.assertNotIn("CustomAspectRatioWidth", s)

    def test_mainline_only(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(ValueError):
            config.write_user_dir(Path(d), {}, enabled=[], engine=config.ISHIIRUKA, widescreen=True)


class Codes(unittest.TestCase):
    def test_enabled_in_every_mode(self):
        for mode in ({}, {"characters_only": True}, {"keep_background": True}, {"static_camera": True}):
            self.assertIn(config.WIDESCREEN_CODE, _render_codes(render_args(widescreen=True, **mode), BATTLEFIELD))
            self.assertNotIn(config.WIDESCREEN_CODE, _render_codes(render_args(**mode), BATTLEFIELD))


if __name__ == "__main__":
    unittest.main()
