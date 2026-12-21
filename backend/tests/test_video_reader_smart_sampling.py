import importlib.util
import io
import os
import pathlib
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from PIL import Image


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
    logger_mod.get_logger = lambda _name: shared_logger

    path_helper_mod = types.ModuleType("app.utils.path_helper")
    path_helper_mod.get_app_dir = lambda name: name

    ffmpeg_mod = types.ModuleType("ffmpeg")
    ffmpeg_mod.probe = lambda *_args, **_kwargs: {"format": {"duration": "0"}}

    ffmpeg_helper_mod = types.ModuleType("ffmpeg_helper")
    ffmpeg_helper_mod.resolve_ffmpeg_executable = lambda: None

    sys.modules["app"] = app_mod
    sys.modules["app.utils"] = utils_pkg
    sys.modules["app.utils.logger"] = logger_mod
    sys.modules["app.utils.path_helper"] = path_helper_mod
    sys.modules["ffmpeg"] = ffmpeg_mod
    sys.modules["ffmpeg_helper"] = ffmpeg_helper_mod


def _load_video_reader_module():
    """Load video_reader with ffmpeg and app-level deps stubbed out (real Pillow).

    Restores sys.modules afterwards so stubs never leak into other test files.
    """
    saved = dict(sys.modules)
    try:
        _install_stubs()
        root = pathlib.Path(__file__).resolve().parents[1]
        module_path = root / "app" / "utils" / "video_reader.py"
        spec = importlib.util.spec_from_file_location("video_reader_smart_sampling_sut", module_path)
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
LOGGER = video_reader_module.logger


def _distinct_jpeg(seed: int) -> bytes:
    """Real 90x80 JPEG with a random block pattern, so different seeds never collide."""
    cell = 10
    rng = random.Random(seed + 1000)
    img = Image.new("L", (9 * cell, 8 * cell))
    pixels = img.load()
    for row in range(8):
        for col in range(9):
            val = 240 if rng.randrange(2) else 20
            for dy in range(cell):
                for dx in range(cell):
                    pixels[col * cell + dx, row * cell + dy] = val
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _is_scene_cmd(cmd) -> bool:
    return any(isinstance(arg, str) and "select=" in arg for arg in cmd)


class FakeFfmpeg:
    """Records every ffmpeg call and serves both scene-detection and single-frame commands."""

    def __init__(self, frames=None, scene_stdout="", hw_scene=None, frame_error=None):
        self.frames = frames or {}
        self.sw_scene = (0, scene_stdout, "")
        self.hw_scene = hw_scene or (0, scene_stdout, "")
        self.frame_error = frame_error
        self.calls = []

    @property
    def scene_calls(self):
        return [c for c in self.calls if _is_scene_cmd(c)]

    @property
    def frame_calls(self):
        return [c for c in self.calls if not _is_scene_cmd(c)]

    def __call__(self, cmd, **_kwargs):
        self.calls.append(list(cmd))
        if _is_scene_cmd(cmd):
            code, out, err = self.hw_scene if "-hwaccel" in cmd else self.sw_scene
            return types.SimpleNamespace(returncode=code, stdout=out, stderr=err)
        output_path = next(arg for arg in cmd if isinstance(arg, str) and arg.endswith(".jpg"))
        match = re.search(r"frame_(\d+)_(\d{2})\.jpg$", output_path)
        sec = int(match.group(1)) * 60 + int(match.group(2))
        if self.frame_error is not None:
            self.frame_error(sec, output_path, cmd)
        with open(output_path, "wb") as f:
            f.write(self.frames[sec])
        return types.SimpleNamespace(returncode=0, stdout="", stderr=b"")


