@echo off
setlocal EnableExtensions
title Danlodchii Instagram Bot - Windows Installer
chcp 65001 > nul
cd /d "%~dp0"

echo ============================================================
echo    Danlodchii Instagram Bot - Windows Server Installer
echo ============================================================
echo.

REM 1. Locate Python 3.10+
set "PY_CMD="
where python >nul 2>&1
if %errorlevel%==0 (
    python -c "import sys; exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if %errorlevel%==0 set "PY_CMD=python"
)
if not defined PY_CMD (
    where py >nul 2>&1
    if %errorlevel%==0 (
        py -3 -c "import sys; exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
        if %errorlevel%==0 set "PY_CMD=py -3"
    )
)

if not defined PY_CMD (
    echo [ERROR] Python 3.10 or newer was not found on this machine!
    echo.
    echo Please install Python 3.12 from: https://www.python.org/downloads/
    echo Or run in PowerShell:  winget install Python.Python.3.12
    echo IMPORTANT: Check "Add python.exe to PATH" during installation.
    echo.
    pause
    exit /b 1
)

for /f "delims=" %%v in ('%PY_CMD% --version') do echo [OK] Found %%v

REM 2. Create directories & virtual environment
if not exist "data\cookies" mkdir "data\cookies"
if not exist "data\downloads" mkdir "data\downloads"
if not exist "data\backups" mkdir "data\backups"

if not exist "venv\Scripts\python.exe" (
    echo [INFO] Creating virtual environment...
    %PY_CMD% -m venv venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo [INFO] Installing/updating Python packages (this may take 1-2 minutes)...
".\venv\Scripts\python.exe" -m pip install --upgrade pip -q
".\venv\Scripts\pip.exe" install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies from requirements.txt.
    pause
    exit /b 1
)
echo [OK] All dependencies installed successfully.
echo.

REM 3. Interactive .env setup if missing
if exist ".env" (
    echo [INFO] Existing .env file detected.
    set /p "RECONF=Do you want to reconfigure .env? (y/N): "
    if /i not "%RECONF%"=="y" goto :after_env
)

echo --- Bot Configuration (.env) ---
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "do { $tok = (Read-Host 'Enter Telegram BOT_TOKEN (from @BotFather)').Trim() } while ($tok -notmatch '^\d+:.{20,}$');" ^
  "$adm = (Read-Host 'Enter Admin Telegram numeric ID (from @userinfobot)').Trim();" ^
  "$usr = (Read-Host 'Enter Bot Username without @ (Enter to auto-detect)').Trim().TrimStart('@');" ^
  "$q = (Read-Host 'Default daily free quota per user [5]').Trim(); if (-not $q) { $q = '5' };" ^
  "$prx = (Read-Host 'Optional Instagram proxy URL (Enter to skip)').Trim();" ^
  "$lines = @(" ^
  "  \"BOT_TOKEN=$tok\"," ^
  "  \"ADMIN_IDS=$adm\"," ^
  "  \"BOT_USERNAME=$usr\"," ^
  "  'MAX_CONCURRENT_DOWNLOADS=5'," ^
  "  'DOWNLOAD_TIMEOUT_SECONDS=180'," ^
  "  'MAX_JOB_RETRIES=2'," ^
  "  \"DEFAULT_DAILY_QUOTA=$q\"," ^
  "  'DEFAULT_REFERRAL_REWARD=10'," ^
  "  'DAILY_RESET_HOUR=0'," ^
  "  'CACHE_TTL_SECONDS=259200'," ^
  "  \"INSTAGRAM_PROXY=$prx\"," ^
  "  'INSTAGRAM_COOKIES_PATH='," ^
  "  'ALLOW_GROUP_DOWNLOADS=true'," ^
  "  'LOCAL_BOT_API_URL='" ^
  ");" ^
  "[System.IO.File]::WriteAllLines((Join-Path (Get-Location) '.env'), $lines, [System.Text.UTF8Encoding]::new($false));" ^
  "Write-Host '[OK] .env saved successfully.' -ForegroundColor Green"

if errorlevel 1 (
    echo [ERROR] Failed to write .env file.
    pause
    exit /b 1
)

:after_env
echo.
echo ============================================================
echo    Installation Complete! Choose how to run the bot:
echo ============================================================
echo   1. Run bot now in this window (run.bat)
echo   2. Install as 24/7 Windows Server Startup Task + Start now
echo   3. Exit
echo.
set /p "CHOICE=Select option [1/2/3]: "

if "%CHOICE%"=="1" (
    call "%~dp0run.bat"
    exit /b 0
)
if "%CHOICE%"=="2" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows_service.ps1" install
    echo.
    pause
    exit /b 0
)

echo Done! You can start the bot anytime by double-clicking run.bat
pause
exit /b 0
