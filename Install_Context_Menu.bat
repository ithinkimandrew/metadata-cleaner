@echo off
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0app.py" --install-context-menu
if errorlevel 1 (echo. & echo Installation failed.) else (echo. & echo Done. Right-click any file or folder and choose "Clear Metadata". & echo On Windows 11 it is under "Show more options".)
echo.
pause
