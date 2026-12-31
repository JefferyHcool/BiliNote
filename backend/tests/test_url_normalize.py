import pytest

from app.utils.url_parser import build_task_identity, normalize_video_url
from app.validators.video_url_validator import VideoRequest


def test_watchlater_url():
    url = ("https://www.bilibili.com/list/watchlater/?bvid=BV1CPXpBYEui"
           "&oid=116294762371214&spm_id_from=333.881.0.0&vd_source=abc")
    assert normalize_video_url(url) == "https://www.bilibili.com/video/BV1CPXpBYEui"


def test_favlist_url():
    url = "https://www.bilibili.com/list/ml123456?bvid=BV1xx411c7mD&oid=987"
    assert normalize_video_url(url) == "https://www.bilibili.com/video/BV1xx411c7mD"


def test_tracking_params_stripped():
    url = "https://www.bilibili.com/video/BV1xx411c7mD/?spm_id_from=333.881&vd_source=abc"
    assert normalize_video_url(url) == "https://www.bilibili.com/video/BV1xx411c7mD"


def test_p_number_preserved():
    url = "https://www.bilibili.com/video/BV1xx411c7mD?p=36&spm_id_from=333.881"
    assert normalize_video_url(url) == "https://www.bilibili.com/video/BV1xx411c7mD?p=36"


def test_no_bv_returned_unchanged():
    url = "https://www.bilibili.com/anime/timeline"
    assert normalize_video_url(url) == url


def test_b23_short_url_unchanged():
    url = "https://b23.tv/abc123"
    assert normalize_video_url(url) == url


def test_video_request_accepts_watchlater():
    req = VideoRequest(
        url="https://www.bilibili.com/list/watchlater/?bvid=BV1CPXpBYEui&oid=116294762371214",
        platform="bilibili",
    )
    assert str(req.url) == "https://www.bilibili.com/video/BV1CPXpBYEui"


def test_video_request_rejects_no_bv():
    with pytest.raises(ValueError):
        VideoRequest(url="https://www.bilibili.com/anime/timeline", platform="bilibili")


def test_note_router_request_accepts_watchlater():
    # note.py 里的 VideoRequest 才是 /generate_note 实际使用的请求模型
    from app.routers.note import VideoRequest as NoteVideoRequest

    req = NoteVideoRequest(
        video_url="https://www.bilibili.com/list/watchlater/?bvid=BV1CPXpBYEui&oid=116294762371214&spm_id_from=333.881.0.0",
        platform="bilibili",
        quality="fast",
        model_name="test-model",
        provider_id="test-provider",
    )
    assert req.video_url == "https://www.bilibili.com/video/BV1CPXpBYEui"


def test_video_request_youtube_unaffected():
    req = VideoRequest(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="youtube")
    assert str(req.url) == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_task_identity_bilibili_ignores_tracking_and_preserves_part():
    first = build_task_identity(
        "https://www.bilibili.com/video/BV1fW411w7fK?p=2&utm_source=share", "bilibili"
    )
    second = build_task_identity(
        "https://www.bilibili.com/list/watchlater/?bvid=BV1fW411w7fK&p=2&vd_source=abc", "bilibili"
    )
    other_part = build_task_identity(
        "https://www.bilibili.com/video/BV1fW411w7fK?p=3", "bilibili"
    )
    assert first == second == "bilibili:BV1fW411w7fK:p2"
    assert other_part == "bilibili:BV1fW411w7fK:p3"


def test_task_identity_resolves_bilibili_short_link(monkeypatch):
    from app.utils import url_parser
    monkeypatch.setattr(
        url_parser,
        "resolve_bilibili_short_url",
        lambda url: "https://www.bilibili.com/video/BV1fW411w7fK?p=4",
    )
    assert build_task_identity("https://b23.tv/example", "bilibili") == "bilibili:BV1fW411w7fK:p4"


def test_task_identity_youtube_url_variants():
    canonical = build_task_identity("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube")
    assert build_task_identity("https://youtu.be/dQw4w9WgXcQ?t=10", "youtube") == canonical
    assert build_task_identity("https://www.youtube.com/shorts/dQw4w9WgXcQ", "youtube") == canonical


def test_task_identity_local_path_is_normalized(tmp_path):
    path = tmp_path / "folder" / ".." / "video.mp4"
    assert build_task_identity(str(path), "local") == f"local:{str(path.resolve()).lower()}"


def test_task_identity_fallback_strips_tracking_and_sorts_query():
    first = build_task_identity("http://www.example.com:bad//a/?b=2&utm_source=x&a=1#part", "other")
    second = build_task_identity("https://example.com/a?a=1&b=2", "other")
    assert first == second == "other:url:https://example.com/a?a=1&b=2"
