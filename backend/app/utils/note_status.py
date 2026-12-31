import json
import logging
import os
from pathlib import Path
from typing import Optional, Union

from app.enmus.task_status_enums import TaskStatus

logger = logging.getLogger(__name__)
NOTE_OUTPUT_DIR = Path(os.getenv("NOTE_OUTPUT_DIR", "note_results"))

def write_task_status(task_id: Optional[str], status: Union[str, TaskStatus], message: Optional[str] = None):
    """
    创建或更新 {task_id}.status.json，记录当前任务状态

    :param task_id: 任务唯一 ID
    :param status: TaskStatus 枚举或自定义状态字符串
    :param message: 可选消息，用于记录失败原因等
    """
    if not task_id:
        return

    NOTE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    status_file = NOTE_OUTPUT_DIR / f"{task_id}.status.json"
    print(f"写入状态文件: {status_file} 当前状态: {status}")
    data = {"status": status.value if isinstance(status, TaskStatus) else status}
    if message:
        data["message"] = message

    try:
        # First create a temporary file
        temp_file = status_file.with_suffix('.tmp')

        # Write to temporary file
        with temp_file.open('w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        # Atomic rename operation
        temp_file.replace(status_file)

        print(f"状态文件写入成功: {status_file}")
    except Exception as e:
        logger.error(f"写入状态文件失败 (task_id={task_id})：{e}")
        # Try to write error to file directly as fallback
        try:
            with status_file.open('w', encoding='utf-8') as f:
                f.write(f"Error writing status: {str(e)}")
        except:
            logger.error(f"写入错误  {e}")
