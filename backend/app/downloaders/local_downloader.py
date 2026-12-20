import logging
import os
import subprocess
from abc import ABC
from pathlib import Path
from typing import Optional

from app.downloaders.base import Downloader
from app.enmus.note_enums import DownloadQuality
from app.models.audio_model import AudioDownloadResult
from app.utils.security import allow_local_absolute_paths
from app.utils.video_helper import save_cover_to_static
from ffmpeg_helper import resolve_ffmpeg_executable


# ffmpeg 找不到时的提示：与 ffmpeg_helper.ensure_ffmpeg_or_raise 的指引保持一致，
# 不要让 subprocess 的 [WinError 2] 原始报错直接透传给用户。
FFMPEG_NOT_FOUND_MESSAGE = (
    "未检测到 ffmpeg，无法处理本地视频：请先安装 ffmpeg 并将其加入系统 PATH，"
    "或在 .env 中将 FFMPEG_BIN_PATH 设置为 ffmpeg 所在目录（或可执行文件路径）。"
    "下载地址：https://ffmpeg.org/download.html"
)


def _resolve_ffmpeg_or_raise() -> str:
    ffmpeg_exe = resolve_ffmpeg_executable()
    if not ffmpeg_exe:
        raise RuntimeError(FFMPEG_NOT_FOUND_MESSAGE)
    return ffmpeg_exe

logger = logging.getLogger(__name__)

def _upload_root() -> Path:
    """上传目录（每次读取环境变量，避免 import 时机早于 load_dotenv）。"""
    return Path(os.getenv("UPLOAD_DIR", "uploads")).resolve()


def _allow_absolute() -> bool:
    # 与 routers/note.py 共用同一个实现（app/utils/security.py）。
    # 历史上这里默认 true、router 默认 false，两处不一致；现在统一默认 false，
    # 桌面端想直接拖本地绝对路径需显式设 ALLOW_LOCAL_ABSOLUTE_PATHS=true。
    return allow_local_absolute_paths()


class LocalFileAccessError(PermissionError):
    """本地文件越权访问（上传目录之外）。"""


def resolve_local_media_path(video_url: str) -> str:
    """把客户端给的本地路径收敛到上传目录内。

    历史实现直接 `os.path.join(cwd, url.lstrip('/'))`，`/uploads/../../x` 或
    `C:\\Windows\\...` 都能逃出目标目录，等于任意本地文件读取（再交给 ffmpeg/LLM）。
    """
    raw = str(video_url or "").strip()
    if not raw:
        raise FileNotFoundError("本地文件路径为空")

    upload_root = _upload_root()

    # 1) /uploads/xxx.mp4 或 uploads/xxx.mp4
    normalized = raw.replace("\\", "/")
    for prefix in ("/uploads/", "uploads/"):
        if normalized.startswith(prefix):
            rel = normalized[len(prefix):]
            if not rel or ".." in Path(rel).parts:
                raise LocalFileAccessError(f"非法的上传文件路径: {raw}")
            target = (upload_root / rel).resolve()
            if upload_root not in target.parents:
                raise LocalFileAccessError(f"非法的上传文件路径: {raw}")
            if not target.is_file():
                raise FileNotFoundError(f"本地文件不存在: {target}")
            return str(target)

    # 2) 绝对路径：仅桌面端显式开启时允许
    if os.path.isabs(raw):
        if not _allow_absolute():
            raise LocalFileAccessError(
                "不允许直接访问服务器上的绝对路径，请先把文件上传到 /uploads"
            )
        target = Path(raw).resolve()
        if not target.is_file():
            raise FileNotFoundError(f"本地文件不存在: {target}")
        return str(target)

    raise LocalFileAccessError(f"无法识别的本地文件路径: {raw}")


class LocalDownloader(Downloader, ABC):
    def __init__(self):
        super().__init__()

    def extract_cover(self, input_path: str, output_dir: Optional[str] = None) -> str:
        """
        从本地视频文件中提取一张封面图（默认取第一帧）
        :param input_path: 输入视频路径
        :param output_dir: 输出目录，默认和视频同目录
        :return: 提取出的封面图片路径
        """
        if not os.path.exists(input_path):
            raise FileNotFoundError(f"输入文件不存在: {input_path}")

        if output_dir is None:
            output_dir = os.path.dirname(input_path)

        base_name = os.path.splitext(os.path.basename(input_path))[0]
        output_path = os.path.join(output_dir, f"{base_name}_cover.jpg")

        try:
            command = [
                _resolve_ffmpeg_or_raise(),
                '-i', input_path,
                '-ss', '00:00:01',  # 跳到视频第1秒，防止黑屏
                '-vframes', '1',  # 只截取一帧
                '-q:v', '2',  # 输出质量高一点（qscale，2是很高）
                '-y',  # 覆盖
                output_path
            ]
            subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

            if not os.path.exists(output_path):
                raise RuntimeError(f"封面图片生成失败: {output_path}")

            return output_path
        except FileNotFoundError as e:
            raise RuntimeError(FFMPEG_NOT_FOUND_MESSAGE) from e
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"提取封面失败: {output_path}") from e

    def convert_to_mp3(self, input_path: str, output_path: str = None) -> str:
        """
        将本地视频文件转为 MP3 音频文件
        :param input_path: 输入文件路径（如 .mp4）
        :param output_path: 输出文件路径（可选，默认同目录同名 .mp3）
        :return: 生成的 mp3 文件路径
        """
        if not os.path.exists(input_path):
            raise FileNotFoundError(f"输入文件不存在: {input_path}")

        if output_path is None:
            base, _ = os.path.splitext(input_path)
            output_path = base + ".mp3"
        try:
            command = [
                _resolve_ffmpeg_or_raise(),
                '-i', input_path,
                '-vn',  # 不要视频流
                '-acodec', 'libmp3lame',  # 使用mp3编码
                '-y',  # 覆盖输出文件
                output_path
            ]
            subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

            if not os.path.exists(output_path):
                raise RuntimeError(f"mp3 文件生成失败: {output_path}")

            return output_path
        except FileNotFoundError as e:
            raise RuntimeError(FFMPEG_NOT_FOUND_MESSAGE) from e
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"mp3 文件生成失败: {output_path}") from e

    def download_video(self, video_url: str, output_dir: str = None) -> str:
        """处理本地文件路径，返回视频文件路径（限制在上传目录内）"""
        return resolve_local_media_path(video_url)

    def download(
            self,
            video_url: str,
            output_dir: str = None,
            quality: DownloadQuality = "fast",
            need_video: Optional[bool] = False
    ) -> AudioDownloadResult:
        """
        处理本地文件路径，返回音频元信息
        """
        video_path = resolve_local_media_path(video_url)

        file_name = os.path.basename(video_path)
        title, _ = os.path.splitext(file_name)
        logger.info("本地视频转码: %s", file_name)
        file_path = self.convert_to_mp3(video_path)
        cover_path = self.extract_cover(video_path)
        cover_url = save_cover_to_static(cover_path)

        return AudioDownloadResult(
            file_path=file_path,
            title=title,
            duration=0,  # 可选：后续加上读取时长
            cover_url=cover_url,
            platform="local",
            video_id=title,
            raw_info={
                'path': file_path
            },
            video_path=None
        )
