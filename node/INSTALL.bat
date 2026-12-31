@echo off
:: =====================================================================
::  NightShift node installer - double-click me on each lab PC.
::  Asks for Administrator rights by itself, then runs setup.ps1.
::  Safe to run again: it repairs/updates an existing install.
:: =====================================================================
setlocal
title NightShift node installer

:: --- Re-launch elevated if we are not Administrator yet --------------
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Asking for Administrator rights...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
set "RC=%errorlevel%"

echo.
if "%RC%"=="0"    echo NightShift setup finished. You can remove the USB stick.
if "%RC%"=="3010" echo Windows must restart once. Setup continues by itself after the reboot - you can remove the USB stick.
if not "%RC%"=="0" if not "%RC%"=="3010" echo Setup FAILED with code %RC%. Logs: C:\NightShift\logs
echo.
pause
exit /b %RC%
