@echo off
title Poka-Yoke Station - restore a backup
rem Drag a backup zip (shared folder \ backup \ station name \ Mon.zip ... Sun.zip) onto this file.
set "ZIP=%~f1"
if "%~1"=="" set "ZIP="
cd /d "%TEMP%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\restore.ps1" -Zip "%ZIP%"
set RC=%errorlevel%
echo.
pause
exit /b %RC%
