"""Cookie refresh and temporary-file cleanup for the Bilibili downloader."""
import importlib.util
import pathlib
import sys
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "app" / "downloaders" / "bilibili_downloader.py"


def _stub(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module


class _Downloader:
    def __init__(self):
        self.cache_data = "/tmp"


class _AudioDownloadResult:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FakeCookieConfigManager:
    cookie = None

    def __init__(self, *args, **kwargs):
        pass

    def get(self, platform):
        return type(self).cookie


def _load_downloader():
    saved = dict(sys.modules)
    try:
        _stub("app")
        _stub("app.downloaders")
        _stub("app.models")
        _stub("app.services")
        _stub("app.utils")
        _stub(
            "app.downloaders.base",
            Downloader=_Downloader,
            DownloadQuality=str,
            QUALITY_MAP={},
            YDL_RETRY_OPTS={"retries": 3, "fragment_retries": 3, "socket_timeout": 30},
        )
        _stub("app.downloaders.bilibili_dm_patch", apply_bilibili_dm_img_patch=lambda: None)
        _stub("app.downloaders.bilibili_subtitle", BilibiliSubtitleFetcher=object)
        _stub("app.models.notes_model", AudioDownloadResult=_AudioDownloadResult)
        _stub("app.models.transcriber_model", TranscriptResult=object, TranscriptSegment=object)
        _stub(
            "app.services.cookie_manager",
            CookieConfigManager=_FakeCookieConfigManager,
        )
        _stub("app.utils.path_helper", get_data_dir=lambda: "/tmp")
        _stub("app.utils.url_parser", extract_video_id=lambda url, platform: "vid")

        spec = importlib.util.spec_from_file_location("bilibili_downloader", MODULE_PATH)
        if spec is None or spec.loader is None:
            raise ImportError("bilibili_downloader module spec not found")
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


class _CookieCapturingYoutubeDL:
    captured_opts = None
    cookie_text = None

    def __init__(self, opts):
        type(self).captured_opts = opts
        self.opts = opts
        cookiefile = opts.get("cookiefile")
        type(self).cookie_text = (
            pathlib.Path(cookiefile).read_text(encoding="utf-8")
            if cookiefile
            else None
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def extract_info(self, url, download=True):
        if download:
            output = self.opts["outtmpl"] % {"id": "vid", "ext": "mp4"}
            pathlib.Path(output).write_bytes(b"")
        return {
            "id": "vid",
            "title": "example",
            "duration": 1,
            "thumbnail": None,
            "tags": [],
        }


class BilibiliCookieTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_downloader()
        cls.real_ydl = cls.module.yt_dlp.YoutubeDL

    @classmethod
    def tearDownClass(cls):
        cls.module.yt_dlp.YoutubeDL = cls.real_ydl

    def setUp(self):
        _FakeCookieConfigManager.cookie = None
        self.module.yt_dlp.YoutubeDL = _CookieCapturingYoutubeDL
        _CookieCapturingYoutubeDL.captured_opts = None
        _CookieCapturingYoutubeDL.cookie_text = None

    def tearDown(self):
        self.module.yt_dlp.YoutubeDL = self.real_ydl

    def test_download_reads_the_current_cookie_and_cleans_up(self):
        _FakeCookieConfigManager.cookie = "SESSDATA=first"
        downloader = self.module.BilibiliDownloader()

        # The downloader is created once at startup; a cookie saved afterwards
        # must be used by the next download and its temp file must be removed.
        _FakeCookieConfigManager.cookie = "SESSDATA=second"
        downloader.download("https://www.bilibili.com/video/BV1test", output_dir="/tmp")
        self.assertIn("\tSESSDATA\tsecond", _CookieCapturingYoutubeDL.cookie_text)
        self.assertNotIn("\tSESSDATA\tfirst", _CookieCapturingYoutubeDL.cookie_text)
        cookiefile = _CookieCapturingYoutubeDL.captured_opts.get("cookiefile")
        self.assertTrue(cookiefile)
        self.assertFalse(pathlib.Path(cookiefile).exists())

    def test_download_video_also_refreshes_and_removes_the_cookie(self):
        _FakeCookieConfigManager.cookie = "SESSDATA=video"
        downloader = self.module.BilibiliDownloader()
        with tempfile.TemporaryDirectory() as output_dir:
            path = downloader.download_video(
                "https://www.bilibili.com/video/BV1test", output_dir=output_dir
            )
            self.assertTrue(path.endswith("vid.mp4"))
        self.assertIn("\tSESSDATA\tvideo", _CookieCapturingYoutubeDL.cookie_text)
        cookiefile = _CookieCapturingYoutubeDL.captured_opts.get("cookiefile")
        self.assertTrue(cookiefile)
        self.assertFalse(pathlib.Path(cookiefile).exists())


if __name__ == "__main__":
    unittest.main()
