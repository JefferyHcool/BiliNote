import importlib.util
import io
import os
import pathlib
import re
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont


def _install_stubs():
    app_mod = types.ModuleType("app")
    app_mod.__path__ = []
    utils_pkg = types.ModuleType("app.utils")
    utils_pkg.__path__ = []

    logger_mod = types.ModuleType("app.utils.logger")

    class _Logger:
        def __init__(self):
            self.infos = []
            self.warnings = []
            self.errors = []

        def info(self, msg, *_args, **_kwargs):
            self.infos.append(msg)

        def warning(self, msg, *_args, **_kwargs):
            self.warnings.append(msg)

        def error(self, msg, *_args, **_kwargs):
            self.errors.append(msg)

    shared_logger = _Logger()

    def _get_logger(_name):
        return shared_logger

    logger_mod.get_logger = _get_logger

    path_helper_mod = types.ModuleType("app.utils.path_helper")
    ffmpeg_mod = types.ModuleType("ffmpeg")

    def _get_app_dir(name):
        return name

    path_helper_mod.get_app_dir = _get_app_dir
    ffmpeg_mod.probe = lambda *_args, **_kwargs: {"format": {"duration": "0"}}

    sys.modules["app"] = app_mod
    sys.modules["app.utils"] = utils_pkg
    sys.modules["ffmpeg"] = ffmpeg_mod
    sys.modules["app.utils.logger"] = logger_mod
    sys.modules["app.utils.path_helper"] = path_helper_mod


def _load_video_reader_module():
    """Load video_reader with ffmpeg and app-level deps stubbed out (using real Pillow).

    Restores sys.modules after loading so stubs never leak into other test files.
    """
    saved = dict(sys.modules)
    try:
        _install_stubs()
        root = pathlib.Path(__file__).resolve().parents[1]
        module_path = root / "app" / "utils" / "video_reader.py"
        spec = importlib.util.spec_from_file_location("video_reader_dedupe_sut", module_path)
        if spec is None or spec.loader is None:
            raise ImportError("video_reader module spec not found")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
        for name in list(sys.modules):
            if name not in saved:
                del sys.modules[name]


video_reader_module = _load_video_reader_module()
VideoReader = video_reader_module.VideoReader

# 5 pages sharing one template (title bar + 4 bullets); only the text differs.
DECK = [
    ("Chapter 1  Risk management overview", ["Basic concepts and goals of risk management", "Enterprise-wide risk framework",
                                             "Three lines of defence", "Risk appetite and limits"]),
    ("Chapter 2  Credit risk", ["Obligor rating and facility rating", "Estimating PD and LGD",
                                "Approval workflow and concentration", "NPL classification and provisioning"]),
    ("Chapter 3  Market risk", ["Duration and repricing gap analysis", "Measuring FX exposure",
                                "Value at risk and backtesting", "Trading book versus banking book"]),
    ("Chapter 4  Operational risk", ["Loss event taxonomy", "Monitoring key risk indicators",
                                     "Loss data and scenario analysis", "Business continuity requirements"]),
    ("Chapter 5  Capital management", ["CET1 components and deductions", "Three approaches to RWA",
                                       "Leverage ratio and remediation", "Capital planning and ICAAP"]),
]


