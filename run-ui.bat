@echo off
REM ---------------------------------------------------------------
REM  声落成字 - 只启动网页界面（不起引擎）
REM  Double-click this file, or run from anywhere.
REM  The engine (whisper-server) is started separately by the
REM  "start-whisper.bat" launcher or by the sidebar button in UI.
REM ---------------------------------------------------------------
chcp 65001 >nul
cd /d "%~dp0"

if not exist "%~dp0web\venv\Scripts\python.exe" (
  echo [ERROR] venv python not found: web\venv\Scripts\python.exe
  pause
  exit /b 1
)

"%~dp0web\venv\Scripts\python.exe" "%~dp0app\main.py" --no-browser %*

echo.
echo [INFO] UI stopped. Press any key to close this window.
pause >nul
