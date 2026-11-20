"""python -m unittest test_riptide_env"""

import contextlib
import io
import os
import unittest
from unittest import mock

import riptide_env
from riptide_env import setting


class SettingNames(unittest.TestCase):
    def setUp(self):
        riptide_env._noticed.clear()

    def test_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(setting("WORKERS", "1"), "1")

    def test_old_name_still_read_with_notice(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"XRAY_WORKERS": "2"}, clear=True), contextlib.redirect_stderr(err):
            self.assertEqual(setting("WORKERS", "1"), "2")
            self.assertEqual(setting("WORKERS", "1"), "2")
        self.assertEqual(err.getvalue().count("XRAY_WORKERS"), 1)

    def test_new_name_wins(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"XRAY_WORKERS": "2", "RIPTIDE_WORKERS": "3"}, clear=True), contextlib.redirect_stderr(err):
            self.assertEqual(setting("WORKERS", "1"), "3")
        self.assertEqual(err.getvalue(), "")

    def test_blank_new_name_falls_back(self):
        with mock.patch.dict(os.environ, {"RIPTIDE_MAP": " ", "XRAY_MAP": "/movies=/media/movies"}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(setting("MAP"), "/movies=/media/movies")


if __name__ == "__main__":
    unittest.main()
