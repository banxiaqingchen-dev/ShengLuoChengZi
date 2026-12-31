@echo off
chcp 65001 >nul 2>&1
rem 声落成字 前端 dev 重启器（7860 网页服务与 8080 引擎保持不动）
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