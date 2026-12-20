"""本地字幕文件解析。

支持 SRT / VTT / ASS / SSA / LRC / JSON / 纯文本，自动嗅探编码（UTF-8 / GB18030 / Big5 / UTF-16）
与格式。输出结构与 NoteGenerator 的转写缓存一致：

    {"language": "zh", "full_text": "...", "segments": [{"start", "end", "text"}]}

这样导入的字幕可以直接复用 `prefetched_transcript` 通道，跳过平台字幕抓取与语音转写。
"""
from __future__ import annotations

import codecs
import html
import json
import os
import re
from typing import Any, Dict, List, Optional

MAX_SEGMENTS = 20000
SUBTITLE_EXTENSIONS = {".srt", ".vtt", ".ass", ".ssa", ".lrc", ".txt", ".json"}

# 行内样式：<i> / <font color=...> / ASS 覆盖标签 {\an8} / 转义换行
_TAG_RE = re.compile(r"<[^>]{1,120}>")
_ASS_TAG_RE = re.compile(r"\{[^{}]{0,120}\}")
_WS_RE = re.compile(r"[ \t\u00a0]+")

# 00:01:02,300 / 00:01:02.300 / 01:02,300 / 0:00:01.30
_TIME_RE = re.compile(
    r"(?:(?P<h>\d{1,2}):)?(?P<m>\d{1,2}):(?P<s>\d{1,2})(?:[.,](?P<ms>\d{1,3}))?"
)


class SubtitleParseError(ValueError):
    """字幕文件无法解析时抛出，由路由层转成友好提示。"""


