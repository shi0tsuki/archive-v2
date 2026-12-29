@echo off
setlocal
set "SCRIPT=%~dp0scripts\launch_web.ps1"
if not exist "%SCRIPT%" (
    echo [ERROR] Launcher script not found: "%SCRIPT%"
    pause
    exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] Service exited with code %RC%. See messages above.
    pause
)
endlocal
