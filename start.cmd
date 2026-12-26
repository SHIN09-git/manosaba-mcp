@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set UV_LINK_MODE=copy
if not exist ".venv\Scripts\manosaba.exe" (
  set "PATH=%USERPROFILE%\.local\bin;%PATH%"
  uv sync --locked --no-dev --python 3.12
  if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -m manosaba_mcp serve --open --watch %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo Please check the message above. For setup, install uv and run uv sync --locked.
pause
exit /b 1
