@echo off
title Bussma - Remove the TimeTracker certificate
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall_certificate.ps1"
echo.
pause