def _decode(raw: bytes) -> str:
    """按常见编码依次尝试解码，最后用 latin-1 兜底（绝不抛异常）。"""
    if not raw:
        raise SubtitleParseError("字幕文件内容为空")

    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", errors="replace")

    # 顺序说明：gb18030 覆盖面极广（GBK 是其子集），big5/shift_jis 确实基本轮不到。
    # 但不能把它们提前——实测简体 GBK 字节用 big5 解码会"成功"却变成生僻字乱码
    # （静默错误），比解码失败更糟。要真正区分需 charset-normalizer 一类语言模型
    # 检测；此处优先保证最常见的 UTF-8 / GBK 中文不出错。
    for encoding in ("utf-8", "gb18030", "big5", "shift_jis", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _to_seconds(match: re.Match) -> float:
    hours = int(match.group("h") or 0)
    minutes = int(match.group("m") or 0)
    seconds = int(match.group("s") or 0)
    fraction = match.group("ms") or ""
    millis = int(fraction.ljust(3, "0")) if fraction else 0
    return hours * 3600 + minutes * 60 + seconds + millis / 1000


def _clean_text(text: str) -> str:
    text = text.replace("\\N", "\n").replace("\\n", "\n")
    text = _ASS_TAG_RE.sub("", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [_WS_RE.sub(" ", line).strip() for line in text.split("\n")]
    return " ".join(line for line in lines if line).strip()


def _detect_language(text: str) -> str:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if cjk == 0 and latin == 0:
        return "zh"
    return "zh" if cjk >= latin * 0.1 else "en"


_TIMED_LINE_RE = re.compile(r"^\s*(?:\d+\s*)?(?:\d{1,2}:)?\d{1,2}:\d{1,2}[.,]\d{1,3}\s*-->", re.MULTILINE)
_LRC_LINE_RE = re.compile(r"^\s*\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\]", re.MULTILINE)
_ASS_EVENTS_RE = re.compile(r"^Dialogue\s*:", re.MULTILINE)
# "-->" 行尾没有任何时间数字时，把下一行开头的时间接到本行
_ARROW_NEWLINE_RE = re.compile(r"-->\s*\n\s*(?=\d)")


def _guess_format(text: str, filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower().lstrip(".")

    # 明确的标准扩展名直接信任；只有 .srt 里塞 ASS 内容这种常见错配才纠正
    if ext in ("srt", "vtt", "ass", "ssa", "lrc", "json"):
        if ext == "srt" and ("[Script Info]" in text or _ASS_EVENTS_RE.search(text)):
            return "ass"
        return ext

    # .txt / 无扩展名 / 未知扩展名：按内容嗅探（用户常把 srt 另存为 txt）
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.startswith("WEBVTT"):
        return "vtt"
    if "[Script Info]" in text or _ASS_EVENTS_RE.search(text):
        return "ass"
    if _TIMED_LINE_RE.search(text):
        return "srt"
    if stripped[:1] in ("{", "["):
        try:
            json.loads(stripped)
            return "json"
        except Exception:
            pass
    if _LRC_LINE_RE.search(text):
        return "lrc"
    return "txt"


def _parse_timed_blocks(text: str) -> List[Dict[str, Any]]:
    """SRT / VTT 共用：以 `-->` 时间行为段落起点，累积到下一个时间行或空行为止。

    不依赖「块之间必须有空行」——用户手改过的字幕经常丢空行。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # VTT 规范允许结束时间另起一行："00:00:01.000 -->\n00:00:02.000"，先并回同一行
    text = _ARROW_NEWLINE_RE.sub("--> ", text)
    segments: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    def flush():
        nonlocal current
        if current:
            body = _clean_text("\n".join(current["lines"]))
            if body:
                segments.append({
                    "start": current["start"],
                    "end": max(current["end"], current["start"]),
                    "text": body,
                })
        current = None

    lines = text.split("\n")
    for idx, raw_line in enumerate(lines):
        line = raw_line.strip()

        if "-->" in line:
            flush()
            bounds = line.split("-->")
            start_match = _TIME_RE.search(bounds[0])
            end_match = _TIME_RE.search(bounds[1]) if len(bounds) > 1 else None
            if not start_match:
                continue
            start = _to_seconds(start_match)
            end = _to_seconds(end_match) if end_match else start
            current = {"start": start, "end": end, "lines": []}
            continue

        if current is None:
            # 时间行之前的 cue 序号 / WEBVTT 头 / NOTE 全部忽略
            continue

        if not line:
            flush()
            continue

        # 丢了空行的不规范字幕：紧贴时间行的纯数字是下一个 cue 的序号，不算正文
        if line.isdigit():
            nxt = next((l.strip() for l in lines[idx + 1:idx + 3] if l.strip()), "")
            if "-->" in nxt:
                flush()
                continue

        current["lines"].append(line)

    flush()
    return segments


def _parse_ass(text: str) -> List[Dict[str, Any]]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    segments: List[Dict[str, Any]] = []
    in_events = False
    fields: List[str] = []

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if line.startswith("[") and line.endswith("]"):
            in_events = line.lower() == "[events]"
            continue
        if not in_events:
            continue
        if line.lower().startswith("format:"):
            fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
            continue
        if not line.lower().startswith("dialogue:"):
            continue

        payload = line.split(":", 1)[1].lstrip()
        parts = payload.split(",", len(fields) - 1) if fields else payload.split(",", 9)
        if not fields:
            fields = ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"]
        if len(parts) < len(fields):
            continue

        record = dict(zip(fields, parts))
        text_value = _clean_text(record.get("text", ""))
        start_match = _TIME_RE.search(record.get("start", ""))
        end_match = _TIME_RE.search(record.get("end", ""))
        if not text_value or not start_match:
            continue

        start = _to_seconds(start_match)
        end = _to_seconds(end_match) if end_match else start
        segments.append({"start": start, "end": max(end, start), "text": text_value})

    return segments


def _parse_lrc(text: str) -> List[Dict[str, Any]]:
    segments: List[Dict[str, Any]] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        matches = re.findall(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]", line)
        if not matches:
            continue
        body = _clean_text(re.sub(r"\[[^\]]*\]", "", line))
        if not body:
            continue
        for minute, second, fraction in matches:
            start = int(minute) * 60 + int(second)
            if fraction:
                start += int(fraction.ljust(3, "0")) / 1000
            segments.append({"start": start, "end": start, "text": body})
    return segments


def _coerce_segment(item: Any) -> Optional[Dict[str, Any]]:
    if isinstance(item, str):
        body = _clean_text(item)
        return {"start": 0.0, "end": 0.0, "text": body} if body else None
    if not isinstance(item, dict):
        return None

    body = _clean_text(str(item.get("text") or item.get("content") or item.get("subtitle") or ""))
    if not body:
        return None

    def _num(*keys: str) -> Optional[float]:
        for key in keys:
            value = item.get(key)
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                match = _TIME_RE.search(value)
                if match:
                    return _to_seconds(match)
                try:
                    return float(value)
                except ValueError:
                    continue
        return None

    start = _num("start", "start_time", "from", "s", "begin") or 0.0
    end = _num("end", "end_time", "to", "e", "stop")
    if end is None:
        duration = item.get("duration")
        end = start + float(duration) if isinstance(duration, (int, float)) else start
    return {"start": start, "end": max(end, start), "text": body}


def _parse_json_payload(text: str) -> tuple[List[Dict[str, Any]], Optional[str]]:
    try:
        payload = json.loads(text)
    except Exception as exc:
        raise SubtitleParseError("JSON 字幕格式不正确") from exc

    language = payload.get("language") if isinstance(payload, dict) else None
    if isinstance(language, str):
        language = language.strip() or None

    if isinstance(payload, dict):
        for key in ("segments", "body", "items", "lines", "subtitles"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            payload = [payload]

    if not isinstance(payload, list):
        raise SubtitleParseError("JSON 字幕里没有找到段落列表")

    segments = []
    for item in payload:
        coerced = _coerce_segment(item)
        if coerced:
            segments.append(coerced)
    return segments, language


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?;])\s*")


def _parse_plain_text(text: str) -> List[Dict[str, Any]]:
    """无时间戳文本：按行/句切段，时间统一 0（前端会提示这类字幕不能做原片跳转/截图）。"""
    segments: List[Dict[str, Any]] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        cleaned = _clean_text(line)
        if not cleaned:
            continue
        pieces = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if p.strip()]
        if len(pieces) == 1 and len(cleaned) > 400:
            pieces = [cleaned[i:i + 400] for i in range(0, len(cleaned), 400)]
        for piece in pieces:
            segments.append({"start": 0.0, "end": 0.0, "text": piece})
    return segments


def _dedupe(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """去掉滚动字幕的重复行：文本相同且时间相接/重叠才合并，保留更长的结束时间。

    只比较文本会误伤 LRC——副歌里相邻两句一样的歌词时间并不连续，不能并。
    """
    result: List[Dict[str, Any]] = []
    for seg in segments:
        prev = result[-1] if result else None
        if prev and prev["text"] == seg["text"] and seg["start"] <= prev["end"] + 0.01:
            prev["end"] = max(prev["end"], seg["end"])
            continue
        result.append(seg)
    return result


def parse_subtitle(raw: bytes, filename: str = "", language: Optional[str] = None) -> Dict[str, Any]:
    """解析字幕字节流，返回统一结构。

    :raises SubtitleParseError: 文件为空或没有任何可用文本
    """
    text = _decode(raw)
    fmt = _guess_format(text, filename)
    json_language: Optional[str] = None

    if fmt in ("srt", "vtt"):
        segments = _parse_timed_blocks(text)
    elif fmt in ("ass", "ssa"):
        segments = _parse_ass(text)
    elif fmt == "lrc":
        segments = _parse_lrc(text)
    elif fmt == "json":
        segments, json_language = _parse_json_payload(text)
    else:
        segments = _parse_plain_text(text)

    segments = _dedupe([s for s in segments if s.get("text")])
    if not segments:
        # 扩展名不可信时（例如 .txt 里其实是 SRT）再按内容嗅探一次
        segments = _dedupe(_parse_timed_blocks(text)) if "-->" in text else segments
    if not segments:
        raise SubtitleParseError("未能从文件中解析出字幕内容，请检查文件格式")

    segments.sort(key=lambda s: s["start"])
    # LRC 等单点时间戳 start == end，只要起点非 0 也算有时间信息
    has_timestamps = any(s["end"] > s["start"] or s["start"] > 0 for s in segments)
    truncated = len(segments) > MAX_SEGMENTS
    segments = segments[:MAX_SEGMENTS]
    full_text = "\n".join(s["text"] for s in segments)

    return {
        "filename": os.path.basename(filename or ""),
        "format": fmt,
        "language": language or json_language or _detect_language(full_text),
        "has_timestamps": has_timestamps,
        # 超出上限时只保留前 MAX_SEGMENTS 段，告知前端提示用户
        "truncated": truncated,
        "segment_count": len(segments),
        "duration": round(max((s["end"] for s in segments), default=0.0), 2),
        "full_text": full_text,
        "segments": segments,
    }
