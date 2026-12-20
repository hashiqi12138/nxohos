@echo off
chcp 65001 >nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
python -m porter gui
if errorlevel 1 (
    echo.
    echo [nx2ohos] GUI 启动失败，请确认已安装 Python 3.11+。
    pause
)
