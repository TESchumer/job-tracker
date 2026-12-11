@echo off
rem Runs the job search. Used by the daily scheduled task. Writes only output\jobs.json and output\seen.json.
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" jobsearch.py --lean >nul 2>&1
