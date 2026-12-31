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
"%PY%" -X utf8 "%~dp0stop.py"
set RC=%ERRORLEVEL%
echo.
if "%RC%"=="0" (echo [OK] 所有前端、后端端口已停止。) else (echo [WARN] 仍有端口或进程占用，见上面明细。)
pause
exit /b %RC%
