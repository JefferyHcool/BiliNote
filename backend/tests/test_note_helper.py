import importlib.util
import pathlib
import tempfile
import types
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "app" / "utils" / "note_helper.py"
spec = importlib.util.spec_from_file_location("note_helper", MODULE_PATH)
if spec is None or spec.loader is None:
    raise ImportError("note_helper module spec not found")
note_helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(note_helper)


class TestNoteHelper(unittest.TestCase):
    def test_prepend_source_link_adds_header_at_top(self):
        source_url = "https://www.bilibili.com/video/BV1xx411c7mD"
        markdown = "## 标题\n\n内容"

        result = note_helper.prepend_source_link(markdown, source_url)

        self.assertTrue(result.startswith(f"> 来源链接：{source_url}\n\n"))
        self.assertIn("## 标题", result)

    def test_prepend_source_link_does_not_duplicate_when_header_exists(self):
        source_url = "https://www.youtube.com/watch?v=abc123"
        markdown = f"> 来源链接：{source_url}\n\n## 标题\n\n内容"

        result = note_helper.prepend_source_link(markdown, source_url)

        self.assertEqual(result, markdown)

    def test_resolve_note_formats_format_list_only(self):
        formats = ["toc", "screenshot"]
        resolved, want_link, want_screenshot = note_helper.resolve_note_formats(formats)

        self.assertEqual(resolved, ["toc", "screenshot"])
        self.assertFalse(want_link)
        self.assertTrue(want_screenshot)

    def test_resolve_note_formats_merges_legacy_booleans_without_duplicates(self):
        resolved, want_link, want_screenshot = note_helper.resolve_note_formats(
            ["screenshot"], link=True, screenshot=True
        )

        self.assertEqual(resolved, ["screenshot", "link"])
        self.assertTrue(want_link)
        self.assertTrue(want_screenshot)

    def test_resolve_note_formats_does_not_mutate_input(self):
        original = ["toc"]
        resolved, _, _ = note_helper.resolve_note_formats(original, link=True)

        self.assertEqual(original, ["toc"])
        self.assertIsNot(resolved, original)

    def test_find_cached_video_by_audio_basename(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            audio = base / "BV1xx.mp3"
            video = base / "BV1xx.mp4"
            audio.write_bytes(b"audio")
            video.write_bytes(b"video")

            found = note_helper.find_cached_video(
                types.SimpleNamespace(file_path=str(audio), video_id="BV1xx", video_path=None)
            )

            self.assertEqual(found, video)

    def test_find_cached_video_by_video_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            audio = base / "uploaded.mp3"
            video = base / "BV1xx.mp4"
            audio.write_bytes(b"audio")
            video.write_bytes(b"video")

            found = note_helper.find_cached_video(
                types.SimpleNamespace(file_path=str(audio), video_id="BV1xx", video_path=None)
            )

            self.assertEqual(found, video)

    def test_find_cached_video_returns_none_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = pathlib.Path(tmp) / "BV1xx.mp3"
            audio.write_bytes(b"audio")

            found = note_helper.find_cached_video(
                types.SimpleNamespace(file_path=str(audio), video_id="BV1xx", video_path=None)
            )

            self.assertIsNone(found)


if __name__ == "__main__":
    unittest.main()
