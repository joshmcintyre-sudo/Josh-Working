@echo off
title Poka-Yoke Station - install
if not exist "%~dp0tools\install.ps1" (
  echo.
  echo  The files are still inside the zip.
  echo  Close this, right-click the zip, choose "Extract All", then run INSTALL from the extracted folder.
  echo.
  pause
  exit /b 1
)
cd /d "%TEMP%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\install.ps1" %*
set RC=%errorlevel%
echo.
pause
exit /b %RC%
