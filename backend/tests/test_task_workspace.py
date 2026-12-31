import pytest

from app.utils.task_workspace import get_task_workspace


def test_tasks_get_distinct_workspaces(tmp_path, monkeypatch):
    monkeypatch.setenv("TASK_WORKSPACE_DIR", str(tmp_path))
    first = get_task_workspace("task-a")
    second = get_task_workspace("task-b")
    assert first != second
    assert first.is_dir() and second.is_dir()
    assert first.name == "task-task-a"


@pytest.mark.parametrize("task_id", ["", "../escape", "a/b", "a.b", "a" * 129])
def test_invalid_task_id_cannot_escape_workspace(task_id, tmp_path, monkeypatch):
    monkeypatch.setenv("TASK_WORKSPACE_DIR", str(tmp_path))
    with pytest.raises(ValueError):
        get_task_workspace(task_id)
