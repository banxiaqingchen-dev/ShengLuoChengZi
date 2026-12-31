@echo off
chcp 65001 >nul 2>&1
setlocal
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set "PY=%~dp0web\venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERR] 未找到 Python: %PY%
  echo 请确认 web\venv 目录存在。
  pause
  exit /b 1
)
echo [声落成字] 只启动网页界面，不拉起引擎
echo.
"%PY%" -X utf8 "%~dp0start.py" --ui-only %*
set RC=%ERRORLEVEL%
echo.
if "%RC%"=="0" (
  echo [OK] 网页界面已就绪。关闭本窗口不会停止服务，停止请双击 stop-whisper.bat。
) else (
  echo [WARN] 启动未完成，见上面明细。
)
pause
exit /b %RC%
