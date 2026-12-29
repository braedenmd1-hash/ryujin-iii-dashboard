@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
where py >nul 2>&1
if %ERRORLEVEL%==0 (
    set "PY=py -3"
) else (
    set "PY=python"
)
echo Installing dependencies...
%PY% -m pip install -r requirements.txt
if %ERRORLEVEL% NEQ 0 (
    echo Failed to install dependencies. Make sure Python 3.10+ is installed.
    pause
    exit /b 1
)
%PY% -m ryujin_dash --setup
pause
