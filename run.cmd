@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Не найдено виртуальное окружение .venv
    echo Запусти setup.cmd один раз.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m mediasort %*
