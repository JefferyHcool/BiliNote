@echo off
rem Start the BiliNote backend from this folder, so relative paths
rem (static/, uploads/, note_results/, bili_note.db) resolve correctly
rem no matter where the script is called from.
setlocal
cd /d "%~dp0"

python main.py
if errorlevel 1 (
  echo.
  echo [ERROR] backend exited abnormally, see the log above.
  echo         Missing deps? run: python -m pip install -r requirements.txt
  pause
)
