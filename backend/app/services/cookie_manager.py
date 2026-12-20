import json
import os
import threading
from pathlib import Path
from typing import Optional, Dict

_LOCK = threading.Lock()


def _atomic_write_json(path: Path, data, mode: int | None = None) -> None:
    """原子写 JSON：先写临时文件再 replace，避免半截文件把下一次读取搞崩。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


class CookieConfigManager:
    """下载 Cookie（含 B 站 SESSDATA）持久化：文件 0600 + 原子写 + 进程内锁。"""

    def __init__(self, filepath: str = "config/downloader.json"):
        self.path = Path(filepath)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write({})

    def _read(self) -> Dict[str, Dict[str, str]]:
        try:
            with self.path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _write(self, data: Dict[str, Dict[str, str]]):
        # Cookie 等价于账号凭证，权限必须 0600
        _atomic_write_json(self.path, data, mode=0o600)

    def get(self, platform: str) -> Optional[str]:
        data = self._read()
        return data.get(platform, {}).get("cookie")

    def set(self, platform: str, cookie: str):
        with _LOCK:
            data = self._read()
            data[platform] = {"cookie": cookie}
            self._write(data)

    def delete(self, platform: str):
        with _LOCK:
            data = self._read()
            if platform in data:
                del data[platform]
                self._write(data)

    def list_all(self) -> Dict[str, str]:
        data = self._read()
        return {k: v.get("cookie", "") for k, v in data.items()}

    def exists(self, platform: str) -> bool:
        return self.get(platform) is not None
