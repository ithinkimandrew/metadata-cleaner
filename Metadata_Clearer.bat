@echo off
setlocal
cd /d "%~dp0"
set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=pythonw"
rem  No arguments: main window (Add Files / Settings).  Use  Metadata_Clearer.bat --settings  for Settings only.
start "" "%PYW%" "%~dp0app.py" %*
