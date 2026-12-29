@echo off
powershell.exe -NoProfile -NonInteractive -Command "if (Get-ScheduledTask -TaskName 'RyujinIIIDashboard' -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName 'RyujinIIIDashboard' -Confirm:$false; Write-Host 'Removed Scheduled Task RyujinIIIDashboard.' } else { Write-Host 'Scheduled Task RyujinIIIDashboard not found.' }; $lnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\RyujinIIIDashboard.lnk'; if (Test-Path $lnk) { Remove-Item $lnk -Force; Write-Host ('Removed Startup shortcut: ' + $lnk) }"
call "%~dp0Stop-RyujinDashboard.bat"
