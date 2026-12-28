@echo off
setlocal
cd /d "%~dp0"
title Cartograph - Catalog studio

if not defined PORT set "PORT=5000"

set "PY=python"
where py >nul 2>nul && set "PY=py -3"

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment in .venv ...
  %PY% -m venv .venv
  if errorlevel 1 goto :fail
)

set "VPY=.venv\Scripts\python.exe"

"%VPY%" -c "import flask, httpx, bs4, lxml, openpyxl, waitress" >nul 2>nul
if errorlevel 1 (
  echo Installing dependencies ...
  "%VPY%" -m pip install --disable-pip-version-check --quiet -r requirements.txt
  if errorlevel 1 goto :fail
)

echo.
echo   Cartograph is starting on http://127.0.0.1:%PORT%
echo   Your browser will open automatically. Press Ctrl+C here to stop.
echo.

start "" /b powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 2; Start-Process 'http://127.0.0.1:%PORT%'"
"%VPY%" app.py
goto :eof

:fail
echo.
echo Setup failed. Install Python 3.10 or newer from https://www.python.org/downloads/
echo (tick "Add python.exe to PATH" during setup), then run start.bat again.
echo.
pause