class _ReaderTestCase(unittest.TestCase):
    def setUp(self):
        VideoReader._reset_hwaccel_cache()
        self.addCleanup(VideoReader._reset_hwaccel_cache)
        LOGGER.infos.clear()
        LOGGER.warnings.clear()
        LOGGER.errors.clear()
        env_patch = patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("VIDEO_DHASH_THRESHOLD", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _reader(self, name="r", **kwargs):
        base = pathlib.Path(self.tmp.name)
        kwargs.setdefault("frame_interval", 1)
        kwargs.setdefault("frame_dir", str(base / f"{name}_frames"))
        kwargs.setdefault("grid_dir", str(base / f"{name}_grids"))
        return VideoReader(video_path=f"{name}.mp4", **kwargs)

    @staticmethod
    def _extract(reader, fake, duration, max_frames=100, platform="linux"):
        with patch.object(video_reader_module.sys, "platform", platform), \
                patch.object(video_reader_module.ffmpeg, "probe", return_value={"format": {"duration": str(duration)}}), \
                patch.object(video_reader_module.subprocess, "run", side_effect=fake):
            return reader.extract_frames(max_frames=max_frames)


def _names(paths):
    return [pathlib.Path(p).name for p in paths]


class TestDetectSceneCuts(_ReaderTestCase):
    def _detect(self, reader, run_side_effect, platform="linux"):
        with patch.object(video_reader_module.sys, "platform", platform), \
                patch.object(video_reader_module.subprocess, "run", side_effect=run_side_effect):
            return reader._detect_scene_cuts()

    def test_parses_pts_time_lines_into_sorted_unique_seconds(self):
        stdout = (
            "frame:12 pts:1234 pts_time:16.08\n"
            "lavfi.scene_score=0.420000\n"
            "frame:48 pts:4321 pts_time:8.40\n"
            "lavfi.scene_score=0.510000\n"
            "frame:96 pts:8640 pts_time:16.9\n"
        )
        cuts = self._detect(self._reader(), FakeFfmpeg(scene_stdout=stdout))
        self.assertEqual(cuts, [8, 16])

    def test_returns_empty_list_when_ffmpeg_raises(self):
        def _boom(*_args, **_kwargs):
            raise RuntimeError("ffmpeg crashed")

        self.assertEqual(self._detect(self._reader(), _boom), [])
        self.assertTrue(any("场景检测" in msg for msg in LOGGER.warnings))

    def test_logs_non_zero_software_exit(self):
        fake = FakeFfmpeg()
        fake.sw_scene = (1, "", "Invalid data found when processing input")

        self.assertEqual(self._detect(self._reader(), fake), [])
        self.assertTrue(any("exit=1" in msg and "Invalid data" in msg for msg in LOGGER.warnings))

    def test_passes_nokey_and_scale_filter(self):
        fake = FakeFfmpeg(scene_stdout="frame:0 pts_time:5.2\n")
        cuts = self._detect(self._reader(scene_threshold=0.25), fake)

        self.assertEqual(cuts, [5])
        self.assertEqual(len(fake.calls), 1)
        cmd = fake.calls[0]
        self.assertEqual(cmd[cmd.index("-skip_frame") + 1], "nokey")
        self.assertTrue(any("scale=320:-2,select='gt(scene,0.25)'" in arg for arg in cmd))


class TestPlanSceneTimestamps(unittest.TestCase):
    def test_always_includes_first_frame_and_respects_min_gap(self):
        self.assertEqual(VideoReader._plan_scene_timestamps([1, 2, 60], 120, 100, 10), [0, 60])

    def test_caps_at_max_frames(self):
        self.assertEqual(VideoReader._plan_scene_timestamps([5, 10, 20, 30], 100, 2, 1), [0, 5])

    def test_drops_cuts_beyond_duration(self):
        self.assertEqual(VideoReader._plan_scene_timestamps([5, 90], 60, 100, 1), [0, 5])

    def test_non_positive_max_frames_returns_empty(self):
        self.assertEqual(VideoReader._plan_scene_timestamps([5], 60, 0, 1), [])
        self.assertEqual(VideoReader._plan_scene_timestamps([5], 60, -3, 1), [])


class TestExtractFramesSampling(_ReaderTestCase):
    def test_smart_sampling_defaults_to_false_to_preserve_frame_interval(self):
        reader = self._reader(frame_interval=10)
        self.assertFalse(reader.smart_sampling)
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0), 10: _distinct_jpeg(1), 20: _distinct_jpeg(2)},
                          scene_stdout="frame:0 pts_time:4.0\n")

        paths = self._extract(reader, fake, duration=24)

        self.assertEqual(fake.scene_calls, [])
        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_10.jpg", "frame_00_20.jpg"])

    def test_uses_scene_timestamps_when_available(self):
        reader = self._reader(frame_interval=10, smart_sampling=True)
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0), 8: _distinct_jpeg(1), 16: _distinct_jpeg(2)},
                          scene_stdout="frame:0 pts_time:8.4\nlavfi.scene_score=0.51\nframe:1 pts_time:16.2\n")

        paths = self._extract(reader, fake, duration=24)

        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_08.jpg", "frame_00_16.jpg"])

    def test_falls_back_to_fixed_interval_when_no_scene_detected(self):
        reader = self._reader(frame_interval=10, smart_sampling=True)
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0), 10: _distinct_jpeg(1), 20: _distinct_jpeg(2)})

        paths = self._extract(reader, fake, duration=24)

        self.assertEqual(len(fake.scene_calls), 1)
        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_10.jpg", "frame_00_20.jpg"])

    def test_falls_back_when_single_intro_cut_leaves_only_first_frame(self):
        reader = self._reader(frame_interval=10, smart_sampling=True)
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0), 10: _distinct_jpeg(1), 20: _distinct_jpeg(2)},
                          scene_stdout="frame:0 pts_time:2.0\n")

        paths = self._extract(reader, fake, duration=24)

        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_10.jpg", "frame_00_20.jpg"])

    def test_long_video_with_only_intro_cut_falls_back_to_fixed_interval(self):
        """3600s video, single cut at 5s: planned=[0, 5] must not leave the remaining 3595s unsampled."""
        reader = self._reader(frame_interval=10, smart_sampling=True, dedupe_enabled=False)
        # min_gap = 5, so the 5s cut survives planning and yields two points
        self.assertEqual(VideoReader._plan_scene_timestamps([5], 3600, 1000, 5), [0, 5])
        expected = list(range(0, 3600, 10))
        payload = _distinct_jpeg(0)
        fake = FakeFfmpeg(frames={ts: payload for ts in expected}, scene_stdout="frame:0 pts_time:5.3\n")

        paths = self._extract(reader, fake, duration=3600, max_frames=1000)

        self.assertEqual(len(fake.scene_calls), 1)
        self.assertEqual(len(paths), 360)
        self.assertEqual(_names(paths), [f"frame_{ts // 60:02d}_{ts % 60:02d}.jpg" for ts in expected])
        self.assertEqual(_names(paths)[-1], "frame_59_50.jpg")
        self.assertTrue(any("回退固定间隔" in msg for msg in LOGGER.infos))

    def test_two_point_plan_with_large_unsampled_tail_falls_back(self):
        # min_expected = max(2, 600 // 600) = 2 is satisfied, but the last 535s (> 300s) would be unsampled
        reader = self._reader(frame_interval=30, smart_sampling=True, dedupe_enabled=False)
        expected = list(range(0, 600, 30))
        payload = _distinct_jpeg(0)
        fake = FakeFfmpeg(frames={ts: payload for ts in expected}, scene_stdout="frame:0 pts_time:65.0\n")

        paths = self._extract(reader, fake, duration=600)

        self.assertEqual(_names(paths), [f"frame_{ts // 60:02d}_{ts % 60:02d}.jpg" for ts in expected])

    def test_short_ppt_with_few_pages_keeps_scene_plan(self):
        # 60s, 5 pages: min_expected = 2, so the scene plan is not mistaken for poor coverage
        reader = self._reader(frame_interval=2, smart_sampling=True)
        cuts = [12, 24, 36, 48]
        fake = FakeFfmpeg(frames={ts: _distinct_jpeg(i) for i, ts in enumerate([0] + cuts)},
                          scene_stdout="".join(f"frame:{i} pts_time:{ts}.1\n" for i, ts in enumerate(cuts)))

        paths = self._extract(reader, fake, duration=60)

        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_12.jpg", "frame_00_24.jpg",
                                         "frame_00_36.jpg", "frame_00_48.jpg"])

    def test_long_video_with_enough_scene_cuts_keeps_scene_plan(self):
        # 3600s at frame_interval=2 needs at least 30 samples; 40 well-spread cuts satisfy it
        reader = self._reader(frame_interval=2, smart_sampling=True)
        cuts = [90 * k for k in range(1, 40)]
        planned = [0] + cuts
        fake = FakeFfmpeg(frames={ts: _distinct_jpeg(i) for i, ts in enumerate(planned)},
                          scene_stdout="".join(f"frame:{i} pts_time:{ts}.2\n" for i, ts in enumerate(cuts)))

        paths = self._extract(reader, fake, duration=3600)

        self.assertEqual(len(paths), 40)
        self.assertEqual(len(fake.frame_calls), 40)

    def test_single_scene_frame_kept_for_short_video(self):
        reader = self._reader(frame_interval=10, smart_sampling=True)
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0), 10: _distinct_jpeg(1)},
                          scene_stdout="frame:0 pts_time:1.2\n")

        paths = self._extract(reader, fake, duration=15)

        self.assertEqual(_names(paths), ["frame_00_00.jpg"])

    def test_fixed_interval_used_when_smart_sampling_disabled(self):
        reader = self._reader(frame_interval=10, smart_sampling=False)
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0), 10: _distinct_jpeg(1), 20: _distinct_jpeg(2)},
                          scene_stdout="frame:0 pts_time:8.0\n")

        paths = self._extract(reader, fake, duration=24)

        self.assertEqual(fake.scene_calls, [])
        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_10.jpg", "frame_00_20.jpg"])

    def test_non_positive_frame_interval_is_clamped(self):
        self.assertEqual(self._reader(frame_interval=0).frame_interval, 1)
        self.assertEqual(self._reader(frame_interval=-5).frame_interval, 1)

    def test_empty_plans_return_empty_without_spawning_ffmpeg(self):
        fake = FakeFfmpeg()
        self.assertEqual(self._extract(self._reader("zero"), fake, duration=0), [])
        self.assertEqual(self._extract(self._reader("nomax"), fake, duration=10, max_frames=0), [])
        self.assertEqual(fake.calls, [])

    def test_sub_second_video_samples_first_frame(self):
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0)})
        paths = self._extract(self._reader(frame_interval=5), fake, duration=0.6)
        self.assertEqual(_names(paths), ["frame_00_00.jpg"])


