import threading
import time

import pytest

from app.services.task_serial_executor import ConcurrentTaskExecutor


def test_different_videos_run_in_parallel():
    executor = ConcurrentTaskExecutor(max_workers=2)
    lock = threading.Lock()
    both_started = threading.Event()
    release = threading.Event()
    active = 0
    peak = 0

    def work():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                both_started.set()
        release.wait(3)
        with lock:
            active -= 1

    try:
        for index in range(2):
            reservation, active_task = executor.reserve(f"video-{index}", f"task-{index}")
            assert active_task is None
            executor.start(reservation, work)
        assert both_started.wait(1)
        assert peak == 2
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_bounded_pool_queues_extra_video():
    executor = ConcurrentTaskExecutor(max_workers=1)
    first_started = threading.Event()
    second_started = threading.Event()
    release = threading.Event()

    def first():
        first_started.set()
        release.wait(3)

    def second():
        second_started.set()

    try:
        first_reservation, _ = executor.reserve("video-a", "task-a")
        executor.start(first_reservation, first)
        assert first_started.wait(1)
        second_reservation, _ = executor.reserve("video-b", "task-b")
        assert second_reservation.state == "QUEUED"
        executor.start(second_reservation, second)
        assert not second_started.wait(0.1)
        release.set()
        assert second_started.wait(1)
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_duplicate_key_or_task_id_is_rejected_while_active():
    executor = ConcurrentTaskExecutor(max_workers=2)
    release = threading.Event()
    started = threading.Event()

    def work():
        started.set()
        release.wait(3)

    try:
        first, _ = executor.reserve("video-a", "task-a")
        executor.start(first, work)
        assert started.wait(1)

        duplicate_key, active = executor.reserve("video-a", "task-b")
        assert duplicate_key is None
        assert active.task_id == "task-a"
        assert active.state == "RUNNING"

        duplicate_id, active = executor.reserve("video-b", "task-a")
        assert duplicate_id is None
        assert active.task_id == "task-a"
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_failure_notifies_and_releases_reservation():
    executor = ConcurrentTaskExecutor(max_workers=1)
    failure = threading.Event()
    captured = []

    def fail():
        raise RuntimeError("boom")

    def on_error(task_id, exc):
        captured.append((task_id, str(exc)))
        failure.set()

    try:
        reservation, _ = executor.reserve("video-a", "task-a")
        executor.start(reservation, fail, on_error)
        assert failure.wait(1)
    finally:
        executor.shutdown(wait=True)
    assert captured == [("task-a", "boom")]

    retry, active = executor.reserve("video-a", "task-b")
    assert active is None
    executor.release(retry)


def test_submit_failure_releases_reservation(monkeypatch):
    executor = ConcurrentTaskExecutor(max_workers=1)

    def broken_submit(*args, **kwargs):
        raise RuntimeError("pool closed")

    try:
        reservation, _ = executor.reserve("video-a", "task-a")
        monkeypatch.setattr(executor._pool, "submit", broken_submit)
        with pytest.raises(RuntimeError, match="pool closed"):
            executor.start(reservation, lambda: None)
        retry, active = executor.reserve("video-a", "task-b")
        assert active is None
        executor.release(retry)
    finally:
        executor.shutdown(wait=True)


def test_worker_count_must_be_positive():
    with pytest.raises(ValueError):
        ConcurrentTaskExecutor(max_workers=0)
