"""Regression checks for the PATH growth reported in issue #468."""

import importlib.util
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


class FFmpegPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dotenv = types.ModuleType("dotenv")
        dotenv.load_dotenv = lambda *args, **kwargs: None
        logger = types.ModuleType("app.utils.logger")
        logger.get_logger = lambda name: types.SimpleNamespace(info=lambda *a: None)
        with patch.dict(sys.modules, {"dotenv": dotenv, "app.utils.logger": logger}):
            spec = importlib.util.spec_from_file_location(
                "ffmpeg_helper_under_test", Path(__file__).resolve().parents[1] / "ffmpeg_helper.py"
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        cls.check = staticmethod(module.check_ffmpeg_exists)

    def test_configured_directory_is_preferred_without_path_growth(self):
        configured = str(Path(__file__).resolve().parents[1])
        original_path = os.pathsep.join(["other", configured, "more"])
        with patch.dict(os.environ, {"FFMPEG_BIN_PATH": configured, "PATH": original_path}):
            with patch("subprocess.run") as run:
                for _ in range(1000):
                    self.assertTrue(self.check())
                self.assertEqual(os.environ["PATH"], os.pathsep.join([configured, "other", "more"]))
                self.assertEqual(run.call_count, 1000)

    def test_system_path_is_not_modified(self):
        original_path = os.pathsep.join(["one", "two"])
        with patch.dict(os.environ, {"PATH": original_path}, clear=True):
            with patch("subprocess.run"):
                for _ in range(1000):
                    self.assertTrue(self.check())
                self.assertEqual(os.environ["PATH"], original_path)


if __name__ == "__main__":
    unittest.main()