class TestFailurePropagation(_ReaderTestCase):
    def test_missing_ffmpeg_binary_fails_the_task(self):
        def _missing(*_args, **_kwargs):
            raise FileNotFoundError("ffmpeg")

        with self.assertRaises(ValueError) as ctx:
            self._extract(self._reader(), _missing, duration=3)
        self.assertIsInstance(ctx.exception.__cause__, FileNotFoundError)

    def test_all_frame_spawns_failing_raises_and_cleans_partial_files(self):
        def _fail(sec, output_path, _cmd):
            with open(output_path, "wb") as f:
                f.write(b"partial")
            raise subprocess.CalledProcessError(1, "ffmpeg", stderr=b"decode error")

        reader = self._reader()
        with self.assertRaises(ValueError):
            self._extract(reader, FakeFfmpeg(frame_error=_fail), duration=3)
        self.assertEqual(list(pathlib.Path(reader.frame_dir).glob("*.jpg")), [])
        self.assertTrue(any("decode error" in msg for msg in LOGGER.warnings))

    def test_timed_out_frame_is_skipped_and_partial_output_removed(self):
        def _timeout_on_second(sec, output_path, _cmd):
            if sec == 1:
                with open(output_path, "wb") as f:
                    f.write(b"partial")
                raise subprocess.TimeoutExpired("ffmpeg", 60)

        reader = self._reader()
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0), 1: _distinct_jpeg(1)}, frame_error=_timeout_on_second)

        paths = self._extract(reader, fake, duration=2)

        self.assertEqual(_names(paths), ["frame_00_00.jpg"])
        self.assertFalse(os.path.exists(os.path.join(reader.frame_dir, "frame_00_01.jpg")))
        self.assertTrue(any("超时" in msg for msg in LOGGER.warnings))


