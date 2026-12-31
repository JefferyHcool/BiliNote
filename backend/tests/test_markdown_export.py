from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import markdown_export as export_router
from app.services import markdown_export
from app.services.markdown_export import (
    MarkdownExportService,
    _sanitize_file_stem,
)


FINAL_STATUSES = {"completed", "failed", "cancelled"}
EXPORT_HEADER = {"X-BiliNote-Export": "1", "Origin": "http://127.0.0.1:3115"}


def make_service(tmp_path: Path, *, ask: bool = False, chunk_size: int = 7) -> MarkdownExportService:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "export_settings.json").write_text(
        json.dumps({"directory": str(tmp_path / "exports"), "ask_before_export": ask}),
        encoding="utf-8",
    )
    return MarkdownExportService(data_dir=data_dir, chunk_size=chunk_size)


def test_native_dialog_uses_packaged_entrypoint_when_frozen(tmp_path: Path, monkeypatch):
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        return subprocess.CompletedProcess(args, 0, '{"path": "' + str(tmp_path / "输出").replace("\\", "\\\\") + '"}\n', "")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(markdown_export.subprocess, "run", fake_run)

    selected = markdown_export._run_native_dialog("directory", str(tmp_path))

    assert captured["args"][:4] == [sys.executable, "--native-dialog", "directory", str(tmp_path)]
    assert selected == str(tmp_path / "输出")


def wait_for_job(
    service: MarkdownExportService, job_id: str, *, timeout: float = 10.0
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = service.get_job(job_id)
        if job["status"] in FINAL_STATUSES:
            return job
        time.sleep(0.02)
    raise AssertionError(f"export job {job_id} did not finish within {timeout}s")


def wait_for_jobs(
    service: MarkdownExportService, job_ids: list[str], *, timeout: float = 10.0
) -> list[dict]:
    return [wait_for_job(service, job_id, timeout=timeout) for job_id in job_ids]


def test_sanitize_file_stem_handles_reserved_and_invalid_characters():
    assert _sanitize_file_stem('我的:笔记/测试?*"') == "我的_笔记_测试___"
    assert _sanitize_file_stem("CON") == "_CON"
    assert _sanitize_file_stem("...") == "note"
    assert _sanitize_file_stem("笔记.md") == "笔记"


def test_automatic_export_keeps_existing_file_and_increments_name(tmp_path: Path):
    service = make_service(tmp_path)
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "同名.md").write_text("old content", encoding="utf-8")

    content = "# 标题\n\n你好，Markdown。"
    job = service.create_job("同名", content)
    finished = wait_for_job(service, job["id"])

    assert finished["status"] == "completed"
    assert finished["error"] is None
    target = Path(finished["path"])
    assert target.name == "同名 (1).md"
    assert target.read_text(encoding="utf-8") == content
    assert (exports / "同名.md").read_text(encoding="utf-8") == "old content"
    assert finished["bytes_written"] == len(content.encode("utf-8"))
    assert not list(exports.glob("*.tmp"))


def test_parallel_exports_with_same_title_get_distinct_paths(tmp_path: Path):
    service = make_service(tmp_path)
    first = service.create_job("并发", "first")
    second = service.create_job("并发", "second")
    finished = wait_for_jobs(service, [first["id"], second["id"]])

    assert {job["status"] for job in finished} == {"completed"}
    paths = {Path(job["path"]) for job in finished}
    assert len(paths) == 2
    assert {path.name for path in paths} == {"并发.md", "并发 (1).md"}
    assert {path.read_text(encoding="utf-8") for path in paths} == {"first", "second"}


def test_ask_before_export_uses_selected_path_and_adds_markdown_suffix(tmp_path: Path, monkeypatch):
    service = make_service(tmp_path, ask=True)
    chosen = tmp_path / "chosen" / "custom-note"
    monkeypatch.setattr(service, "_pick_save_path", lambda initial, filename: str(chosen))

    job = service.create_job("笔记", "asked body")
    finished = wait_for_job(service, job["id"])

    assert finished["status"] == "completed"
    target = Path(finished["path"])
    assert target == chosen.with_name("custom-note.md")
    assert target.read_text(encoding="utf-8") == "asked body"


def test_ask_before_export_cancel_leaves_no_file(tmp_path: Path, monkeypatch):
    service = make_service(tmp_path, ask=True)
    monkeypatch.setattr(service, "_pick_save_path", lambda initial, filename: None)

    job = service.create_job("取消", "body")
    finished = wait_for_job(service, job["id"])

    assert finished["status"] == "cancelled"
    assert finished["error"] is None
    assert finished["path"] is None
    assert list((tmp_path / "exports").glob("*")) == []


