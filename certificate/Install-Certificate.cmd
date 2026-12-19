@echo off
title Bussma - Trust TimeTracker (install certificate)
echo.
echo   This lets Windows trust TimeTracker, which is published by Bussma.
echo   If Windows asks for permission, click Yes.
echo.
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_certificate.ps1"
echo.
pause