class TestDirectoryIsolationAndLongVideos(_ReaderTestCase):
    def _run(self, reader, fake, duration):
        with patch.object(video_reader_module.ffmpeg, "probe", return_value={"format": {"duration": str(duration)}}), \
                patch.object(video_reader_module.subprocess, "run", side_effect=fake):
            return reader.run()

    def test_two_concurrent_runs_overlap_without_interfering(self):
        """Both readers extract simultaneously; A cleans up while B is still extracting."""
        frames = {
            "a.mp4": {i: _distinct_jpeg(i) for i in range(4)},
            "b.mp4": {i: _distinct_jpeg(100 + i) for i in range(8)},
        }
        both_extracting = threading.Barrier(2, timeout=10)
        a_finished = threading.Event()

        def _run(cmd, **_kwargs):
            video = cmd[cmd.index("-i") + 1]
            output_path = next(arg for arg in cmd if isinstance(arg, str) and arg.endswith(".jpg"))
            sec = int(re.search(r"frame_(\d+)_(\d{2})\.jpg$", output_path).group(2))
            if sec == 0:
                both_extracting.wait()
            if video == "b.mp4" and sec == 7:
                self.assertTrue(a_finished.wait(timeout=10))
            with open(output_path, "wb") as f:
                f.write(frames[video][sec])
            return types.SimpleNamespace(returncode=0, stdout="", stderr=b"")

        def _fake_get_app_dir(name):
            path = os.path.join(self.tmp.name, name)
            os.makedirs(path, exist_ok=True)
            return path

        def _probe(path, **_kwargs):
            return {"format": {"duration": str(len(frames[path]))}}

        results = {}
        with patch.object(video_reader_module, "get_app_dir", side_effect=_fake_get_app_dir), \
                patch.object(video_reader_module.sys, "platform", "linux"), \
                patch.object(video_reader_module.ffmpeg, "probe", side_effect=_probe), \
                patch.object(video_reader_module.subprocess, "run", side_effect=_run):
            readers = {
                "a.mp4": VideoReader(video_path="a.mp4", grid_size=(2, 2), frame_interval=1,
                                     unit_width=64, unit_height=36),
                "b.mp4": VideoReader(video_path="b.mp4", grid_size=(2, 2), frame_interval=1,
                                     unit_width=64, unit_height=36, frame_dir="", grid_dir=""),
            }
            self.assertNotEqual(readers["a.mp4"].frame_dir, readers["b.mp4"].frame_dir)
            self.assertTrue(readers["b.mp4"]._owns_frame_dir and readers["b.mp4"]._owns_grid_dir)

            def _work(name):
                try:
                    results[name] = readers[name].run()
                except Exception as exc:  # pragma: no cover - surfaced by assertions below
                    results[name] = exc
                finally:
                    if name == "a.mp4":
                        a_finished.set()

            threads = [threading.Thread(target=_work, args=(name,)) for name in frames]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

        self.assertEqual(len(results["a.mp4"]), 1, results["a.mp4"])
        self.assertEqual(len(results["b.mp4"]), 2, results["b.mp4"])
        self.assertTrue(all(u.startswith("data:image/jpeg;base64,") for u in results["a.mp4"] + results["b.mp4"]))
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, "output_frames")), [])
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, "grid_output")), [])

    def test_partial_last_grid_is_retained_in_run(self):
        reader = self._reader(grid_size=(2, 2), unit_width=64, unit_height=36)
        fake = FakeFfmpeg(frames={i: _distinct_jpeg(i) for i in range(5)})

        urls = self._run(reader, fake, duration=5)

        self.assertEqual(len(urls), 2)
        grid_dir = pathlib.Path(reader.grid_dir)
        self.assertTrue((grid_dir / "grid_1.jpg").exists())
        self.assertTrue((grid_dir / "grid_2.jpg").exists())

    def test_external_subdirs_are_not_deleted(self):
        base = pathlib.Path(self.tmp.name)
        frame_dir = base / "ext_frames"
        grid_dir = base / "ext_grids"
        (frame_dir / "frame_nested_dir").mkdir(parents=True)
        (grid_dir / "grid_nested_dir").mkdir(parents=True)

        reader = self._reader(grid_size=(2, 2), unit_width=64, unit_height=36,
                              frame_dir=str(frame_dir), grid_dir=str(grid_dir))
        urls = self._run(reader, FakeFfmpeg(frames={0: _distinct_jpeg(0)}), duration=1)

        self.assertEqual(len(urls), 1)
        self.assertTrue((frame_dir / "frame_nested_dir").is_dir())
        self.assertTrue((grid_dir / "grid_nested_dir").is_dir())

    def test_long_video_over_100_minutes_sorts_and_draws_watermark(self):
        reader = self._reader(grid_size=(2, 2), frame_interval=60, unit_width=320, unit_height=180)
        frame_dir = pathlib.Path(reader.frame_dir)
        frame_dir.mkdir(parents=True, exist_ok=True)

        self.assertEqual(reader.format_time(6005), "100_05")
        self.assertEqual(reader.extract_time_from_filename("frame_100_05.jpg"), 6005)
        self.assertEqual(reader.extract_time_from_filename("frame_99_59.jpg"), 5999)

        (frame_dir / "frame_100_05.jpg").write_bytes(_distinct_jpeg(100))
        (frame_dir / "frame_99_59.jpg").write_bytes(_distinct_jpeg(99))
        (frame_dir / "frame_105_12.jpg").write_bytes(_distinct_jpeg(105))

        groups = reader.group_images()
        self.assertEqual(len(groups), 1)
        self.assertEqual(_names(groups[0]), ["frame_99_59.jpg", "frame_100_05.jpg", "frame_105_12.jpg"])

        # Confirm the 3-digit-minute timestamp is actually rendered onto the top-left corner
        reader_1x1 = self._reader("wm", grid_size=(1, 1), unit_width=320, unit_height=180,
                                  frame_dir=str(frame_dir), grid_dir=str(reader.grid_dir))
        plain = frame_dir / "no_timestamp.jpg"
        plain.write_bytes((frame_dir / "frame_100_05.jpg").read_bytes())
        marked_path = reader_1x1.concat_images([str(frame_dir / "frame_100_05.jpg")], "marked")
        unmarked_path = reader_1x1.concat_images([str(plain)], "unmarked")
        with Image.open(marked_path) as marked, Image.open(unmarked_path) as unmarked:
            box = (0, 0, 160, 60)
            pixel_diff = sum(
                abs(a - b)
                for pa, pb in zip(marked.crop(box).getdata(), unmarked.crop(box).getdata())
                for a, b in zip(pa, pb)
            )
        self.assertGreater(pixel_diff, 1000)


