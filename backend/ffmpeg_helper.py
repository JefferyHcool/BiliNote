import os
import shutil
import subprocess
import sys
from typing import Optional

from dotenv import load_dotenv

from app.utils.logger import get_logger
logger = get_logger(__name__)


def _load_dotenv_from_multiple_paths():
    """尝试多个位置加载 .env，适配源码运行和 PyInstaller 打包场景。

    PyInstaller 打包后当前工作目录是 EXE 所在目录，而源码运行时 .env
    通常在项目根目录或 backend/ 同级。遍历常见候选路径确保能命中。
    """
    candidates = []
    # 1. 当前工作目录（EXE 所在目录）
    candidates.append(os.path.join(os.getcwd(), '.env'))
    # 2. 本脚本所在目录（backend/）
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(script_dir, '.env'))
    # 3. 项目根目录（backend/../.env）
    candidates.append(os.path.join(script_dir, '..', '.env'))
    # 4. PyInstaller 打包后的 _internal/ 子目录
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        candidates.append(os.path.join(exe_dir, '_internal', '.env'))

    for path in candidates:
        normalized = os.path.normpath(path)
        if os.path.isfile(normalized):
            load_dotenv(normalized)
            return
    # 都没找到，fallback 到默认行为（从 CWD 找）
    load_dotenv()


_load_dotenv_from_multiple_paths()
def resolve_ffmpeg_executable() -> Optional[str]:
    """
    解析 ffmpeg 可执行文件的完整路径，找不到返回 None。

    解析顺序：
    1. FFMPEG_BIN_PATH：可以是 ffmpeg 所在目录，也可以是可执行文件本身的
       绝对路径（.env.example 的注释写的是「可填绝对路径」，两种都支持）。
    2. 系统 PATH（shutil.which，Windows 下会命中 ffmpeg.exe）。

    只做路径解析、不执行 ffmpeg，调用方可以用返回的绝对路径拼命令，
    避免子进程因 PATH 里没有 ffmpeg 而抛出 [WinError 2]。
    """
    ffmpeg_bin_path = os.getenv("FFMPEG_BIN_PATH")
    if ffmpeg_bin_path:
        if os.path.isfile(ffmpeg_bin_path):
            return ffmpeg_bin_path
        if os.path.isdir(ffmpeg_bin_path):
            for name in ("ffmpeg.exe", "ffmpeg"):
                candidate = os.path.join(ffmpeg_bin_path, name)
                if os.path.isfile(candidate):
                    return candidate
    return shutil.which("ffmpeg")


def check_ffmpeg_exists() -> bool:
    """
    检查 ffmpeg 是否可用。优先使用 FFMPEG_BIN_PATH 环境变量指定的路径。
    """
    ffmpeg_bin_path = os.getenv("FFMPEG_BIN_PATH")
    logger.info(f"FFMPEG_BIN_PATH: {ffmpeg_bin_path}")
    if ffmpeg_bin_path and os.path.isdir(ffmpeg_bin_path):
        # deploy_status calls this repeatedly; keep the configured directory at
        # the front without growing PATH on every health check.
        path_dirs = os.environ.get("PATH", "").split(os.pathsep)
        configured = os.path.normcase(os.path.normpath(ffmpeg_bin_path))
        if os.path.normcase(os.path.normpath(path_dirs[0])) != configured:
            path_dirs = [path for path in path_dirs if os.path.normcase(os.path.normpath(path)) != configured]
            os.environ["PATH"] = os.pathsep.join([ffmpeg_bin_path, *path_dirs])
        logger.info(f"使用FFMPEG_BIN_PATH: {ffmpeg_bin_path}")
    try:
        subprocess.run([resolve_ffmpeg_executable() or "ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        logger.info("ffmpeg 已安装")
        return True
    except (FileNotFoundError, OSError, subprocess.CalledProcessError):
        logger.info("ffmpeg 未安装")
        return False


def ensure_ffmpeg_or_raise():
    """
    校验 ffmpeg 是否可用，否则抛出异常并提示安装方式。
    """
    if not check_ffmpeg_exists():
        logger.error("未检测到 ffmpeg，请先安装后再使用本功能。")
        raise EnvironmentError(
            " 未检测到 ffmpeg，请先安装后再使用本功能。\n"
            "👉 下载地址：https://ffmpeg.org/download.html\n"
            "🪟 Windows 推荐：https://www.gyan.dev/ffmpeg/builds/\n"
            "💡 如果你已安装，请将其路径写入 `.env` 文件，例如：\n"
            "FFMPEG_BIN_PATH=/your/custom/ffmpeg/bin"
        )