def _make_text_slide(title: str, bullets: list[str], quality: int = 90) -> bytes:
    """Render a real 1920x1080 text slide as JPEG bytes."""
    try:
        title_font = ImageFont.load_default(size=64)
        body_font = ImageFont.load_default(size=40)
        img = Image.new("RGB", (1920, 1080), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, 0, 1920, 160], fill=(20, 60, 140))
        draw.text((80, 40), title, fill="white", font=title_font)
        for i, bullet in enumerate(bullets):
            draw.text((120, 240 + i * 110), "- " + bullet, fill="black", font=body_font)
    except TypeError:  # Pillow < 10.1 has no sized default font: draw small and upscale
        small = Image.new("RGB", (384, 216), "white")
        draw = ImageDraw.Draw(small)
        font = ImageFont.load_default()
        draw.rectangle([0, 0, 384, 32], fill=(20, 60, 140))
        draw.text((16, 8), title, fill="white", font=font)
        for i, bullet in enumerate(bullets):
            draw.text((24, 48 + i * 22), "- " + bullet, fill="black", font=font)
        img = small.resize((1920, 1080), Image.Resampling.NEAREST)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _make_fake_ffmpeg_runner(frames_by_second):
    def _runner(cmd, check=True, **_kwargs):
        output_path = next((arg for arg in cmd if isinstance(arg, str) and arg.endswith(".jpg")), None)
        if output_path is None:
            raise AssertionError("Output path not found in ffmpeg cmd")
        match = re.search(r"frame_(\d+)_(\d{2})\.jpg$", output_path)
        if match is None:
            raise AssertionError("Unexpected output path")
        sec = int(match.group(1)) * 60 + int(match.group(2))
        payload = frames_by_second[sec]
        with open(output_path, "wb") as f:
            f.write(payload)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    return _runner


def _names(paths):
    return [pathlib.Path(p).name for p in paths]


