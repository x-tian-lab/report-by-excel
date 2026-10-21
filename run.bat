@echo off
setlocal
cd /d "%~dp0"

set "PS=powershell"
where pwsh >nul 2>nul
if %errorlevel%==0 set "PS=pwsh"

%PS% -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
    echo.
    echo Script exited with code %RC%
    pause
)
exit /b %RC%
