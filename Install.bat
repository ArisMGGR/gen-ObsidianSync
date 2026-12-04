@echo off
REM Double-click to set up Obsidian Sync: finds Python, then runs setup_wizard.py, which
REM creates the venv folder, installs the requirements, asks for the settings (conf.env)
REM and creates a shortcut. Safe to run again to change settings or update everything.
REM Uninstall: Install.bat --uninstall
setlocal
cd /d "%~dp0"
title Obsidian Sync - Install

REM Supported Python versions, newest first. Keep in sync with MIN_PYTHON / MAX_PYTHON
REM in setup_wizard.py. Prefer the "py" launcher that comes with python.org installers;
REM not "py -3", which picks the newest Python even if it isn't supported yet.
set "VERSIONS=3.14 3.13 3.12 3.11"

set "PY="
for %%V in (%VERSIONS%) do (
    if not defined PY (py -%%V -c "pass" >nul 2>&1 && set "PY=py -%%V")
)
if not defined PY (
    python -c "pass" >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo Python was not found. Install Python %VERSIONS: = or % from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH", then run this file again.
    goto :fail
)

%PY% "%~dp0setup_wizard.py" %* || goto :fail

if not defined CI pause
exit /b 0

:fail
echo.
echo Installation failed. See the messages above.
if not defined CI pause
exit /b 1