class TestVideoReaderDeduplicateFrames(unittest.TestCase):
    def setUp(self):
        VideoReader._reset_hwaccel_cache()
        video_reader_module.logger.infos.clear()
        video_reader_module.logger.warnings.clear()
        video_reader_module.logger.errors.clear()
        # A developer's .env may define VIDEO_DHASH_THRESHOLD; tests must not depend on it.
        env_patch = patch.dict(os.environ, {})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("VIDEO_DHASH_THRESHOLD", None)

    def tearDown(self):
        VideoReader._reset_hwaccel_cache()

    def _extract(self, reader, frames, duration):
        with patch.object(video_reader_module.ffmpeg, "probe", return_value={"format": {"duration": str(duration)}}), \
                patch.object(video_reader_module.subprocess, "run", side_effect=_make_fake_ffmpeg_runner(frames)):
            return reader.extract_frames(max_frames=100)

    def test_legacy_64bit_dhash_cannot_tell_these_slides_apart(self):
        """Guards the fixture itself: the old 8x8 dHash with threshold 3 drops pages of this deck."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            hashes = []
            for i, (title, bullets) in enumerate(DECK):
                path = os.path.join(tmp_dir, f"s{i}.jpg")
                with open(path, "wb") as f:
                    f.write(_make_text_slide(title, bullets))
                hashes.append(VideoReader._calculate_dhash(path, hash_size=8))
        adjacent = [(hashes[i] ^ hashes[i + 1]).bit_count() for i in range(len(hashes) - 1)]
        self.assertTrue(any(d <= 3 for d in adjacent), adjacent)

    def test_default_dedupe_is_exact_and_keeps_every_text_slide(self):
        frames = {}
        for i, (title, bullets) in enumerate(DECK):
            payload = _make_text_slide(title, bullets)
            frames[2 * i] = payload
            frames[2 * i + 1] = payload  # the same page sampled twice
        with tempfile.TemporaryDirectory() as tmp_dir:
            reader = VideoReader(
                video_path="deck.mp4",
                frame_interval=1,
                frame_dir=str(pathlib.Path(tmp_dir) / "frames"),
                grid_dir=str(pathlib.Path(tmp_dir) / "grids"),
            )
            self.assertIsNone(reader.dhash_threshold)
            paths = self._extract(reader, frames, duration=10)
            self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_02.jpg", "frame_00_04.jpg",
                                             "frame_00_06.jpg", "frame_00_08.jpg"])
            # Dropped duplicates are removed from disk
            self.assertFalse((pathlib.Path(tmp_dir) / "frames" / "frame_00_01.jpg").exists())

    def test_opt_in_dhash_keeps_text_slides_and_drops_reencoded_duplicates(self):
        frames = {
            0: _make_text_slide(*DECK[0]),
            1: _make_text_slide(*DECK[0], quality=85),  # same page, different JPEG bytes
            2: _make_text_slide(*DECK[1]),
            3: _make_text_slide(*DECK[2]),
            4: _make_text_slide(*DECK[3]),
            5: _make_text_slide(*DECK[4]),
            6: _make_text_slide(*DECK[4], quality=85),
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            reader = VideoReader(
                video_path="deck.mp4",
                frame_interval=1,
                dhash_threshold=10,
                frame_dir=str(pathlib.Path(tmp_dir) / "frames"),
                grid_dir=str(pathlib.Path(tmp_dir) / "grids"),
            )
            paths = self._extract(reader, frames, duration=7)
        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_02.jpg", "frame_00_03.jpg",
                                         "frame_00_04.jpg", "frame_00_05.jpg"])

    def test_dhash_threshold_from_env_and_constructor(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            def make(**kwargs):
                return VideoReader(video_path="dummy.mp4", frame_dir=tmp_dir, grid_dir=tmp_dir, **kwargs)

            self.assertIsNone(make().dhash_threshold)
            with patch.dict(os.environ, {"VIDEO_DHASH_THRESHOLD": "  "}):
                self.assertIsNone(make().dhash_threshold)
            with patch.dict(os.environ, {"VIDEO_DHASH_THRESHOLD": "2"}):
                self.assertEqual(make().dhash_threshold, 2)
                # Explicit constructor argument overrides env var
                self.assertEqual(make(dhash_threshold=0).dhash_threshold, 0)
            self.assertEqual(make(dhash_threshold="5").dhash_threshold, 5)
            self.assertEqual(video_reader_module.logger.warnings, [])

    def test_invalid_dhash_threshold_warns_and_falls_back_to_exact_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            def make(**kwargs):
                return VideoReader(video_path="dummy.mp4", frame_dir=tmp_dir, grid_dir=tmp_dir, **kwargs)

            for raw in ("not-an-int", "-1", "2.5"):
                video_reader_module.logger.warnings.clear()
                with patch.dict(os.environ, {"VIDEO_DHASH_THRESHOLD": raw}):
                    self.assertIsNone(make().dhash_threshold, raw)
                self.assertEqual(len(video_reader_module.logger.warnings), 1, raw)
                self.assertIn("VIDEO_DHASH_THRESHOLD", video_reader_module.logger.warnings[0])

            for value in (-1, True, "abc", 2.5):
                video_reader_module.logger.warnings.clear()
                self.assertIsNone(make(dhash_threshold=value).dhash_threshold, value)
                self.assertEqual(len(video_reader_module.logger.warnings), 1, value)

            video_reader_module.logger.warnings.clear()
            with patch.dict(os.environ, {"VIDEO_DHASH_THRESHOLD": "99999"}):
                self.assertIsNone(make().dhash_threshold)
            self.assertEqual(len(video_reader_module.logger.warnings), 1)

            # The upper bound itself is still accepted
            video_reader_module.logger.warnings.clear()
            self.assertEqual(make(dhash_threshold=VideoReader.DHASH_BITS).dhash_threshold, VideoReader.DHASH_BITS)
            self.assertEqual(video_reader_module.logger.warnings, [])

    def test_out_of_range_dhash_threshold_falls_back_to_exact_md5_dedupe(self):
        """Clamping 2000 to 1024 would treat every pair of frames as duplicates and keep only the first one."""
        frames = {
            0: _make_text_slide(*DECK[0]),
            1: _make_text_slide(*DECK[0]),  # byte-identical repeat: dropped by MD5
            2: _make_text_slide(*DECK[1]),
            3: _make_text_slide(*DECK[1], quality=85),  # same page, different bytes: kept by exact dedupe
            4: _make_text_slide(*DECK[2]),
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            reader = VideoReader(
                video_path="deck.mp4",
                frame_interval=1,
                dhash_threshold=2000,
                frame_dir=str(pathlib.Path(tmp_dir) / "frames"),
                grid_dir=str(pathlib.Path(tmp_dir) / "grids"),
            )
            self.assertIsNone(reader.dhash_threshold)
            self.assertEqual(len(video_reader_module.logger.warnings), 1)
            self.assertIn("dhash_threshold=2000", video_reader_module.logger.warnings[0])
            with patch.object(VideoReader, "_calculate_dhash", side_effect=AssertionError("dHash must not be used")):
                paths = self._extract(reader, frames, duration=5)
        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_02.jpg", "frame_00_03.jpg", "frame_00_04.jpg"])

    def test_unreadable_frame_is_dropped_with_warning_in_dhash_mode(self):
        frames = {0: _make_text_slide(*DECK[0]), 1: b"not-a-jpeg", 2: _make_text_slide(*DECK[1])}
        with tempfile.TemporaryDirectory() as tmp_dir:
            frame_dir = pathlib.Path(tmp_dir) / "frames"
            reader = VideoReader(
                video_path="dummy.mp4",
                frame_interval=1,
                dhash_threshold=5,
                frame_dir=str(frame_dir),
                grid_dir=str(pathlib.Path(tmp_dir) / "grids"),
            )
            paths = self._extract(reader, frames, duration=3)
            self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_02.jpg"])
            self.assertFalse((frame_dir / "frame_00_01.jpg").exists())
        self.assertEqual(len(video_reader_module.logger.warnings), 1)
        self.assertIn("frame_00_01.jpg", video_reader_module.logger.warnings[0])

    def test_corrupt_frame_is_skipped_by_run_instead_of_failing_the_task(self):
        frames = {0: _make_text_slide(*DECK[0]), 1: b"\xff\xd8\xff-truncated", 2: _make_text_slide(*DECK[1])}
        with tempfile.TemporaryDirectory() as tmp_dir:
            reader = VideoReader(
                video_path="dummy.mp4",
                grid_size=(2, 2),
                frame_interval=1,
                unit_width=64,
                unit_height=36,
                frame_dir=str(pathlib.Path(tmp_dir) / "frames"),
                grid_dir=str(pathlib.Path(tmp_dir) / "grids"),
            )
            with patch.object(video_reader_module.ffmpeg, "probe", return_value={"format": {"duration": "3"}}), \
                    patch.object(video_reader_module.subprocess, "run", side_effect=_make_fake_ffmpeg_runner(frames)):
                urls = reader.run()
        self.assertEqual(len(urls), 1)
        self.assertTrue(any("frame_00_01.jpg" in msg for msg in video_reader_module.logger.warnings))

    def test_group_of_only_corrupt_frames_is_skipped(self):
        frames = {0: _make_text_slide(*DECK[0]), 1: b"broken-1", 2: b"broken-2"}
        with tempfile.TemporaryDirectory() as tmp_dir:
            reader = VideoReader(
                video_path="dummy.mp4",
                grid_size=(1, 1),
                frame_interval=1,
                unit_width=64,
                unit_height=36,
                frame_dir=str(pathlib.Path(tmp_dir) / "frames"),
                grid_dir=str(pathlib.Path(tmp_dir) / "grids"),
            )
            with patch.object(video_reader_module.ffmpeg, "probe", return_value={"format": {"duration": "3"}}), \
                    patch.object(video_reader_module.subprocess, "run", side_effect=_make_fake_ffmpeg_runner(frames)):
                urls = reader.run()
            self.assertEqual(len(urls), 1)
            self.assertEqual(sorted(os.listdir(pathlib.Path(tmp_dir) / "grids")), ["grid_1.jpg"])

    def test_dedupe_disabled_keeps_identical_frames(self):
        payload = _make_text_slide(*DECK[0])
        with tempfile.TemporaryDirectory() as tmp_dir:
            reader = VideoReader(
                video_path="dummy.mp4",
                frame_interval=1,
                dedupe_enabled=False,
                frame_dir=str(pathlib.Path(tmp_dir) / "frames"),
                grid_dir=str(pathlib.Path(tmp_dir) / "grids"),
            )
            paths = self._extract(reader, {0: payload, 1: payload}, duration=2)
        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_01.jpg"])


if __name__ == "__main__":
    unittest.main()
