import os
import re
from pathlib import Path

from app.utils.path_helper import get_data_dir

_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def get_task_workspace(task_id: str) -> Path:
    if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise ValueError("task_id 只能包含字母、数字、下划线和连字符，且不超过 128 个字符")
    root = Path(os.getenv("TASK_WORKSPACE_DIR") or str(Path(get_data_dir()) / "tasks"))
    workspace = root / f"task-{task_id}"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace
