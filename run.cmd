@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [MediaSorter] Virtual environment not found.
    echo Run setup.cmd once to create it.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m mediasort %*
