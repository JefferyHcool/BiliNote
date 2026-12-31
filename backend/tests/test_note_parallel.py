import json
import threading

import pytest
from fastapi import HTTPException

from app.routers import note as note_router
from app.services.task_serial_executor import ConcurrentTaskExecutor
from app.utils import note_status


def _request(task_id=None, url="https://youtu.be/dQw4w9WgXcQ"):
    return note_router.VideoRequest(
        video_url=url,
        platform="youtube",
        quality="fast",
        model_name="test-model",
        provider_id="test-provider",
        task_id=task_id,
        prefetched_transcript={
            "language": "zh",
            "segments": [{"start": 0, "end": 1, "text": "test"}],
        },
    )


def _body(response):
    return json.loads(response.body)


@pytest.fixture
def isolated_router(tmp_path, monkeypatch):
    executor = ConcurrentTaskExecutor(max_workers=2)
    monkeypatch.setattr(note_router, "NOTE_OUTPUT_DIR", str(tmp_path / "results"))
    monkeypatch.setattr(note_status, "NOTE_OUTPUT_DIR", tmp_path / "results")
    monkeypatch.setattr(note_router, "task_serial_executor", executor)
    monkeypatch.setenv("TASK_WORKSPACE_DIR", str(tmp_path / "workspaces"))
    yield executor
    executor.shutdown(wait=True)


def test_router_accepts_distinct_videos_without_waiting(isolated_router, monkeypatch):
    executor = isolated_router
    lock = threading.Lock()
    both_started = threading.Event()
    release = threading.Event()
    active = 0
    peak = 0

    def fake_run(task_id, *args):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                both_started.set()
        release.wait(3)
        with lock:
            active -= 1

    monkeypatch.setattr(note_router, "run_note_task", fake_run)
    try:
        first = _body(note_router.generate_note(_request()))
        second = _body(note_router.generate_note(_request(url="https://www.youtube.com/watch?v=abcdefghijk")))
        assert first["code"] == 0
        assert second["code"] == 0
        assert first["data"]["task_id"] != second["data"]["task_id"]
        assert both_started.wait(1)
        assert peak == 2
    finally:
        release.set()


def test_router_blocks_active_duplicates_and_retry_without_writing(isolated_router, monkeypatch):
    executor = isolated_router
    started = threading.Event()
    release = threading.Event()
    calls = []

    def fake_run(task_id, *args):
        calls.append(task_id)
        started.set()
        release.wait(3)

    monkeypatch.setattr(note_router, "run_note_task", fake_run)
    try:
        first = _body(note_router.generate_note(_request()))
        task_id = first["data"]["task_id"]
        assert first["code"] == 0
        assert started.wait(1)

        duplicate = _body(note_router.generate_note(
            _request(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ&utm_source=shared")
        ))
        assert duplicate["code"] == 409
        assert duplicate["data"]["reason"] == "duplicate_active_task"
        assert duplicate["data"]["existing_task"]["task_id"] == task_id

        retry_new_id = _body(note_router.generate_note(_request(task_id="retry-task")))
        assert retry_new_id["code"] == 409
        retry_same_id = _body(note_router.generate_note(_request(task_id=task_id)))
        assert retry_same_id["code"] == 409
        assert calls == [task_id]

        results = note_router.NOTE_OUTPUT_DIR
        assert not (note_router.Path(results) / "retry-task.status.json").exists()
        with open(note_router.Path(results) / f"{task_id}.status.json", encoding="utf-8") as file:
            assert json.load(file)["status"] == "PENDING"
    finally:
        release.set()


def test_start_failure_releases_and_marks_failed(isolated_router, monkeypatch):
    executor = isolated_router

    def broken_start(*args, **kwargs):
        raise RuntimeError("cannot schedule")

    monkeypatch.setattr(executor, "start", broken_start)
    with pytest.raises(HTTPException) as error:
        note_router.generate_note(_request())
    assert error.value.status_code == 500

    retry, active = executor.reserve("youtube:dQw4w9WgXcQ", "another-task")
    assert active is None
    executor.release(retry)
    status_files = list(note_router.Path(note_router.NOTE_OUTPUT_DIR).glob("*.status.json"))
    assert len(status_files) == 1
    with open(status_files[0], encoding="utf-8") as file:
        status = json.load(file)
    assert status["status"] == "FAILED"
    assert "cannot schedule" in status["message"]