def test_failed_export_reports_error(tmp_path: Path, monkeypatch):
    service = make_service(tmp_path, ask=True)
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file", encoding="utf-8")
    monkeypatch.setattr(
        service, "_pick_save_path", lambda initial, filename: str(blocker / "note.md")
    )

    job = service.create_job("失败", "body")
    finished = wait_for_job(service, job["id"])

    assert finished["status"] == "failed"
    assert finished["error"]
    assert not list(tmp_path.glob("**/*.tmp"))


def test_settings_update_and_directory_pick_persist(tmp_path: Path, monkeypatch):
    service = make_service(tmp_path)
    assert service.update_settings(True)["ask_before_export"] is True

    picked = tmp_path / "picked"
    picked.mkdir()
    monkeypatch.setattr(service, "_pick_directory", lambda initial: str(picked))
    updated = service.pick_directory()

    assert updated["directory"] == str(picked)
    assert updated["ask_before_export"] is True

    restarted = MarkdownExportService(data_dir=tmp_path / "data")
    assert restarted.get_settings() == {
        "directory": str(picked),
        "ask_before_export": True,
    }


def test_history_recovers_interrupted_job_and_removes_temporary_file(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "export_settings.json").write_text(
        json.dumps({"directory": str(tmp_path / "exports"), "ask_before_export": False}),
        encoding="utf-8",
    )
    temporary = tmp_path / "partial.tmp"
    temporary.write_text("partial", encoding="utf-8")
    (data_dir / "export_jobs.json").write_text(
        json.dumps(
            [
                {
                    "id": "interrupted",
                    "title": "中断",
                    "status": "running",
                    "filename": "中断.md",
                    "path": str(tmp_path / "exports" / "中断.md"),
                    "bytes_written": 3,
                    "bytes_total": 20,
                    "error": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "updated_at": "2026-01-01T00:00:01+00:00",
                    "finished_at": None,
                    "temp_path": str(temporary),
                }
            ]
        ),
        encoding="utf-8",
    )

    service = MarkdownExportService(data_dir=data_dir)

    recovered = service.get_job("interrupted")
    assert recovered["status"] == "failed"
    assert recovered["error"] == "应用重启，导出已中断"
    assert recovered["finished_at"]
    assert not temporary.exists()


def test_open_and_reveal_completed_job_use_exported_file(tmp_path: Path, monkeypatch):
    service = make_service(tmp_path)
    job = service.create_job("打开", "body")
    finished = wait_for_job(service, job["id"])
    opened: list[Path] = []
    revealed: list[Path] = []
    monkeypatch.setattr(service, "_open_target", lambda path: opened.append(path))
    monkeypatch.setattr(service, "_reveal_target", lambda path: revealed.append(path))

    service.open_job(job["id"])
    service.reveal_job(job["id"])

    assert opened == [Path(finished["path"])]
    assert revealed == [Path(finished["path"])]

    with pytest.raises(Exception) as missing:
        service.open_job("missing")
    assert getattr(missing.value, "status_code", None) == 404


def make_api_client(service: MarkdownExportService, client_address=("127.0.0.1", 50000)):
    app = FastAPI()
    app.include_router(export_router.router, prefix="/api")
    app.dependency_overrides[export_router.get_export_service] = lambda: service
    return TestClient(app, client=client_address)


def test_export_api_requires_local_caller_and_export_header(tmp_path: Path):
    service = make_service(tmp_path)
    local = make_api_client(service)
    with local:
        assert local.get("/api/export/settings").status_code == 403

        bad_origin = local.get(
            "/api/export/settings",
            headers={"X-BiliNote-Export": "1", "Origin": "https://evil.example"},
        )
        assert bad_origin.status_code == 403

        allowed = local.get("/api/export/settings", headers=EXPORT_HEADER)
        assert allowed.status_code == 200
        assert allowed.json()["ask_before_export"] is False

        for tauri_origin in ("http://tauri.localhost", "https://tauri.localhost", "tauri://localhost"):
            allowed_tauri = local.get(
                "/api/export/settings",
                headers={**EXPORT_HEADER, "Origin": tauri_origin},
            )
            assert allowed_tauri.status_code == 200

    remote = make_api_client(service, client_address=("192.168.1.50", 50000))
    with remote:
        denied = remote.get("/api/export/settings", headers=EXPORT_HEADER)
        assert denied.status_code == 403


def test_export_api_creates_and_lists_jobs(tmp_path: Path):
    service = make_service(tmp_path)
    client = make_api_client(service)
    with client:
        response = client.post(
            "/api/export/jobs",
            json={"title": "API 导出", "content": "# 内容"},
            headers=EXPORT_HEADER,
        )
        assert response.status_code == 200
        created = response.json()
        finished = wait_for_job(service, created["id"])

        assert finished["status"] == "completed"
        assert client.get("/api/export/jobs", headers=EXPORT_HEADER).json()["jobs"][0]["id"] == created["id"]
        assert client.get(
            "/api/export/jobs/nonexistent", headers=EXPORT_HEADER
        ).status_code == 404
