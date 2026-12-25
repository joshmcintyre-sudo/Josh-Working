@echo off
title Poka-Yoke Station - allow phones
rem Opens one port in Windows Firewall so paired phones on the workshop network can reach this PC. Needs an admin.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\allow_phone.ps1"
echo.
pause
