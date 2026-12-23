from faster_whisper import WhisperModel

from app.decorators.timeit import timeit
from app.models.transcriber_model import TranscriptSegment, TranscriptResult
from app.transcriber.base import Transcriber
from app.transcriber.whisper_models import (
    resolve_whisper_model,
    is_local_target,
    hf_cache_dirname,
)
from app.utils.env_checker import is_cuda_available
from app.utils.logger import get_logger
from app.utils.path_helper import get_model_dir

from events import transcription_finished
from pathlib import Path
import os
import shutil


'''
 Size of the model to use (tiny, tiny.en, base, base.en, small, small.en, distil-small.en, medium, medium.en, distil-medium.en, large-v1, large-v2, large-v3, large, distil-large-v2, distil-large-v3, large-v3-turbo, or turbo
'''
logger=get_logger(__name__)

# 历史遗留：之前用 modelscope 下载到自定义目录然后把路径传给 WhisperModel。
# 但 faster-whisper 1.1.1 的 download_model（utils.py:76）逻辑是：
# 只要 size_or_id 里含 "/" 就当 HF repo_id 处理，没有「本地目录直接返回」分支。
# 我们传 /app/models/whisper/whisper-tiny 进去 → 被当成不存在的 HF repo →
# 在线请求失败 → fallback local_files_only=True → HF cache 找不到（因为是
# modelscope 目录布局不是 HF）→ LocalEntryNotFoundError，误导说"离线模式"。
# 解法：彻底让 faster-whisper 自己处理下载——传 size name，配 download_root
# 作为 HF cache 根目录，HF_ENDPOINT 已经在 Dockerfile 里指到 hf-mirror.com，
# 国内能用。删掉 modelscope 那一套，避免布局不匹配。
class WhisperTranscriber(Transcriber):
    def __init__(
            self,
            model_size: str = "base",
            device: str = 'cpu',
            compute_type: str = None,
            cpu_threads: int = 1,
    ):
        if device == 'cpu' or device is None:
            self.device = 'cpu'
        else:
            self.device = "cuda" if self.is_cuda() else "cpu"
            if device == 'cuda' and self.device == 'cpu':
                print('没有 cuda 使用 cpu进行计算')

        self.compute_type = compute_type or ("float16" if self.device == "cuda" else "int8")
        self.model_size = model_size

        model_dir = get_model_dir("whisper")
        self.model = self._load_model_with_fallback(model_size, model_dir)

    def _load_model_with_fallback(self, model_size: str, model_dir: str) -> WhisperModel:
        """加载模型；CUDA 加载失败时自动回退 CPU，CPU 仍失败才清理缓存重下。"""
        try:
            return self._build_model(model_size, model_dir)
        except Exception as e:
            if self.device == "cuda":
                # 常见于缺少 cuBLAS/cuDNN 运行库或 CUDA 初始化失败：模型缓存本身没问题，
                # 不清理缓存，直接降级到 CPU 重试。
                logger.warning(f"whisper-{model_size} 在 CUDA 上加载失败：{e}；回退到 CPU 重试")
                self.device = "cpu"
                if self.compute_type == "float16":
                    self.compute_type = "int8"
                try:
                    return self._build_model(model_size, model_dir)
                except Exception as cpu_exc:
                    logger.warning(f"CPU 加载 whisper-{model_size} 失败：{cpu_exc}；清理 cache 后重新下载")
                    self._purge_cache(model_dir, model_size)
                    return self._build_model(model_size, model_dir)

            # 自愈：损坏 / 截断 / 半成品 cache → 删掉对应 HF cache 重下一次
            logger.warning(f"加载 whisper-{model_size} 失败：{e}；清理 cache 后重新下载")
            self._purge_cache(model_dir, model_size)
            return self._build_model(model_size, model_dir)

    def _build_model(self, model_size: str, model_dir: str) -> WhisperModel:
        # resolve 把模型名映射成可加载标识：内置 size→Systran repo_id、自定义映射、
        # 直通的 repo_id 或本地路径。faster-whisper 对本地目录走 os.path.isdir 分支，
        # 对 repo_id 走 download_model(cache_dir=download_root)，两者都吃 model_size_or_path。
        target = resolve_whisper_model(model_size)
        return WhisperModel(
            model_size_or_path=target,
            device=self.device,
            compute_type=self.compute_type,
            download_root=model_dir,
        )

    @staticmethod
    def _purge_cache(model_dir: str, model_size: str) -> None:
        """加载失败时清掉对应 HF cache 的 snapshot 目录，强制下次重下。

        关键：本地路径模型**绝不删**——那是用户自己的文件，删了就是数据丢失；
        只清 HF cache 布局 <model_dir>/models--{org}--{name}/（含历史 modelscope 目录）。
        """
        try:
            target = resolve_whisper_model(model_size)
        except Exception:
            target = model_size
        if is_local_target(target):
            logger.warning(
                f"模型 {model_size} 指向本地路径 {target}，加载失败不清理用户文件，请检查该目录是否完整"
            )
            return
        candidates = [
            Path(model_dir) / hf_cache_dirname(target),       # HF cache: models--org--name
            Path(model_dir) / f"whisper-{model_size}",        # 历史 modelscope 目录，顺手清掉
        ]
        for path in candidates:
            if path.exists():
                logger.info(f"清理损坏 cache: {path}")
                shutil.rmtree(path, ignore_errors=True)
    @staticmethod
    def is_torch_installed() -> bool:
        try:
            import torch
            return True
        except ImportError:
            return False

    @staticmethod
    def is_cuda() -> bool:
        if is_cuda_available():
            logger.info("CUDA 可用，使用 GPU 推理")
            return True
        logger.info("未检测到可用的 CUDA，使用 CPU 推理")
        return False

    def _transcribe_with_model(self, file_path: str) -> TranscriptResult:
        """使用当前已加载的模型完成一次转写（调用与迭代都可能抛 CUDA 错误）。"""
        segments_raw, info = self.model.transcribe(file_path)

        segments = []
        full_text = ""

        for seg in segments_raw:
            text = seg.text.strip()
            full_text += text + " "
            segments.append(TranscriptSegment(
                start=seg.start,
                end=seg.end,
                text=text
            ))

        return TranscriptResult(
            language=info.language,
            full_text=full_text.strip(),
            segments=segments,
            raw=info
        )

    @timeit
    def transcript(self, file_path: str) -> TranscriptResult:
        try:
            return self._transcribe_with_model(file_path)
        except Exception as e:
            if self.device != "cuda":
                logger.error(f"转写失败：{e}")
                raise

            # 部分 CUDA 运行库缺失（如 cublas64_12.dll）只在推理阶段才暴露：
            # 此时切换 CPU 重建模型并重试，不清理模型缓存。
            logger.warning(f"whisper-{self.model_size} 在 CUDA 上转写失败：{e}；回退到 CPU 重试")
            self.device = "cpu"
            if self.compute_type == "float16":
                self.compute_type = "int8"

        model_dir = get_model_dir("whisper")
        try:
            self.model = self._build_model(self.model_size, model_dir)
            return self._transcribe_with_model(file_path)
        except Exception as cpu_exc:
            logger.error(f"CPU 转写失败：{cpu_exc}")
            raise


    def on_finish(self,video_path:str,result: TranscriptResult)->None:
        print("转写完成")
        transcription_finished.send({
            "file_path": video_path,
        })

