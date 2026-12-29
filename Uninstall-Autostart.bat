@echo off
powershell.exe -NoProfile -NonInteractive -Command "if (Get-ScheduledTask -TaskName 'RyujinAudioPlayer' -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName 'RyujinAudioPlayer' -Confirm:$false; Write-Host 'Removed Scheduled Task RyujinAudioPlayer.' } else { Write-Host 'Scheduled Task RyujinAudioPlayer not found.' }"
call "%~dp0Stop-RyujinDashboard.bat"
