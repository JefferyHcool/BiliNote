import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


@dataclass
class TaskReservation:
    key: str
    task_id: str
    state: str = "QUEUED"


@dataclass(frozen=True)
class ActiveTask:
    task_id: str
    state: str


class ConcurrentTaskExecutor:
    """有界线程池；同一任务标识在完整执行期间只能占用一次。"""

    def __init__(self, max_workers: int | None = None):
        workers = int(os.getenv("TASK_MAX_WORKERS", "2")) if max_workers is None else max_workers
        if workers < 1:
            raise ValueError("TASK_MAX_WORKERS must be at least 1")
        self._max_workers = workers
        self._lock = threading.Lock()
        self._active_by_key: dict[str, TaskReservation] = {}
        self._active_by_task: dict[str, TaskReservation] = {}
        self._pool = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="bili-note")

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def reserve(self, key: str, task_id: str) -> tuple[Optional[TaskReservation], Optional[ActiveTask]]:
        with self._lock:
            existing = self._active_by_key.get(key) or self._active_by_task.get(task_id)
            if existing is not None:
                return None, ActiveTask(task_id=existing.task_id, state=existing.state)
            reservation = TaskReservation(key=key, task_id=task_id)
            self._active_by_key[key] = reservation
            self._active_by_task[task_id] = reservation
            return reservation, None

    def start(
        self,
        reservation: TaskReservation,
        fn: Callable[[], Any],
        on_error: Optional[Callable[[str, Exception], None]] = None,
    ) -> None:
        with self._lock:
            if self._active_by_task.get(reservation.task_id) is not reservation:
                raise RuntimeError("Task reservation is no longer active")
            try:
                self._pool.submit(self._run, reservation, fn, on_error)
            except Exception:
                self._release_locked(reservation)
                raise

    def release(self, reservation: TaskReservation) -> None:
        with self._lock:
            self._release_locked(reservation)

    def _release_locked(self, reservation: TaskReservation) -> None:
        if self._active_by_key.get(reservation.key) is reservation:
            del self._active_by_key[reservation.key]
        if self._active_by_task.get(reservation.task_id) is reservation:
            del self._active_by_task[reservation.task_id]

    def _run(
        self,
        reservation: TaskReservation,
        fn: Callable[[], Any],
        on_error: Optional[Callable[[str, Exception], None]],
    ) -> None:
        try:
            with self._lock:
                reservation.state = "RUNNING"
            fn()
        except Exception as exc:
            logger.exception("后台任务异常 (task_id=%s)", reservation.task_id)
            if on_error is not None:
                try:
                    on_error(reservation.task_id, exc)
                except Exception:
                    logger.exception("记录后台任务失败状态时出错 (task_id=%s)", reservation.task_id)
        finally:
            self.release(reservation)

    def shutdown(self, wait: bool = True):
        self._pool.shutdown(wait=wait)


# 保持旧导入名可用
SerialTaskExecutor = ConcurrentTaskExecutor
task_serial_executor = ConcurrentTaskExecutor()
