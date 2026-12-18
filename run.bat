@echo off
setlocal EnableExtensions
title Danlodchii Instagram Bot (Windows)
chcp 65001 > nul
cd /d "%~dp0"

echo ============================================================
echo        Starting Danlodchii Instagram Bot (Windows)
echo ============================================================

if not exist "venv\Scripts\python.exe" (
    echo [INFO] Virtual environment not found. Running first-time setup...
    call "%~dp0install_windows.bat"
    exit /b %errorlevel%
)

if not exist ".env" (
    echo [WARN] .env file not found! Launching configuration wizard...
    call "%~dp0install_windows.bat"
    exit /b %errorlevel%
)

set "PYTHONUNBUFFERED=1"

:loop
echo.
echo [%date% %time%] Starting Bot...
".\venv\Scripts\python.exe" -m bot.main
set "EXIT_CODE=%errorlevel%"

if "%EXIT_CODE%"=="0" (
    echo [INFO] Bot stopped normally.
    goto :end
)

echo [WARN] Bot exited with code %EXIT_CODE%. Restarting in 5 seconds... (Press Ctrl+C to stop)
timeout /t 5 /nobreak > nul
goto :loop

:end
pause
