@echo off
setlocal
set "ROOT=%~dp0"
set "ROOT=%ROOT:~0,-1%"
set "PYW="
for /f "delims=" %%I in ('where pyw 2^>nul') do if not defined PYW set "PYW=%%I"
if not defined PYW for /f "delims=" %%I in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%I"
if not defined PYW (
    echo Could not find pyw.exe or pythonw.exe on PATH. Install Python 3.10+ first.
    pause
    exit /b 1
)
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$action = New-ScheduledTaskAction -Execute '%PYW%' -Argument '\"%ROOT%\run_background.pyw\"' -WorkingDirectory '%ROOT%'; $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1); Register-ScheduledTask -TaskName 'RyujinIIIDashboard' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null; Write-Host 'Installed Scheduled Task RyujinIIIDashboard.'"
pause
