@echo off
setlocal
cd /d "%~dp0"

echo Local Video Downloader
echo ======================
echo.

where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher "py" was not found.
  echo Install Python from https://www.python.org/downloads/windows/ and run this file again.
  pause
  exit /b 1
)

echo Updating Python dependencies...
py -m pip install -U -r requirements.txt
if errorlevel 1 (
  echo.
  echo Failed to install Python dependencies.
  pause
  exit /b 1
)

where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo.
  echo WARNING: ffmpeg was not found in PATH.
  echo Video+audio merging and MP3 conversion need ffmpeg.
  echo Install it with: winget install Gyan.FFmpeg
  echo.
)

echo Starting server. The browser should open automatically...
echo Press Ctrl+C in this window to stop the app.
echo.
py server.py
pause

