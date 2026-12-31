from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.utils.logger import get_logger

logger = get_logger(__name__)

ACTIVE_JOB_STATUSES = frozenset({"queued", "choosing_path", "running"})
MAX_HISTORY = 50
DEFAULT_CHUNK_SIZE = 64 * 1024
DIALOG_TIMEOUT_SECONDS = 600

_PUBLIC_JOB_FIELDS = (
    "id",
    "title",
    "status",
    "filename",
    "path",
    "bytes_written",
    "bytes_total",
    "error",
    "created_at",
    "updated_at",
    "finished_at",
)
_INVALID_FILENAME_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *{f"COM{index}" for index in range(1, 10)},
    *{f"LPT{index}" for index in range(1, 10)},
}


class ExportError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json_atomic(path: Path, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _default_data_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "data"


def _system_downloads_directory() -> Path:
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _Guid(ctypes.Structure):
                _fields_ = [
                    ("data1", wintypes.DWORD),
                    ("data2", wintypes.WORD),
                    ("data3", wintypes.WORD),
                    ("data4", ctypes.c_ubyte * 8),
                ]

            # FOLDERID_Downloads = {374DE290-123F-4565-9164-39C4925E467B}
            folder_id = _Guid(
                0x374DE290,
                0x123F,
                0x4565,
                (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B),
            )
            raw_path = ctypes.c_wchar_p()
            result = ctypes.windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(folder_id), 0, None, ctypes.byref(raw_path)
            )
            if result == 0 and raw_path.value:
                try:
                    return Path(raw_path.value)
                finally:
                    ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(raw_path, ctypes.c_void_p))
        except Exception:
            pass
    return Path.home() / "Downloads"


def _default_export_directory() -> Path:
    return _system_downloads_directory() / "BiliNote"


def _sanitize_file_stem(title: str) -> str:
    name = _INVALID_FILENAME_CHARS.sub("_", title or "")
    name = name.strip().rstrip(" .")
    if name.lower().endswith(".md"):
        name = name[:-3].rstrip(" .")
    if not name:
        name = "note"
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        name = f"_{name}"
    return name[:120].rstrip(" .") or "note"


