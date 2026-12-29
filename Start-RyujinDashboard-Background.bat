@echo off
cd /d "%~dp0"
where pyw >nul 2>&1
if %ERRORLEVEL%==0 (
    start "" pyw -3 "%~dp0run_background.pyw" %*
) else (
    start "" pythonw "%~dp0run_background.pyw" %*
)
