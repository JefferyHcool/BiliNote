from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional


def _nearest_existing_directory(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        candidate = Path(path).expanduser()
    except (OSError, RuntimeError):
        return None
    if not candidate.is_absolute():
        return None
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            return None
        candidate = parent
    return str(candidate if candidate.is_dir() else candidate.parent)


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=True), flush=True)


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in {"directory", "save"}:
        _emit({"error": "未知的文件选择模式"})
        return 2

    mode = args[0]
    initial = args[1] if len(args) > 1 else None
    filename = args[2] if mode == "save" and len(args) > 2 else "note.md"

    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        _emit({"error": f"无法加载 Tkinter：{exc}"})
        return 2

    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
            root.update_idletasks()
        except Exception:
            pass

        initial_dir = _nearest_existing_directory(initial)
        if mode == "directory":
            selected = filedialog.askdirectory(
                parent=root,
                initialdir=initial_dir,
                title="选择 Markdown 保存目录",
                mustexist=True,
            )
        else:
            selected = filedialog.asksaveasfilename(
                parent=root,
                initialdir=initial_dir,
                initialfile=filename,
                title="导出 Markdown",
                defaultextension=".md",
                filetypes=[("Markdown 文件", "*.md")],
                confirmoverwrite=True,
            )
        _emit({"path": selected or None})
        return 0
    except Exception as exc:
        _emit({"error": f"无法打开系统选择框：{exc}"})
        return 2
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
