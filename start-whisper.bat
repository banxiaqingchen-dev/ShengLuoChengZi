@echo off
chcp 65001 >nul 2>&1
setlocal
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set "PY=%~dp0web\venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERR] 未找到 Python: %PY%
  echo 请确认 web\venv 目录存在，或用 run-ui.bat 启动过一次。
  pause
  exit /b 1
)
echo [声落成字] 先清理前端与后端端口，再启动服务
echo.
"%PY%" -X utf8 "%~dp0start.py"
set RC=%ERRORLEVEL%
echo.
if "%RC%"=="0" (
  echo [OK] 声落成字已启动。关闭本窗口不会停止服务，停止请双击 stop-whisper.bat。
) else (
  echo [WARN] 启动未完成，见上面明细。停止残留请双击 stop-whisper.bat。
)
pause
exit /b %RC%
