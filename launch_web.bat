@echo off
REM Double-click on Windows to launch the media-rename Web UI in your browser.
cd /d "%~dp0"
python -m media_rename.web %*
pause
