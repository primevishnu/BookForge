import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import setup
from bookforge import desktop

SCREEN = (0, 0, 1280, 752)


class Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self


def native(state, bounds, restore=None):
    rect = lambda b: NS(X=b[0], Y=b[1], Width=b[2], Height=b[3])
    return NS(WindowState=NS(ToString=lambda: state), Bounds=rect(bounds), RestoreBounds=rect(restore or bounds))


class WindowTests(unittest.TestCase):
    def load(self, **saved):
        with mock.patch.object(desktop, "_work_area", return_value=SCREEN):
            return desktop._load_bounds(lambda key, default=None: saved.get(key, default))

    def test_saved_size_survives_every_scale_and_window_state(self):
        for scale in (1.0, 1.25, 1.5, 1.75, 2.0):
            for state in ("Normal", "Maximized", "Minimized"):
                with self.subTest(scale=scale, state=state), \
                        mock.patch.object(desktop, "_dpi_scale", return_value=scale):
                    logical = (853, 641, 101, 57)
                    for _ in range(5):  # open and close repeatedly: nothing may drift
                        w, h, x, y = (int(v * scale) for v in logical)
                        normal = (x, y, w, h)
                        shown = normal if state == "Normal" else (-8, -8, 1936, 1176)
                        logical = desktop._read_window_bounds(NS(native=native(state, shown, normal)))
                    self.assertEqual(logical, (853, 641, 101, 57))

    def test_window_always_opens_on_screen(self):
        # The oversized, shifted bounds an earlier version saved at 150% scaling.
        self.assertEqual(self.load(window_width=1946, window_height=1226, window_x=-85, window_y=228), (1280, 752, 0, 0))
        # Last used on a monitor that is no longer connected.
        self.assertEqual(self.load(window_width=900, window_height=600, window_x=2500, window_y=-900), (900, 600, 380, 0))
        self.assertEqual(self.load(window_width=900, window_height=600, window_x=50, window_y=60), (900, 600, 50, 60))

    def test_bad_settings_fall_back_to_defaults(self):
        expected = (1280, 752, None, None)
        self.assertEqual(self.load(), expected)
        self.assertEqual(self.load(window_width="wide", window_height=10**30, window_x=10**30, window_y=1), expected)

    def test_real_monitor_is_found(self):
        left, top, right, bottom = desktop._work_area(99999, 99999, 10, 10)
        self.assertGreater(right - left, 300)
        self.assertGreater(bottom - top, 300)

    def test_downloads_are_enabled_before_the_window_starts(self):
        window = NS(events=NS(shown=Event(), closing=Event(), closed=Event()), native=None)
        fake = types.ModuleType("webview")
        fake.settings = {"ALLOW_DOWNLOADS": False}
        fake.create_window = lambda *args, **kwargs: window
        fake.start = lambda **kwargs: self.assertTrue(fake.settings["ALLOW_DOWNLOADS"])
        with mock.patch.dict(sys.modules, webview=fake):
            self.assertTrue(desktop.run_window("http://127.0.0.1:1/"))


class SetupTests(unittest.TestCase):
    def test_setup_fetches_7zip_only_when_missing(self):
        for installed, expected in ((None, ["7zip", "calibre", "djvulibre"]), ("7z.exe", ["calibre", "djvulibre"])):
            with self.subTest(installed=installed), mock.patch.object(setup, "find_7zip", return_value=installed), \
                    mock.patch.object(setup, "setup_tool") as tool, mock.patch.object(setup.subprocess, "run"), \
                    mock.patch.object(setup, "PYTHON", Path(sys.executable)), \
                    mock.patch.object(sys, "argv", ["setup.py"]), mock.patch("builtins.print"):
                self.assertEqual(setup.main(), 0)
                self.assertEqual([call.args[0] for call in tool.call_args_list], expected)


if __name__ == "__main__":
    unittest.main()
