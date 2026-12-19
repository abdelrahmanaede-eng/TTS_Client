@echo off
title Bussma - Remove the TimeTracker certificate
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall_certificate.ps1"
echo.
pause
