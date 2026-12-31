from __future__ import annotations

import ipaddress
import re
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.services.markdown_export import ExportError, MarkdownExportService

_LOCAL_ORIGIN = re.compile(
    r"^(?:"
    r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?"
    r"|tauri://localhost"
    r"|https?://tauri\.localhost"
    r")$",
    re.I,
)

_service: MarkdownExportService | None = None


def get_export_service() -> MarkdownExportService:
    global _service
    if _service is None:
        _service = MarkdownExportService()
    return _service


def require_local_export_request(request: Request) -> None:
    if request.headers.get("x-bilinote-export") != "1":
        raise HTTPException(status_code=403, detail="缺少本地导出校验头")

    client = request.client
    if client is None:
        raise HTTPException(status_code=403, detail="无法确认请求来源")
    try:
        address = ipaddress.ip_address(client.host)
    except ValueError:
        if client.host != "localhost":
            raise HTTPException(status_code=403, detail="只允许本机访问导出接口") from None
    else:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not address.is_loopback:
            raise HTTPException(status_code=403, detail="只允许本机访问导出接口")

    origin = request.headers.get("origin")
    if origin and not _LOCAL_ORIGIN.fullmatch(origin):
        raise HTTPException(status_code=403, detail="只允许本地页面使用导出接口")


class ExportSettingsUpdate(BaseModel):
    ask_before_export: bool


class ExportJobCreate(BaseModel):
    title: str = "note"
    content: str


def _call(action: Callable[..., Any], *args: Any) -> Any:
    try:
        return action(*args)
    except ExportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


router = APIRouter(
    prefix="/export",
    tags=["markdown-export"],
    dependencies=[Depends(require_local_export_request)],
)


@router.get("/settings")
def get_settings(service: MarkdownExportService = Depends(get_export_service)) -> dict[str, Any]:
    return service.get_settings()


@router.patch("/settings")
def update_settings(
    payload: ExportSettingsUpdate,
    service: MarkdownExportService = Depends(get_export_service),
) -> dict[str, Any]:
    return _call(service.update_settings, payload.ask_before_export)


@router.post("/settings/pick-directory")
def pick_directory(
    service: MarkdownExportService = Depends(get_export_service),
) -> dict[str, Any]:
    return _call(service.pick_directory)


@router.get("/jobs")
def list_jobs(service: MarkdownExportService = Depends(get_export_service)) -> dict[str, Any]:
    return {"jobs": service.list_jobs()}


@router.post("/jobs")
def create_job(
    payload: ExportJobCreate,
    service: MarkdownExportService = Depends(get_export_service),
) -> dict[str, Any]:
    return _call(service.create_job, payload.title, payload.content)


@router.get("/jobs/{job_id}")
def get_job(
    job_id: str,
    service: MarkdownExportService = Depends(get_export_service),
) -> dict[str, Any]:
    return _call(service.get_job, job_id)


@router.delete("/jobs")
def clear_finished_jobs(
    service: MarkdownExportService = Depends(get_export_service),
) -> dict[str, Any]:
    return {"removed": service.clear_finished_jobs()}


@router.post("/jobs/{job_id}/open")
def open_job(
    job_id: str,
    service: MarkdownExportService = Depends(get_export_service),
) -> dict[str, bool]:
    _call(service.open_job, job_id)
    return {"ok": True}


@router.post("/jobs/{job_id}/reveal")
def reveal_job(
    job_id: str,
    service: MarkdownExportService = Depends(get_export_service),
) -> dict[str, bool]:
    _call(service.reveal_job, job_id)
    return {"ok": True}


@router.post("/open-directory")
def open_directory(
    service: MarkdownExportService = Depends(get_export_service),
) -> dict[str, bool]:
    _call(service.open_directory)
    return {"ok": True}
