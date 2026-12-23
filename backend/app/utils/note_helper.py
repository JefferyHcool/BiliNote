import re
from pathlib import Path
from typing import Optional


_VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".flv", ".mov")


def resolve_note_formats(formats, link: bool = False, screenshot: bool = False):
    """合并「笔记格式」列表与旧版 link/screenshot 布尔参数。

    返回 (formats, want_link, want_screenshot)。后端历史上同时存在 format 列表
    与 link/screenshot 布尔两套开关，GUI 只传 format、旧 API 调用方可能只传布尔；
    这里统一成一份列表，避免「提示词/后处理看 format，下载/视频看布尔」的不一致。
    """
    resolved = list(formats or [])
    if link and "link" not in resolved:
        resolved.append("link")
    if screenshot and "screenshot" not in resolved:
        resolved.append("screenshot")
    return resolved, "link" in resolved, "screenshot" in resolved


def _meta_value(audio_meta, key: str):
    if audio_meta is None:
        return None
    if isinstance(audio_meta, dict):
        return audio_meta.get(key)
    return getattr(audio_meta, key, None)


def find_cached_video(audio_meta) -> Optional[Path]:
    """从音频缓存元信息定位已下载到本地的视频文件（找不到返回 None）。

    命中音频缓存「重新生成」时不会再次执行视频下载流程，需要靠这里找回之前
    已下载的视频，否则原片截图 / 视频理解拿不到视频路径而被跳过。
    """
    candidates = []

    cached_video_path = _meta_value(audio_meta, "video_path")
    if cached_video_path:
        candidates.append(Path(cached_video_path))

    audio_file = _meta_value(audio_meta, "file_path")
    if audio_file:
        base = Path(audio_file)
        for suffix in _VIDEO_SUFFIXES:
            candidates.append(base.with_suffix(suffix))
        video_id = _meta_value(audio_meta, "video_id")
        if video_id:
            for suffix in _VIDEO_SUFFIXES:
                candidates.append(base.parent / f"{video_id}{suffix}")

    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def prepend_source_link(markdown: str | None, source_url: str) -> str | None:
    """
    在笔记开头添加来源链接；若首个非空行已包含来源链接，则更新该行并避免重复。
    """
    if markdown is None:
        return None

    source = (source_url or "").strip()
    if not source:
        return markdown

    header = f"> 来源链接：{source}"
    lines = markdown.splitlines()
    first_non_empty_idx = None
    for idx, line in enumerate(lines):
        if line.strip():
            first_non_empty_idx = idx
            break

    if first_non_empty_idx is not None:
        first_line = lines[first_non_empty_idx].strip()
        if first_line.startswith("> 来源链接：") or first_line.startswith("来源链接："):
            lines[first_non_empty_idx] = header
            return "\n".join(lines)

    if markdown.strip():
        return f"{header}\n\n{markdown}"
    return header


def replace_content_markers(markdown: str, video_id: str, platform: str = 'bilibili') -> str:
    """
    替换 *Content-04:16*、Content-04:16 或 Content-[04:16] 为超链接，跳转到对应平台视频的时间位置
    """
    # 匹配三种形式：*Content-04:16*、Content-04:16、Content-[04:16]
    pattern = r"(?:\*?)Content-(?:\[(\d{2}):(\d{2})\]|(\d{2}):(\d{2}))"

    safe_video_id = video_id

    def replacer(match):
        mm = match.group(1) or match.group(3)
        ss = match.group(2) or match.group(4)
        total_seconds = int(mm) * 60 + int(ss)

        if platform == 'bilibili':
            video_id = video_id.replace("_p", "?p=")
            url = f"https://www.bilibili.com/video/{video_id}&t={total_seconds}"
            parsed_video_id = safe_video_id.replace("_p", "?p=")
            url = f"https://www.bilibili.com/video/{parsed_video_id}&t={total_seconds}"
        elif platform == 'youtube':
            url = f"https://www.youtube.com/watch?v={video_id}&t={total_seconds}s"
            url = f"https://www.youtube.com/watch?v={safe_video_id}&t={total_seconds}s"
        elif platform == 'douyin':
            url = f"https://www.douyin.com/video/{video_id}"
            url = f"https://www.douyin.com/video/{safe_video_id}"
            return f"[原片 @ {mm}:{ss}]({url})"
        else:
            return f"({mm}:{ss})"

        return f"[原片 @ {mm}:{ss}]({url})"

    return re.sub(pattern, replacer, markdown)

