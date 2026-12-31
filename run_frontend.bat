@echo off
chcp 65001 >nul 2>&1
rem 声落成字 只重启网页服务（7860），引擎（8080）不动
cd /d "%~dp0"
if not exist "%~dp0web\venv\Scripts\python.exe" (
  echo [ERR] 未找到 Python: %~dp0web\venv\Scripts\python.exe
  pause
  exit /b 1
)
"%~dp0web\venv\Scripts\python.exe" -X utf8 "%~dp0restart_frontend.py"
set RC=%ERRORLEVEL%
echo.
echo [声落成字] 前端 dev 结束，RC=%RC%
pause
exit /b %RC%