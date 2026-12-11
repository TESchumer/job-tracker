@echo off
rem One-time setup: runs the job search every day at 5:00 AM (or as soon as the computer is on after that).
powershell -NoProfile -ExecutionPolicy Bypass -Command "$a=New-ScheduledTaskAction -Execute '%~dp0run_job_search.bat'; $t=New-ScheduledTaskTrigger -Daily -At 5:00am; $s=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; Register-ScheduledTask -TaskName 'Job Search' -Action $a -Trigger $t -Settings $s -Force | Out-Null; Write-Host 'Done. The job search will run every day at 5:00 AM.'"
pause
