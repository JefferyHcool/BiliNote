"""中间产物 TTL 清理。

长期运行的服务里，`data/`（音频/视频）、帧目录、截图目录只增不减，最终会把磁盘吃满。
启动时按 TTL 清一次，并且（可选）按固定间隔在后台周期清理 —— 只启动清一次的话，
容器连续跑几个月依然会把磁盘吃满。

只删「可再生成」的中间文件，不动笔记结果与数据库。

环境变量：
  RETENTION_DAYS              —— 媒体缓存（data/ 下的音视频、帧）保留天数，默认 0（关闭）
  SCREENSHOT_RETENTION_DAYS   —— 截图保留天数，默认 0（关闭，笔记里的图片链接会引用它们）
  UPLOAD_RETENTION_DAYS       —— 上传文件保留天数，默认 0（不清理，避免删掉用户素材）
  NOTE_CACHE_RETENTION_DAYS   —— 笔记目录里的中间缓存（*_transcript.json / *_audio.json /
                                 *_markdown.md / *.gpt.checkpoint.json）保留天数，默认 0（关闭）。
                                 注意这些是「重试时能省掉重新转写/重新调 LLM」的缓存，
                                 删掉只影响重试速度，不影响已有笔记。
  RETENTION_INTERVAL_HOURS    —— 后台周期清理间隔（小时），默认 24；设 0 只在启动时清一次
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Iterable, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)

MEDIA_SUFFIXES = frozenset(
    {".mp3", ".mp4", ".m4a", ".webm", ".flv", ".wav", ".aac", ".opus", ".mkv", ".jpg", ".png", ".webp"}
)
# 这些目录里是用户产物（笔记 JSON / 索引），绝不能被清理
PROTECTED_DIR_NAMES = frozenset({"note_results", "vector_db", "models", "config", "logs"})

# note_results 下属于「中间缓存」的文件名后缀：可再生成，删掉只影响重试速度。
# 注意 .json（笔记正文）和 .status.json 绝不在此列。
NOTE_CACHE_SUFFIXES = (
    "_transcript.json",
    "_audio.json",
    "_markdown.md",
    ".gpt.checkpoint.json",
)


def _days_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _cleanup_dir(root: Path, ttl_seconds: int, *, recursive: bool = False) -> int:
    """删除 root 下超过 TTL 的媒体文件，返回删除数量。

    保护判定用 **相对 root 的路径段**，不能用 `path.parts`（绝对路径）。
    历史实现用绝对路径段匹配 PROTECTED_DIR_NAMES：只要宿主机上数据目录的
    祖先路径里恰好出现 `logs` / `config` 之类（如 /home/me/logs/data/），
    整个目录就会被静默跳过，清理等于没生效。
    """
    if ttl_seconds <= 0 or not root.is_dir():
        return 0

    root = root.resolve()
    deadline = time.time() - ttl_seconds
    removed = 0
    iterator: Iterable[Path] = root.rglob("*") if recursive else root.glob("*")

    for path in iterator:
        try:
            if path.is_dir():
                continue
            if path.suffix.lower() not in MEDIA_SUFFIXES:
                continue
            # 相对 root 的路径段：只保护本目录树内的受保护子目录
            try:
                rel_parts = path.relative_to(root).parts
            except ValueError:
                continue
            if any(part in PROTECTED_DIR_NAMES for part in rel_parts):
                continue
            stat = path.stat()
            if stat.st_mtime >= deadline:
                continue
            path.unlink()
            removed += 1
        except OSError as exc:
            logger.debug("清理失败 %s: %s", path, exc)

    return removed


def _cleanup_note_caches(note_dir: Path, ttl_seconds: int) -> int:
    """清理笔记目录下的中间缓存（转写/音频/markdown/GPT 断点）。

    这些文件单个体积可达 MB 级（长视频转写 + 8MB 级预取字幕），且
    note_results 被 PROTECTED_DIR_NAMES 整体保护，长期运行只会单调增长。
    笔记正文 `<task_id>.json` 与状态文件 `<task_id>.status.json` 不受影响。
    """
    if ttl_seconds <= 0 or not note_dir.is_dir():
        return 0

    deadline = time.time() - ttl_seconds
    removed = 0
    try:
        entries = list(note_dir.iterdir())
    except OSError as exc:
        logger.warning("读取笔记目录失败 %s: %s", note_dir, exc)
        return 0

    for path in entries:
        try:
            if not path.is_file():
                continue
            name = path.name
            # 只认中间缓存后缀；.status.json 必须先排除，否则会被 ".json" 误伤
            if name.endswith(".status.json"):
                continue
            if not any(name.endswith(suffix) for suffix in NOTE_CACHE_SUFFIXES):
                continue
            if path.stat().st_mtime >= deadline:
                continue
            path.unlink()
            removed += 1
        except OSError as exc:
            logger.debug("清理笔记缓存失败 %s: %s", path, exc)

    return removed


def cleanup_expired_artifacts(data_dir: Optional[str] = None) -> int:
    """执行一次清理，返回删除的文件总数。任何异常都不影响启动。"""
    media_days = _days_env("RETENTION_DAYS", 0)
    shot_days = _days_env("SCREENSHOT_RETENTION_DAYS", 0)
    upload_days = _days_env("UPLOAD_RETENTION_DAYS", 0)
    note_cache_days = _days_env("NOTE_CACHE_RETENTION_DAYS", 0)

    if media_days == 0 and shot_days == 0 and upload_days == 0 and note_cache_days == 0:
        return 0

    base = Path(data_dir or os.getenv("DATA_DIR", "data"))
    targets: list[tuple[Path, int, bool]] = [
        (base, media_days, True),
        (Path(os.getenv("OUT_DIR", "static/screenshots")), shot_days, False),
        (Path(os.getenv("UPLOAD_DIR", "uploads")), upload_days, False),
    ]

    total = 0
    for root, ttl_days, recursive in targets:
        try:
            count = _cleanup_dir(root, ttl_days * 86400, recursive=recursive)
        except Exception as exc:  # 绝不因清理失败阻塞启动
            logger.warning("清理目录 %s 失败: %s", root, exc)
            continue
        if count:
            logger.info("已清理 %s 下 %d 个过期中间文件（TTL %d 天）", root, count, ttl_days)
            total += count

    if note_cache_days:
        note_dir = Path(os.getenv("NOTE_OUTPUT_DIR", "note_results"))
        try:
            count = _cleanup_note_caches(note_dir, note_cache_days * 86400)
        except Exception as exc:
            logger.warning("清理笔记缓存 %s 失败: %s", note_dir, exc)
            count = 0
        if count:
            logger.info("已清理 %s 下 %d 个过期笔记缓存（TTL %d 天）", note_dir, count, note_cache_days)
            total += count

    return total
