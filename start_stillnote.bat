@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
  echo Python 3 launcher "py" was not found. Install Python 3 and try again.
  pause
  exit /b 1
)

py -3 server.py
if errorlevel 1 (
  echo Stillnote could not start. Check the message above.
  pause
  exit /b 1
)