class TestFfmpegResolution(_ReaderTestCase):
    def test_uses_resolved_ffmpeg_and_sibling_ffprobe(self):
        bin_dir = pathlib.Path(self.tmp.name) / "ffbin"
        bin_dir.mkdir()
        ffmpeg_bin = bin_dir / "ffmpeg"
        ffmpeg_bin.write_bytes(b"")
        (bin_dir / "ffprobe").write_bytes(b"")
        reader = self._reader(smart_sampling=True)
        fake = FakeFfmpeg(frames={0: _distinct_jpeg(0)})

        with patch.object(video_reader_module, "resolve_ffmpeg_executable", return_value=str(ffmpeg_bin)), \
                patch.object(video_reader_module.ffmpeg, "probe", return_value={"format": {"duration": "1"}}) as probe, \
                patch.object(video_reader_module.subprocess, "run", side_effect=fake):
            paths = reader.extract_frames(max_frames=5)

        self.assertEqual(len(paths), 1)
        self.assertEqual(probe.call_args.kwargs["cmd"], str(bin_dir / "ffprobe"))
        self.assertTrue(fake.calls)
        self.assertTrue(all(cmd[0] == str(ffmpeg_bin) for cmd in fake.calls))

    def test_ffprobe_falls_back_to_path_lookup(self):
        with patch.object(video_reader_module, "resolve_ffmpeg_executable", return_value=None), \
                patch.object(video_reader_module.shutil, "which", return_value="/opt/ff/ffprobe"):
            self.assertEqual(VideoReader._resolve_ffprobe_bin(), "/opt/ff/ffprobe")
        with patch.object(video_reader_module, "resolve_ffmpeg_executable", return_value=None), \
                patch.object(video_reader_module.shutil, "which", return_value=None):
            self.assertEqual(VideoReader._resolve_ffprobe_bin(), "ffprobe")


