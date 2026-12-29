@echo off
setlocal
set "SCRIPT=%~dp0scripts\oneclick_pack.ps1"
if not exist "%SCRIPT%" (
    echo [ERROR] Packaging script not found: "%SCRIPT%"
    pause
    exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] Packaging exited with code %RC%. See messages above.
    pause
    exit /b %RC%
)
endlocal
