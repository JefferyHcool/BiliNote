"""GitHub 图床：把笔记里的本地截图上传到 GitHub 仓库，返回永久直链。

配置存在 config/imagebed.json（token 是敏感信息，该文件已加入 .gitignore）。
未配置或上传失败时返回 None，调用方应保留原地址，保证导出不中断。
"""
import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger(__name__)

API_BASE = "https://api.github.com"
RAW_BASE = "https://raw.githubusercontent.com"
UPLOAD_TIMEOUT = 60


class ImageBedConfigManager:
    """图床配置：GitHub 仓库 + token。"""

    def __init__(self, filepath: str = "config/imagebed.json"):
        self.path = Path(filepath)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _write(self, data: dict):
        self.path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def get_config(self) -> dict:
        data = self._read()
        return {
            "enabled": bool(data.get("enabled", False)),
            "owner": data.get("owner", "") or "",
            "repo": data.get("repo", "") or "",
            "branch": data.get("branch", "") or "main",
            "token": data.get("token", "") or "",
        }

    def update_config(self, **kwargs) -> dict:
        data = self._read()
        for key in ("enabled", "owner", "repo", "branch", "token"):
            if key in kwargs and kwargs[key] is not None:
                value = kwargs[key]
                data[key] = value.strip() if isinstance(value, str) else bool(value)
        if not data.get("branch"):
            data["branch"] = "main"
        self._write(data)
        return self.get_config()

    def is_ready(self) -> bool:
        cfg = self.get_config()
        return bool(cfg["enabled"] and cfg["owner"] and cfg["repo"] and cfg["token"])


class GitHubImageBed:
    """把本地图片上传到 GitHub 仓库，返回 raw 直链。

    同一张图（内容哈希相同）只上传一次：远程已存在同名文件时直接复用直链，
    重复导出同一篇笔记不会产生重复提交。
    """

    def __init__(self, config: Optional[dict] = None):
        self.cfg = config or ImageBedConfigManager().get_config()

    def _api(self, method: str, path: str, **kwargs):
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.cfg['token']}"
        headers["Accept"] = "application/vnd.github+json"
        headers.setdefault("X-GitHub-Api-Version", "2022-11-28")
        return requests.request(
            method, f"{API_BASE}{path}", headers=headers, timeout=UPLOAD_TIMEOUT, **kwargs
        )

    def raw_url(self, remote_path: str) -> str:
        return (
            f"{RAW_BASE}/{self.cfg['owner']}/{self.cfg['repo']}"
            f"/{self.cfg['branch']}/{remote_path}"
        )

    def upload(self, local_path: str) -> Optional[str]:
        """上传一张图片，返回直链；失败返回 None（不抛异常）。"""
        try:
            data = Path(local_path).read_bytes()
        except Exception as e:
            logger.warning(f"图床：读取本地图片失败 {local_path}: {e}")
            return None

        digest = hashlib.sha256(data).hexdigest()[:16]
        ext = Path(local_path).suffix.lower() or ".jpg"
        remote_path = f"bilinote/{digest}{ext}"

        existing = self._api(
            "GET",
            f"/repos/{self.cfg['owner']}/{self.cfg['repo']}/contents/{remote_path}",
            params={"ref": self.cfg["branch"]},
        )
        if existing.status_code == 200:
            # 内容哈希命名，同名即同内容，直接复用
            return self.raw_url(remote_path)
        if existing.status_code not in (404,):
            logger.warning(
                f"图床：查询远程文件失败 {remote_path}: "
                f"{existing.status_code} {existing.text[:200]}"
            )
            return None

        resp = self._api(
            "PUT",
            f"/repos/{self.cfg['owner']}/{self.cfg['repo']}/contents/{remote_path}",
            json={
                "message": f"bilinote: upload {digest}{ext}",
                "content": base64.b64encode(data).decode("ascii"),
                "branch": self.cfg["branch"],
            },
        )
        if resp.status_code in (200, 201):
            logger.info(f"图床：已上传 {Path(local_path).name} -> {remote_path}")
            return self.raw_url(remote_path)
        logger.warning(
            f"图床：上传失败 {remote_path}: {resp.status_code} {resp.text[:200]}"
        )
        return None
