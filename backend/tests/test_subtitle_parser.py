import json

import pytest

from app.utils.subtitle_parser import SubtitleParseError, parse_subtitle


SRT = """1
00:00:01,000 --> 00:00:03,500
你好，<i>世界</i>

2
00:00:03,500 --> 00:00:06,000
第二句
第二行
"""


def test_parse_srt_strips_tags_and_merges_lines():
    result = parse_subtitle(SRT.encode("utf-8"), "a.srt")

    assert result["format"] == "srt"
    assert result["segment_count"] == 2
    assert result["has_timestamps"] is True
    assert result["duration"] == 6.0
    assert result["language"] == "zh"
    assert result["segments"][0] == {"start": 1.0, "end": 3.5, "text": "你好，世界"}
    assert result["segments"][1]["text"] == "第二句 第二行"


def test_parse_vtt_short_timestamps():
    vtt = """WEBVTT

NOTE a note block

00:01.000 --> 00:02.500 align:start
Hello world
"""
    result = parse_subtitle(vtt.encode("utf-8"), "a.vtt")

    assert result["format"] == "vtt"
    assert result["segments"] == [{"start": 1.0, "end": 2.5, "text": "Hello world"}]


def test_parse_ass_with_comma_in_text():
    ass = """[Script Info]
Title: t

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:03.50,Default,,0,0,0,,{\\an8}第一句,带逗号
"""
    result = parse_subtitle(ass.encode("utf-8"), "a.ass")

    assert result["format"] == "ass"
    assert result["segment_count"] == 1
    assert result["segments"][0]["text"] == "第一句,带逗号"
    assert result["segments"][0]["end"] == 3.5


def test_parse_gbk_encoded_srt():
    result = parse_subtitle(SRT.encode("gbk"), "gbk.srt")
    assert "你好" in result["full_text"]


def test_parse_plain_text_has_no_timestamps():
    result = parse_subtitle("第一行。第二句！\n\n第三行".encode("utf-8"), "a.txt")

    assert result["format"] == "txt"
    assert result["has_timestamps"] is False
    assert [s["text"] for s in result["segments"]] == ["第一行。", "第二句！", "第三行"]


def test_parse_json_transcript_payload():
    payload = {
        "language": "zh",
        "segments": [{"start": 1, "end": 2, "text": "a"}, {"start": 2, "end": 3, "text": "b"}],
    }
    result = parse_subtitle(json.dumps(payload).encode("utf-8"), "a.json")

    assert result["format"] == "json"
    assert result["segment_count"] == 2
    assert result["language"] == "zh"


def test_parse_lrc():
    result = parse_subtitle("[00:01.00]第一句\n[00:05.50]第二句\n".encode("utf-8"), "a.lrc")

    assert result["format"] == "lrc"
    assert [s["start"] for s in result["segments"]] == [1.0, 5.5]
    # LRC 是单点时间戳（start == end），不能因此被判成「无时间戳」
    assert result["has_timestamps"] is True


def test_lrc_repeated_adjacent_lyrics_not_merged():
    """副歌里相邻两句一样的歌词时间并不连续，dedupe 不能把它们并掉。"""
    result = parse_subtitle("[00:10.00]啦\n[00:12.00]啦\n".encode("utf-8"), "a.lrc")
    assert result["segment_count"] == 2


def test_rolling_subtitle_repeated_line_merged():
    """滚动字幕：同一句、时间相接的重复行应合并成一段。"""
    srt = "1\n00:00:01,000 --> 00:00:03,000\n同一句\n\n2\n00:00:03,000 --> 00:00:05,000\n同一句\n"
    result = parse_subtitle(srt.encode("utf-8"), "a.srt")
    assert result["segment_count"] == 1
    assert result["segments"][0]["end"] == 5.0


def test_vtt_end_time_on_next_line():
    """VTT 规范允许结束时间另起一行，不能把它当成正文。"""
    vtt = "WEBVTT\n\n00:00:01.000 -->\n00:00:02.000\n正文\n"
    result = parse_subtitle(vtt.encode("utf-8"), "a.vtt")
    assert result["segments"] == [{"start": 1.0, "end": 2.0, "text": "正文"}]


def test_truncated_flag(monkeypatch):
    import app.utils.subtitle_parser as sp

    monkeypatch.setattr(sp, "MAX_SEGMENTS", 3)
    srt = "".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},500\n第{i}句\n\n" for i in range(5))
    result = parse_subtitle(srt.encode("utf-8"), "a.srt")

    assert result["truncated"] is True
    assert result["segment_count"] == 3


def test_extension_mismatch_falls_back_to_content():
    """扩展名写错（.txt 里其实是 SRT）时，按内容再嗅探一次。"""
    result = parse_subtitle(SRT.encode("utf-8"), "mislabeled.txt")
    assert result["segment_count"] == 2
    assert result["has_timestamps"] is True


def test_empty_file_raises():
    with pytest.raises(SubtitleParseError):
        parse_subtitle(b"", "a.srt")


def test_no_subtitle_content_raises():
    with pytest.raises(SubtitleParseError):
        parse_subtitle(b"just some random bytes", "a.srt")
