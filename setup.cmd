@echo off
setlocal
cd /d "%~dp0"

set "PY=python"
where py >nul 2>nul && set "PY=py"

echo [1/3] Создаю окружение .venv
if not exist ".venv\Scripts\python.exe" (
    "%PY%" -m venv .venv
    if errorlevel 1 (
        echo Не удалось создать .venv. Установлен ли Python 3.10+?
        pause
        exit /b 1
    )
)

echo [2/3] Ставлю зависимости
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Обычная установка не удалась, пробую через базовый pip...
    "%PY%" -m pip --python ".venv\Scripts\python.exe" install -r requirements.txt
)

echo [3/3] Проверка
".venv\Scripts\python.exe" -m mediasort doctor

echo.
echo Готово. Запуск: run.cmd
pause
