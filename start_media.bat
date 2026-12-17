@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem Use TG_PYTHON env var to pick an interpreter; default to python on PATH.
if defined TG_PYTHON (set "PY=%TG_PYTHON%") else (set "PY=python")

if "%~1"=="" (set "HOST=0.0.0.0") else (set "HOST=%~1")
if "%~2"=="" (set "PORT=8766") else (set "PORT=%~2")
rem 3rd arg is passed through, e.g. --auth to re-enable the login gate.
if "%~3"=="" (set "EXTRA=") else (set "EXTRA=%~3")

netstat -ano | findstr ":%PORT%" | findstr "LISTENING" >nul
if %errorlevel%==0 (
    echo [SKIP] Media service already listening on %PORT%.
    echo        Local:   http://127.0.0.1:%PORT%/viewer.html
    pause
    exit /b 0
)

echo [START] Media library service (browse / archive)
echo         Keep this window open. Ctrl+C to stop gracefully.
echo.
"%PY%" -u media_service.py --host %HOST% --port %PORT% %EXTRA%
if errorlevel 1 (
    echo.
    echo [ERROR] Start failed. Check that Python is available: %PY%
    echo         If python is not on PATH, set TG_PYTHON to the interpreter path.
)
echo.
echo [EXIT] Media service stopped.
pause
