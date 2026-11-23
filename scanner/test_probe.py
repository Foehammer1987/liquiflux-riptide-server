"""python -m unittest test_probe

The animation probe's time limit, and reading a film that can't seek. Runs without the video
and model libraries (the CI image has only numpy): stand-ins are put in their place if they're
missing, since these tests never decode a real film.
"""

import importlib
import itertools
import os
import sys
import types
import unittest
from unittest import mock

import numpy as np


def _stand_in(name: str) -> None:
    try:
        importlib.import_module(name)
    except ImportError:
        m = types.ModuleType(name)

        class _Any:
            def __getattr__(self, _):
                return _Any()

            def __call__(self, *a, **k):
                return _Any()

        m.__getattr__ = lambda attr: _Any()  # type: ignore[attr-defined]
        if name == "av":
            m.error = types.SimpleNamespace(FFmpegError=type("FFmpegError", (Exception,), {}))
        sys.modules[name] = m


for _name in ("av", "cv2", "onnxruntime", "requests"):
    _stand_in(_name)

import riptide_scan as rs  # noqa: E402


class _Picture:
    """A decoded picture at [t] seconds (time base 1 ms)."""

    def __init__(self, t: float):
        self.pts = round(t * 1000)


class _Film:
    """A 200-second film with a picture every half second. [seekable]: a seek lands on the
    picture at or before the time asked for; otherwise on the first picture, like a file with
    no keyframe index."""

    def __init__(self, seekable: bool):
        self.pictures = [_Picture(i * 0.5) for i in range(400)]
        self.seekable, self.seeks, self.pos, self.decoded = seekable, 0, 0, 0

    def seek(self, ts, **_):
        self.seeks += 1
        self.pos = max(0, int(ts / 500)) if self.seekable else 0

    def decode(self, _stream):
        while self.pos < len(self.pictures):
            p = self.pictures[self.pos]
            self.pos += 1
            self.decoded += 1
            yield p


def _scanner() -> "rs.Scanner":
    s = rs.Scanner.__new__(rs.Scanner)
    s.step, s.width, s.read_errors = 2.5, 64, []
    return s


class Onward(unittest.TestCase):
    def test_first_picture_at_or_after_each_time(self):
        pictures = [_Picture(i * 0.5) for i in range(200)]  # 0 to 99.5 s
        got = [(t, p.pts) for t, p in rs._onward(iter(pictures), 0.001, [10.0, 10.2, 50.0, 99.0, 150.0], 1.25)]
        self.assertEqual(got, [(10.0, 10000), (10.2, 10500), (50.0, 50000), (99.0, 99000)])


class Seeking(unittest.TestCase):
    times = [70.0, 120.0, 150.0]

    def test_a_film_that_seeks(self):
        film = _Film(seekable=True)
        got = [(t, p.pts / 1000) for t, p in _scanner()._seeking_dense(film, None, 0.001, self.times)]
        self.assertEqual(got, [(70.0, 70.0), (120.0, 120.0), (150.0, 150.0)])
        self.assertEqual(film.seeks, 3)

    def test_a_film_that_cannot_seek_is_read_straight_on(self):
        film = _Film(seekable=False)
        got = [(t, p.pts / 1000) for t, p in _scanner()._seeking_dense(film, None, 0.001, self.times)]
        self.assertEqual(got, [(70.0, 70.0), (120.0, 120.0), (150.0, 150.0)])
        # One seek and one pass, not a pass from the start for every time.
        self.assertEqual(film.seeks, 1)
        self.assertLessEqual(film.decoded, 302)


class ProbeLimit(unittest.TestCase):
    def test_a_slow_probe_stops_and_scans_as_live_action(self):
        s = _scanner()
        img = np.zeros((36, 64, 3), np.uint8)
        s.frames = lambda src, times, width: ((t, img) for t in times)
        s.analyse = lambda img, t: []
        clock = itertools.count(0, 100.0)  # every look takes 100 s
        with mock.patch.object(rs.time, "monotonic", lambda: next(clock)), mock.patch.object(rs, "flatness", lambda img: (0.1, 50.0)), mock.patch.dict(os.environ, {"RIPTIDE_PROBE_SECONDS": "250"}):
            p = s.probe("film", 4000.0, [], [])
        self.assertEqual(p.frames, 3)
        self.assertEqual(p.kind, "live")
        self.assertFalse(p.animated)
        self.assertIn("probe stopped after 250s with 3 of 40 frames", p.reason)

    def test_a_quick_probe_is_not_cut_short(self):
        s = _scanner()
        img = np.zeros((36, 64, 3), np.uint8)
        s.frames = lambda src, times, width: ((t, img) for t in times)
        s.analyse = lambda img, t: []
        with mock.patch.object(rs, "flatness", lambda img: (0.1, 50.0)), mock.patch.dict(os.environ, {"RIPTIDE_PROBE_SECONDS": ""}):
            p = s.probe("film", 4000.0, [], [])
        self.assertEqual(p.frames, 40)
        self.assertNotIn("probe stopped", p.reason)


if __name__ == "__main__":
    unittest.main()
