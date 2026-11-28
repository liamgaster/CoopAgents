"""A packaged build must not keep its data inside the app folder."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from coopagents import config


class DataDirTest(unittest.TestCase):
    def test_a_packaged_app_uses_local_app_data(self):
        base = Path(tempfile.gettempdir()) / "coop-localappdata"
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(base)}):
            self.assertEqual(config.default_data_dir(), base / "CoopAgents")

    def test_a_source_checkout_keeps_data_in_the_repo(self):
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertEqual(config.default_data_dir(), config.PROJECT_ROOT / "data")

    def test_a_packaged_app_reads_dot_env_next_to_its_exe(self):
        exe = Path(tempfile.gettempdir()) / "CoopAgents.exe"
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(exe)):
            self.assertEqual(config.env_file(), exe.parent / ".env")


if __name__ == "__main__":
    unittest.main()