def _absolute_directory(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ExportError("保存目录必须是绝对路径", 400)
    return path


def _target_path(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ExportError("保存路径必须是绝对路径", 400)
    if not path.name:
        raise ExportError("保存文件名无效", 400)
    if path.suffix.lower() != ".md":
        path = path.with_name(path.name + ".md")
    return path


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    return {field: job.get(field) for field in _PUBLIC_JOB_FIELDS}


def _friendly_error(error: Exception) -> str:
    if isinstance(error, ExportError):
        return str(error)
    if isinstance(error, PermissionError):
        return "没有写入权限，请检查保存目录或文件是否被占用"
    if isinstance(error, FileNotFoundError):
        return "保存目录或文件不存在，可能已被移动或删除"
    if isinstance(error, OSError):
        return f"写入失败：{error}"
    return f"导出失败：{error}"


def _native_dialog_path() -> Path:
    return Path(__file__).resolve().parents[1] / "utils" / "native_dialog.py"


def _run_native_dialog(
    mode: str, initial: str | None = None, filename: str | None = None
) -> str | None:
    if getattr(sys, "frozen", False):
        args = [sys.executable, "--native-dialog", mode, initial or ""]
    else:
        args = [sys.executable, str(_native_dialog_path()), mode, initial or ""]
    if mode == "save":
        args.append(filename or "note.md")

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DIALOG_TIMEOUT_SECONDS,
            creationflags=creation_flags,
        )
    except subprocess.TimeoutExpired as exc:
        raise ExportError("选择窗口等待超时，请重试", 504) from exc
    except OSError as exc:
        raise ExportError(f"无法启动系统选择框：{exc}", 500) from exc

    payload: dict[str, Any] | None = None
    for line in reversed([line.strip() for line in completed.stdout.splitlines() if line.strip()]):
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            payload = parsed
            break

    if payload is None:
        logger.error(
            "系统选择框没有返回有效结果 (rc=%s): %s", completed.returncode, completed.stderr
        )
        raise ExportError("无法打开系统选择框，请确认 Tkinter 可用", 500)
    if payload.get("error"):
        raise ExportError(str(payload["error"]), 500)
    if completed.returncode != 0:
        raise ExportError("系统选择框异常退出", 500)

    selected = payload.get("path")
    if selected is None or selected == "":
        return None
    return str(selected)


class MarkdownExportService:
    def __init__(self, data_dir: Path | None = None, chunk_size: int = DEFAULT_CHUNK_SIZE):
        self._data_dir = Path(data_dir or _default_data_dir())
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._settings_path = self._data_dir / "export_settings.json"
        self._jobs_path = self._data_dir / "export_jobs.json"
        self._chunk_size = max(1, int(chunk_size))
        self._lock = threading.RLock()
        self._dialog_lock = threading.Lock()
        self._reserved_paths: set[str] = set()
        self._settings = self._load_settings()
        self._jobs, recovered = self._load_jobs()
        if recovered:
            with self._lock:
                self._save_jobs_locked_best_effort()

    def _default_directory(self) -> Path:
        return _default_export_directory()

    def _load_settings(self) -> dict[str, Any]:
        data: Any = {}
        try:
            if self._settings_path.is_file():
                data = json.loads(self._settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}

        directory = data.get("directory")
        path: Path | None = None
        if isinstance(directory, str) and directory.strip():
            try:
                candidate = Path(directory).expanduser()
                if candidate.is_absolute():
                    path = candidate
            except (OSError, RuntimeError):
                path = None
        if path is None:
            path = self._default_directory()

        return {
            "directory": str(path),
            "ask_before_export": bool(data.get("ask_before_export", False)),
        }

    def _load_jobs(self) -> tuple[list[dict[str, Any]], bool]:
        if not self._jobs_path.is_file():
            return [], False
        try:
            raw = json.loads(self._jobs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("导出历史文件无法读取，已忽略")
            return [], False
        if not isinstance(raw, list):
            return [], False

        now = _utc_now()
        jobs: list[dict[str, Any]] = []
        recovered = False
        for item in raw:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            job = dict(item)
            job.setdefault("title", "note")
            job.setdefault("status", "failed")
            job.setdefault("filename", None)
            job.setdefault("path", None)
            job.setdefault("bytes_written", 0)
            job.setdefault("bytes_total", 0)
            job.setdefault("error", None)
            job.setdefault("created_at", now)
            job.setdefault("updated_at", job.get("created_at") or now)
            job.setdefault("finished_at", None)
            job.setdefault("temp_path", None)

            if job.get("status") in ACTIVE_JOB_STATUSES:
                temp_path = job.get("temp_path")
                if isinstance(temp_path, str) and temp_path:
                    try:
                        Path(temp_path).unlink(missing_ok=True)
                    except OSError:
                        logger.warning("无法清理中断导出的临时文件：%s", temp_path)
                job["status"] = "failed"
                job["error"] = "应用重启，导出已中断"
                job["finished_at"] = now
                job["updated_at"] = now
                job["temp_path"] = None
                recovered = True

            jobs.append(job)

        jobs.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        if len(jobs) > MAX_HISTORY:
            jobs = jobs[:MAX_HISTORY]
            recovered = True
        return jobs, recovered

    def _save_settings_locked(self) -> None:
        try:
            _write_json_atomic(self._settings_path, self._settings)
        except OSError as exc:
            raise ExportError(f"无法保存导出设置：{exc}", 500) from exc

    def _save_jobs_locked(self) -> None:
        _write_json_atomic(self._jobs_path, self._jobs)

    def _save_jobs_locked_best_effort(self) -> None:
        try:
            self._save_jobs_locked()
        except OSError as exc:
            logger.warning("保存导出历史失败：%s", exc)

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._settings)

    def update_settings(self, ask_before_export: bool) -> dict[str, Any]:
        with self._lock:
            updated = {**self._settings, "ask_before_export": bool(ask_before_export)}
            previous = self._settings
            self._settings = updated
            try:
                self._save_settings_locked()
            except ExportError:
                self._settings = previous
                raise
            return dict(updated)

    def _pick_directory(self, initial: str) -> str | None:
        with self._dialog_lock:
            return _run_native_dialog("directory", initial)

    def _pick_save_path(self, initial: str, filename: str) -> str | None:
        with self._dialog_lock:
            return _run_native_dialog("save", initial, filename)

    def pick_directory(self) -> dict[str, Any]:
        initial = str(self._settings.get("directory") or "")
        selected = self._pick_directory(initial)
        if not selected:
            return self.get_settings()

        path = _absolute_directory(selected)
        if path.exists() and not path.is_dir():
            raise ExportError("请选择一个文件夹作为保存目录", 400)
        with self._lock:
            previous = self._settings
            self._settings = {**self._settings, "directory": str(path)}
            try:
                self._save_settings_locked()
            except ExportError:
                self._settings = previous
                raise
            return dict(self._settings)

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [_public_job(job) for job in self._jobs]

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._find_job_locked(job_id)
            if job is None:
                raise ExportError("导出任务不存在", 404)
            return _public_job(job)

    def _find_job_locked(self, job_id: str) -> dict[str, Any] | None:
        for job in self._jobs:
            if job.get("id") == job_id:
                return job
        return None

    def _trim_history_locked(self) -> None:
        while len(self._jobs) > MAX_HISTORY:
            removable = next(
                (
                    index
                    for index in range(len(self._jobs) - 1, -1, -1)
                    if self._jobs[index].get("status") not in ACTIVE_JOB_STATUSES
                ),
                None,
            )
            if removable is None:
                break
            self._jobs.pop(removable)

    def _set_job_fields(self, job_id: str, *, persist: bool = False, **fields: Any) -> None:
        with self._lock:
            job = self._find_job_locked(job_id)
            if job is None:
                return
            job.update(fields)
            job["updated_at"] = _utc_now()
            if persist:
                self._save_jobs_locked_best_effort()

    def _finish_job(self, job_id: str, status: str, error: str | None = None) -> None:
        with self._lock:
            job = self._find_job_locked(job_id)
            if job is None:
                return
            now = _utc_now()
            job["status"] = status
            job["error"] = error
            job["finished_at"] = now
            job["updated_at"] = now
            job["temp_path"] = None
            self._save_jobs_locked_best_effort()

    def create_job(self, title: str, content: str) -> dict[str, Any]:
        display_title = (title or "").strip() or "note"
        base_name = _sanitize_file_stem(display_title)
        now = _utc_now()
        job = {
            "id": uuid.uuid4().hex,
            "title": display_title,
            "status": "queued",
            "filename": f"{base_name}.md",
            "path": None,
            "bytes_written": 0,
            "bytes_total": len(content.encode("utf-8")),
            "error": None,
            "created_at": now,
            "updated_at": now,
            "finished_at": None,
            "temp_path": None,
        }
        with self._lock:
            self._jobs.insert(0, job)
            self._trim_history_locked()
            self._save_jobs_locked_best_effort()

        thread = threading.Thread(
            target=self._run_job,
            args=(job["id"], content),
            name=f"markdown-export-{job['id'][:8]}",
            daemon=True,
        )
        try:
            thread.start()
        except RuntimeError:
            self._finish_job(job["id"], "failed", "无法启动导出线程")
        return _public_job(job)

    def clear_finished_jobs(self) -> int:
        with self._lock:
            before = len(self._jobs)
            self._jobs = [
                job for job in self._jobs if job.get("status") in ACTIVE_JOB_STATUSES
            ]
            removed = before - len(self._jobs)
            if removed:
                self._save_jobs_locked_best_effort()
            return removed

    def _reservation_key(self, path: Path) -> str:
        return os.path.normcase(os.path.abspath(str(path)))

    def _reserve_unique_path_locked(self, directory: Path, base_name: str) -> Path:
        for index in range(10_000):
            name = f"{base_name}.md" if index == 0 else f"{base_name} ({index}).md"
            candidate = directory / name
            key = self._reservation_key(candidate)
            if key in self._reserved_paths or candidate.exists():
                continue
            self._reserved_paths.add(key)
            return candidate
        raise ExportError("同名文件过多，请更换标题或保存目录", 409)

    def _reserve_unique_path(self, directory: Path, base_name: str) -> Path:
        with self._lock:
            return self._reserve_unique_path_locked(directory, base_name)

    def _release_reserved_path(self, path: Path | None) -> None:
        if path is None:
            return
        with self._lock:
            self._reserved_paths.discard(self._reservation_key(path))

    def _run_job(self, job_id: str, content: str) -> None:
        target: Path | None = None
        reserved_target: Path | None = None
        temporary_path: Path | None = None
        is_automatic = False

        try:
            with self._lock:
                job = self._find_job_locked(job_id)
                if job is None:
                    return
                base_name = _sanitize_file_stem(str(job.get("title") or "note"))
                settings = dict(self._settings)

            directory = _absolute_directory(str(settings.get("directory") or ""))
            if settings.get("ask_before_export"):
                self._set_job_fields(
                    job_id,
                    persist=True,
                    status="choosing_path",
                    path=None,
                    filename=f"{base_name}.md",
                    error=None,
                )
                selected = self._pick_save_path(str(directory), f"{base_name}.md")
                if not selected:
                    self._finish_job(job_id, "cancelled")
                    return
                target = _target_path(selected)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_dir():
                    raise ExportError("目标路径是一个文件夹", 400)
            else:
                directory.mkdir(parents=True, exist_ok=True)
                if not directory.is_dir():
                    raise ExportError("保存目录不可用", 400)
                target = self._reserve_unique_path(directory, base_name)
                reserved_target = target
                is_automatic = True

            data = content.encode("utf-8")
            total = len(data)
            temporary_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")

            self._set_job_fields(
                job_id,
                persist=True,
                status="running",
                path=str(target),
                filename=target.name,
                bytes_total=total,
                bytes_written=0,
                error=None,
                temp_path=str(temporary_path),
            )

            written = 0
            with temporary_path.open("wb") as handle:
                for start in range(0, total, self._chunk_size):
                    handle.write(data[start : start + self._chunk_size])
                    written += len(data[start : start + self._chunk_size])
                    with self._lock:
                        job = self._find_job_locked(job_id)
                        if job is not None:
                            job["bytes_written"] = written
                            job["updated_at"] = _utc_now()
                handle.flush()
                os.fsync(handle.fileno())

            if is_automatic and target.exists():
                with self._lock:
                    old_target = target
                    target = self._reserve_unique_path_locked(target.parent, base_name)
                    self._reserved_paths.discard(self._reservation_key(old_target))
                    reserved_target = target
                    job = self._find_job_locked(job_id)
                    if job is not None:
                        job["path"] = str(target)
                        job["filename"] = target.name
                        job["updated_at"] = _utc_now()

            os.replace(temporary_path, target)
            temporary_path = None
            if reserved_target is not None:
                self._release_reserved_path(reserved_target)
                reserved_target = None

            with self._lock:
                job = self._find_job_locked(job_id)
                if job is not None:
                    now = _utc_now()
                    job["status"] = "completed"
                    job["bytes_written"] = total
                    job["path"] = str(target)
                    job["filename"] = target.name
                    job["error"] = None
                    job["finished_at"] = now
                    job["updated_at"] = now
                    job["temp_path"] = None
                    self._save_jobs_locked_best_effort()
            logger.info("Markdown 导出完成：%s", target)
        except Exception as exc:
            logger.warning("Markdown 导出失败：%s", exc, exc_info=True)
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("无法清理临时文件：%s", temporary_path)
            self._finish_job(job_id, "failed", _friendly_error(exc))
        finally:
            self._release_reserved_path(reserved_target)

    def _open_target(self, path: Path) -> None:
        if os.name == "nt":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])

    def _reveal_target(self, path: Path) -> None:
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])

    def _open_folder(self, directory: Path) -> None:
        if os.name == "nt":
            os.startfile(directory)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(directory)])
        else:
            subprocess.Popen(["xdg-open", str(directory)])

    def _completed_job_file(self, job_id: str) -> Path:
        with self._lock:
            job = self._find_job_locked(job_id)
            if job is None:
                raise ExportError("导出任务不存在", 404)
            if job.get("status") != "completed":
                raise ExportError("导出尚未完成", 409)
            raw_path = job.get("path")
        if not raw_path:
            raise ExportError("导出文件路径不存在", 404)
        path = Path(str(raw_path))
        if not path.is_file():
            raise ExportError("导出的文件已不存在", 404)
        return path

    def open_job(self, job_id: str) -> None:
        self._open_target(self._completed_job_file(job_id))

    def reveal_job(self, job_id: str) -> None:
        self._reveal_target(self._completed_job_file(job_id))

    def open_directory(self) -> None:
        with self._lock:
            raw_directory = str(self._settings.get("directory") or "")
        directory = _absolute_directory(raw_directory)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ExportError(f"无法创建保存目录：{exc}", 500) from exc
        if not directory.is_dir():
            raise ExportError("保存目录不可用", 400)
        self._open_folder(directory)