class TestHwaccelCaching(_ReaderTestCase):
    SCENE_OUT = "frame:0 pts_time:8.1\nframe:1 pts_time:16.4\n"
    SCENE_FRAMES = {0: _distinct_jpeg(0), 8: _distinct_jpeg(1), 16: _distinct_jpeg(2)}

    def test_windows_hwaccel_failure_is_probed_once_and_cached(self):
        hw_calls = []
        sw_calls = []

        def _fail_hw(_sec, _output_path, cmd):
            if "-hwaccel" in cmd:
                hw_calls.append(cmd)
                # Sleep so concurrent workers would pile into hwaccel without the sync first-frame probe
                time.sleep(0.05)
                raise subprocess.CalledProcessError(1, cmd, stderr=b"d3d11va failed")
            sw_calls.append(cmd)

        fake = FakeFfmpeg(frames={i: _distinct_jpeg(i) for i in range(4)}, frame_error=_fail_hw)
        paths1 = self._extract(self._reader("v1"), fake, duration=4, platform="win32")
        self.assertEqual(len(paths1), 4)
        self.assertEqual(len(hw_calls), 1)
        self.assertEqual(len(sw_calls), 4)
        self.assertIs(VideoReader._hwaccel_available, False)

        paths2 = self._extract(self._reader("v2"), fake, duration=4, platform="win32")
        self.assertEqual(len(paths2), 4)
        self.assertEqual(len(hw_calls), 1)
        self.assertEqual(len(sw_calls), 8)

    def test_windows_hwaccel_success_is_cached_and_skips_software(self):
        fake = FakeFfmpeg(frames={i: _distinct_jpeg(i) for i in range(3)})
        paths = self._extract(self._reader(), fake, duration=3, platform="win32")

        self.assertEqual(len(paths), 3)
        self.assertEqual(len(fake.frame_calls), 3)
        self.assertTrue(all("-hwaccel" in c for c in fake.frame_calls))
        self.assertIs(VideoReader._hwaccel_available, True)

    def test_scene_detection_hwaccel_failure_caches_for_frame_extraction(self):
        fake = FakeFfmpeg(frames=self.SCENE_FRAMES, scene_stdout=self.SCENE_OUT, hw_scene=(1, "", "d3d11va failed"))

        paths = self._extract(self._reader(frame_interval=10, smart_sampling=True), fake, duration=20, platform="win32")

        self.assertEqual(_names(paths), ["frame_00_00.jpg", "frame_00_08.jpg", "frame_00_16.jpg"])
        hw_calls = [c for c in fake.calls if "-hwaccel" in c]
        self.assertEqual(len(hw_calls), 1)
        self.assertEqual(len(fake.calls), 5)  # 1 failed hw scene + 1 sw scene + 3 sw frames
        self.assertIs(VideoReader._hwaccel_available, False)

    def test_hwaccel_not_blamed_when_software_also_fails(self):
        fake = FakeFfmpeg(hw_scene=(1, "", "bad input"))
        fake.sw_scene = (1, "", "bad input")

        with patch.object(video_reader_module.sys, "platform", "win32"), \
                patch.object(video_reader_module.subprocess, "run", side_effect=fake):
            self.assertEqual(self._reader()._detect_scene_cuts(), [])
        self.assertIsNone(VideoReader._hwaccel_available)

    def test_non_windows_never_uses_hwaccel(self):
        fake = FakeFfmpeg(frames=self.SCENE_FRAMES, scene_stdout=self.SCENE_OUT)

        self._extract(self._reader(frame_interval=10, smart_sampling=True), fake, duration=20, platform="darwin")

        self.assertTrue(all("-hwaccel" not in cmd for cmd in fake.calls))
        self.assertIsNone(VideoReader._hwaccel_available)


if __name__ == "__main__":
    unittest.main()
