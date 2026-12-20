@echo off
rem ============================================================================
rem  BiliNote local dev launcher (Windows)
rem
rem  Usage:
rem    run.bat          start backend + frontend, open browser when ready
rem    run.bat check    environment check only, start nothing
rem
rem  Using a conda env? Point PYTHON_CMD at that env's python.exe, e.g.
rem    set "PYTHON_CMD=C:\Users\you\miniconda3\envs\bili\python.exe"
rem
rem  Note: keep this file ASCII-only. cmd.exe parses .bat with the OEM code
rem  page (GBK on zh-CN), so UTF-8 Chinese in comments can split lines apart.
rem ============================================================================
setlocal
cd /d "%~dp0"

set "BACKEND_PORT=8483"
set "FRONTEND_PORT=3015"
set "PYTHON_CMD=python"
set "PKG_MGR=npm"

rem ---------- 1. ports come from .env when present ----------
if exist ".env" (
  for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do (
    if /i "%%a"=="BACKEND_PORT" for /f "tokens=1" %%c in ("%%b") do set "BACKEND_PORT=%%c"
    if /i "%%a"=="VITE_FRONTEND_PORT" for /f "tokens=1" %%c in ("%%b") do set "FRONTEND_PORT=%%c"
  )
)

rem ---------- 2. environment checks ----------
where node >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Node.js not found. Please install Node 20 or newer.
  goto :fail
)

where %PYTHON_CMD% >nul 2>nul
if errorlevel 1 (
  echo [ERROR] "%PYTHON_CMD%" not found. Please install Python 3.10+ and add it to PATH.
  goto :fail
)

rem repo ships pnpm-lock.yaml, prefer pnpm so node_modules stays consistent
where pnpm >nul 2>nul && set "PKG_MGR=pnpm"

if not exist "BillNote_frontend\node_modules" (
  echo [INFO] frontend deps missing, running %PKG_MGR% install ...
  pushd BillNote_frontend
  call %PKG_MGR% install
  popd
  if not exist "BillNote_frontend\node_modules" (
    echo [ERROR] frontend install failed. Run manually: cd BillNote_frontend ^&^& %PKG_MGR% install
    goto :fail
  )
)

%PYTHON_CMD% -c "import fastapi, uvicorn" >nul 2>nul
if errorlevel 1 (
  echo [ERROR] backend deps missing. Run:
  echo         %PYTHON_CMD% -m pip install -r backend\requirements.txt
  goto :fail
)

set "HAS_CURL=0"
where curl >nul 2>nul && set "HAS_CURL=1"

echo [CHECK] python    : %PYTHON_CMD%
echo [CHECK] pkg mgr   : %PKG_MGR%
echo [CHECK] ports     : backend %BACKEND_PORT% / frontend %FRONTEND_PORT%
echo.

if /i "%~1"=="check" (
  echo [CHECK] passed, run "run.bat" to start.
  exit /b 0
)

rem ---------- 3. do not start twice (vite would fall back to 3016) ----------
if "%HAS_CURL%"=="1" (
  call :probe http://127.0.0.1:%FRONTEND_PORT%/
  if not errorlevel 1 (
    echo [INFO] frontend already running on port %FRONTEND_PORT%, opening browser.
    start "" "http://localhost:%FRONTEND_PORT%/"
    exit /b 0
  )
)

rem ---------- 4. start both services ----------
echo [INFO] opening backend + frontend windows ...
start "BiliNote Backend" powershell -NoExit -NoProfile -Command "Set-Location -LiteralPath '%CD%\backend'; & %PYTHON_CMD% main.py"
start "BiliNote Frontend" powershell -NoExit -NoProfile -Command "Set-Location -LiteralPath '%CD%\BillNote_frontend'; & %PKG_MGR%.cmd run dev"

rem ---------- 5. wait for ports, then open browser ----------
if "%HAS_CURL%"=="0" (
  echo [INFO] curl not found, waiting 10s before opening browser.
  call :sleep 10
  goto :open
)

set /a _be=0
:wait_backend
set /a _be+=1
if %_be% gtr 90 goto :timeout
call :probe http://127.0.0.1:%BACKEND_PORT%/api/get_all_providers
if errorlevel 1 (
  call :sleep 1
  goto :wait_backend
)

set /a _fe=0
:wait_frontend
set /a _fe+=1
if %_fe% gtr 60 goto :timeout
call :probe http://127.0.0.1:%FRONTEND_PORT%/
if errorlevel 1 (
  call :sleep 1
  goto :wait_frontend
)

:open
start "" "http://localhost:%FRONTEND_PORT%/"
echo.
echo Ready:
echo   backend  http://127.0.0.1:%BACKEND_PORT%
echo   frontend http://localhost:%FRONTEND_PORT%
echo Stop: close the two PowerShell windows.
echo.
pause
exit /b 0

:timeout
echo.
echo [WARN] services not ready within 90s. Check the two PowerShell windows.
echo        Common causes: port in use, model download timeout, missing deps.
pause
exit /b 1

:probe
curl -s -o nul --max-time 2 "%~1" >nul 2>nul
exit /b %errorlevel%

rem timeout.exe aborts when stdin is redirected, ping always works
:sleep
set /a _secs=%~1+1
ping -n %_secs% 127.0.0.1 >nul 2>nul
exit /b 0

:fail
echo.
pause
exit /b 1
