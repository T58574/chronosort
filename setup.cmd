@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "PY=python"
where py >nul 2>nul && set "PY=py"

echo [1/3] Creating virtual environment .venv
if not exist ".venv\Scripts\python.exe" (
    "%PY%" -m venv .venv
    if errorlevel 1 (
        echo Failed to create .venv. Is Python 3.10+ installed?
        pause
        exit /b 1
    )
)

echo [2/3] Installing dependencies
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Retrying with the base interpreter pip...
    "%PY%" -m pip --python ".venv\Scripts\python.exe" install -r requirements.txt
)

echo [3/3] Self-check
".venv\Scripts\python.exe" -m mediasort doctor

echo.
echo Done. Start with: run.cmd
pause
