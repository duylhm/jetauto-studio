@echo off
setlocal enabledelayedexpansion
title JetAuto Lab Studio v1
cd /d "%~dp0"

where pwsh >nul 2>&1
if !errorlevel!==0 (
    pwsh -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1" %*
) else if exist "%ProgramFiles%\PowerShell\7\pwsh.exe" (
    "%ProgramFiles%\PowerShell\7\pwsh.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1" %*
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1" %*
)

set "RC=!errorlevel!"
if not "!RC!"=="0" (
    echo.
    echo [JetAuto Lab Studio] Khoi chay that bai - exit code !RC!. Nhan phim bat ky de dong...
    pause >nul
    exit /b !RC!
)
