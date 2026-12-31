@echo off
:: =====================================================================
::  NightShift node uninstaller - removes the scheduled tasks, the WSL
::  distro, the hidden 'nightshift' account and C:\NightShift.
:: =====================================================================
setlocal
title NightShift node uninstaller

net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Asking for Administrator rights...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" -Uninstall
echo.
pause
