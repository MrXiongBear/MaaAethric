@echo off
rem MaaAethric v1.5.10-fix1 launcher: prefer bundled runtime, then local .venv, then system python.
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if exist "runtime\python.exe" (
    "runtime\python.exe" main.py %*
) else if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" main.py %*
) else if exist "custom\.venv\Scripts\python.exe" (
    "custom\.venv\Scripts\python.exe" main.py %*
) else (
    python main.py %*
)
set "EXIT_CODE=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %EXIT_CODE%
