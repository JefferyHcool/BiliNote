import logging
import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

logger = logging.getLogger(__name__)


def _log_future_error(future: Future) -> None:
    """吞掉「没人 await」的任务异常，但必须留日志，否则失败任务完全静默。"""
    exc = future.exception()
    if exc is not None:
        logger.error("后台任务异常: %s", exc, exc_info=exc)


class ConcurrentTaskExecutor:
    """有界线程池，负责把笔记任务排队执行。

    - 默认 1 个 worker（串行）：whisper 转写本身吃满 CPU/显存，并发跑反而互相拖慢
      甚至 OOM；需要并行时设 TASK_MAX_WORKERS。
    - 提供 submit()（不阻塞，返回 Future）：调用方（HTTP 路由）不用陪跑几十分钟，
      避免 BackgroundTasks 那种「请求线程 + 任务线程」的双份占用。
    - run() 保留阻塞语义，兼容旧调用与单测；但**禁止在池内 worker 上调用**——
      那会把自己唯一的 worker 占住再等它，内层任务永远排不上，池永久死锁。
    """

    def __init__(self, max_workers: int | None = None):
        self._max_workers = max_workers or int(os.getenv("TASK_MAX_WORKERS", "1"))
        self._pool = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="note-task",
        )
        self._worker_threads = threading.local()

    def _mark_worker(self) -> None:
        self._worker_threads.in_pool = True

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
        def _wrapped() -> Any:
            self._mark_worker()
            return fn(*args, **kwargs)

        future = self._pool.submit(_wrapped)
        future.add_done_callback(_log_future_error)
        return future

    def run(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if getattr(self._worker_threads, "in_pool", False):
            # 已经在池内：直接同步执行，再 submit 只会死锁（见类文档）。
            logger.warning("run() 在任务线程内被调用，改为直接执行以避免线程池死锁")
            return fn(*args, **kwargs)
        future: Future = self.submit(fn, *args, **kwargs)
        return future.result()

    def shutdown(self, wait: bool = True):
        self._pool.shutdown(wait=wait)


# 保持向后兼容的导出名
SerialTaskExecutor = ConcurrentTaskExecutor
task_serial_executor = ConcurrentTaskExecutor()
