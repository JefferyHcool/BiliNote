"""原片截图后处理回归测试（隔离加载 app.services.note，不依赖重型运行时依赖）。"""
import importlib.util
import json
import pathlib
import sys
import types


ROOT = pathlib.Path(__file__).resolve().parents[1]


class _Logger:
    def __init__(self):
        self.warnings = []

    def info(self, *_args, **_kwargs):
        pass

    def warning(self, message, *_args, **_kwargs):
        self.warnings.append(str(message))

    def error(self, *_args, **_kwargs):
        pass


def _stub(monkeypatch, name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _load_real(name, relative_path):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _load_note_module(monkeypatch):
    note_helper = _load_real("note_helper_real", "app/utils/note_helper.py")
    screenshot_marker = _load_real("screenshot_marker_real", "app/utils/screenshot_marker.py")

    _stub(monkeypatch, "fastapi", HTTPException=type("HTTPException", (Exception,), {}))
    _stub(monkeypatch, "pydantic", HttpUrl=type("HttpUrl", (), {}))
    _stub(monkeypatch, "dotenv", load_dotenv=lambda: None)

    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    _stub(monkeypatch, "app")
    _stub(monkeypatch, "app.downloaders")
    for module_name, class_name in [
        ("app.downloaders.base", "Downloader"),
        ("app.downloaders.bilibili_downloader", "BilibiliDownloader"),
        ("app.downloaders.douyin_downloader", "DouyinDownloader"),
        ("app.downloaders.local_downloader", "LocalDownloader"),
        ("app.downloaders.youtube_downloader", "YoutubeDownloader"),
    ]:
        _stub(monkeypatch, module_name, **{class_name: object})

    _stub(monkeypatch, "app.db")
    _stub(
        monkeypatch,
        "app.db.video_task_dao",
        delete_task_by_video=lambda **_kwargs: 0,
        insert_video_task=lambda **_kwargs: None,
    )
    _stub(monkeypatch, "app.enmus")
    _stub(monkeypatch, "app.enmus.exception", NoteErrorEnum=object, ProviderErrorEnum=object)
    _stub(
        monkeypatch,
        "app.enmus.task_status_enums",
        TaskStatus=types.SimpleNamespace(
            PARSING="PARSING",
            DOWNLOADING="DOWNLOADING",
            TRANSCRIBING="TRANSCRIBING",
            SUMMARIZING="SUMMARIZING",
            SAVING="SAVING",
            SUCCESS="SUCCESS",
            FAILED="FAILED",
        ),
    )
    _stub(
        monkeypatch,
        "app.enmus.note_enums",
        DownloadQuality=types.SimpleNamespace(medium="medium"),
    )
    _stub(monkeypatch, "app.exceptions")
    _stub(monkeypatch, "app.exceptions.note", NoteError=type("NoteError", (Exception,), {}))
    _stub(monkeypatch, "app.exceptions.provider", ProviderError=type("ProviderError", (Exception,), {}))
    _stub(monkeypatch, "app.gpt")
    _stub(monkeypatch, "app.gpt.base", GPT=object)
    _stub(monkeypatch, "app.gpt.gpt_factory", GPTFactory=object)
    _stub(monkeypatch, "app.models")
    _stub(monkeypatch, "app.models.audio_model", AudioDownloadResult=_Obj)
    _stub(monkeypatch, "app.models.gpt_model", GPTSource=_Obj)
    _stub(monkeypatch, "app.models.model_config", ModelConfig=object)
    _stub(monkeypatch, "app.models.notes_model", AudioDownloadResult=_Obj, NoteResult=_Obj)
    _stub(monkeypatch, "app.models.transcriber_model", TranscriptResult=_Obj, TranscriptSegment=_Obj)
    _stub(monkeypatch, "app.services")
    _stub(monkeypatch, "app.services.constant", SUPPORT_PLATFORM_MAP={})
    _stub(monkeypatch, "app.services.provider", ProviderService=object)
    _stub(monkeypatch, "app.transcriber")
    _stub(monkeypatch, "app.transcriber.base", Transcriber=object)
    _stub(
        monkeypatch,
        "app.transcriber.transcriber_provider",
        get_transcriber=lambda **_kwargs: None,
        _transcribers={},
    )
    _stub(monkeypatch, "app.utils")
    _stub(
        monkeypatch,
        "app.utils.note_helper",
        replace_content_markers=note_helper.replace_content_markers,
        prepend_source_link=note_helper.prepend_source_link,
        resolve_note_formats=note_helper.resolve_note_formats,
        find_cached_video=note_helper.find_cached_video,
    )
    _stub(
        monkeypatch,
        "app.utils.screenshot_marker",
        extract_screenshot_timestamps=screenshot_marker.extract_screenshot_timestamps,
    )
    _stub(monkeypatch, "app.utils.status_code", StatusCode=object)

    def _unpatched_generate_screenshot(*_args, **_kwargs):
        raise AssertionError("generate_screenshot should be patched by the test")

    _stub(monkeypatch, "app.utils.video_helper", generate_screenshot=_unpatched_generate_screenshot)
    _stub(monkeypatch, "app.utils.video_reader", VideoReader=object)

    logger = _Logger()
    _stub(monkeypatch, "app.utils.logger", get_logger=lambda _name: logger)

    spec = importlib.util.spec_from_file_location("note_service_under_test", ROOT / "app/services/note.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "logger", logger)
    module._test_logger = logger
    return module


def _make_generator(module):
    generator = module.NoteGenerator.__new__(module.NoteGenerator)
    generator.video_path = None
    generator.video_img_urls = []
    return generator


def test_insert_screenshots_continues_after_single_failure(monkeypatch, tmp_path):
    module = _load_note_module(monkeypatch)
    generator = _make_generator(module)
    calls = []

    def fake_generate_screenshot(video_path, output_dir, ts, idx):
        calls.append((ts, idx))
        if idx == 0:
            raise RuntimeError("ffmpeg failed")
        shot = tmp_path / f"shot_{idx}.jpg"
        shot.write_bytes(b"jpg")
        return str(shot)

    monkeypatch.setattr(module, "generate_screenshot", fake_generate_screenshot)
    markdown = "开头\n*Screenshot-[00:10]\n中间\n*Screenshot-[00:20]\n结尾"

    result = generator._insert_screenshots(markdown, tmp_path / "video.mp4")

    assert isinstance(result, str)
    assert "*Screenshot-[00:10]" in result
    assert "![](/static/screenshots/shot_1.jpg)" in result
    assert "*Screenshot-[00:20]" not in result
    assert calls == [(10, 0), (20, 1)]


def test_post_process_uses_cached_video_when_video_path_missing(monkeypatch, tmp_path):
    module = _load_note_module(monkeypatch)
    generator = _make_generator(module)
    audio = tmp_path / "BV1xx.mp3"
    video = tmp_path / "BV1xx.mp4"
    audio.write_bytes(b"audio")
    video.write_bytes(b"video")
    audio_meta = types.SimpleNamespace(file_path=str(audio), video_id="BV1xx", video_path=None)
    seen_video_paths = []

    def fake_generate_screenshot(video_path, output_dir, ts, idx):
        seen_video_paths.append(video_path)
        shot = tmp_path / "frame.jpg"
        shot.write_bytes(b"jpg")
        return str(shot)

    monkeypatch.setattr(module, "generate_screenshot", fake_generate_screenshot)

    result = generator._post_process_markdown(
        markdown="A *Screenshot-[00:05] B",
        video_path=None,
        formats=["screenshot"],
        audio_meta=audio_meta,
        platform="bilibili",
    )

    assert [pathlib.Path(p) for p in seen_video_paths] == [video]
    assert "![](/static/screenshots/frame.jpg)" in result
    assert "*Screenshot-[00:05]" not in result


def test_post_process_skips_screenshot_with_warning_when_video_missing(monkeypatch, tmp_path):
    module = _load_note_module(monkeypatch)
    generator = _make_generator(module)
    audio = tmp_path / "BV1xx.mp3"
    audio.write_bytes(b"audio")
    audio_meta = types.SimpleNamespace(file_path=str(audio), video_id="BV1xx", video_path=None)

    result = generator._post_process_markdown(
        markdown="A *Screenshot-[00:05] B",
        video_path=None,
        formats=["screenshot"],
        audio_meta=audio_meta,
        platform="bilibili",
    )

    assert result == "A *Screenshot-[00:05] B"
    assert any("跳过原片截图插入" in message for message in module._test_logger.warnings)


def test_download_media_cache_hit_restores_video_and_grids(monkeypatch, tmp_path):
    module = _load_note_module(monkeypatch)
    generator = _make_generator(module)
    generator._update_status = lambda *_args, **_kwargs: None

    audio = tmp_path / "BV1xx.mp3"
    video = tmp_path / "BV1xx.mp4"
    audio.write_bytes(b"audio")
    video.write_bytes(b"video")
    cache_file = tmp_path / "task123_audio.json"
    cache_file.write_text(
        json.dumps(
            {
                "file_path": str(audio),
                "title": "demo",
                "duration": 1,
                "cover_url": "",
                "platform": "bilibili",
                "video_id": "BV1xx",
                "raw_info": {},
                "video_path": None,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    reader_calls = []

    class FakeVideoReader:
        def __init__(self, **kwargs):
            reader_calls.append(kwargs)

        def run(self):
            return ["/static/screenshots/grid_1.jpg"]

    monkeypatch.setattr(module, "VideoReader", FakeVideoReader)

    class DummyDownloader:
        def download_video(self, _url):
            raise AssertionError("cache hit should reuse the already downloaded video")

    audio_meta = generator._download_media(
        downloader=DummyDownloader(),
        video_url="https://www.bilibili.com/video/BV1xx",
        quality=None,
        audio_cache_file=cache_file,
        status_phase="DOWNLOADING",
        platform="bilibili",
        output_path=None,
        screenshot=True,
        video_understanding=False,
        video_interval=6,
        grid_size=[],
    )

    assert audio_meta.video_id == "BV1xx"
    assert generator.video_path == video
    assert generator.video_img_urls == ["/static/screenshots/grid_1.jpg"]
    assert len(reader_calls) == 1
    assert pathlib.Path(reader_calls[0]["video_path"]) == video
    assert reader_calls[0]["grid_size"] == (2, 2)
