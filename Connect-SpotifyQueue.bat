@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
where py >nul 2>&1
if %ERRORLEVEL%==0 (
    py -3 -m ryujin_dash --spotify-login
) else (
    python -m ryujin_dash --spotify-login
)
pause
