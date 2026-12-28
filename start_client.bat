@echo off
setlocal
set "PYTHONUTF8=1"
cd /d "%~dp0"

rem 媒体库桌面播放器客户端（PySide6 + mpv）。
rem   start_client.bat            连接 http://127.0.0.1:8766
rem   start_client.bat 主机 端口   连接指定服务
rem 需要先启动 start_media.bat。

if defined TG_PYTHON (set "PY=%TG_PYTHON%") else (set "PY=python")

set "SERVER=http://127.0.0.1:8766"
if not "%~1"=="" set "SERVER=http://%~1:%~2"
if "%~2"=="" if not "%~1"=="" set "SERVER=%~1"

if not exist "tools\mpv\mpv.exe" (
    echo [INFO] 未找到 tools\mpv\mpv.exe，准备下载 mpv 便携版…
    "%PY%" tools\fetch_mpv.py
    if errorlevel 1 (
        echo [ERROR] mpv 下载失败。可手动执行：%PY% tools\fetch_mpv.py --proxy http://127.0.0.1:31313
        pause
        exit /b 1
    )
)

"%PY%" -c "import PySide6" 2>nul
if errorlevel 1 (
    echo [INFO] 未安装 PySide6，正在安装…
    "%PY%" -m pip install -r requirements-client.txt
    if errorlevel 1 (
        echo [ERROR] PySide6 安装失败
        pause
        exit /b 1
    )
)

echo [START] 媒体库桌面播放器客户端 -^> %SERVER%
"%PY%" -u client_app.py --server "%SERVER%"
if errorlevel 1 (
    echo.
    echo [ERROR] 客户端启动失败。若提示缺依赖：%PY% -m pip install -r requirements-client.txt
)
echo.
echo [EXIT] 客户端已退出。
pause
