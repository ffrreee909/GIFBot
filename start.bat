@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe python -m venv .venv
if errorlevel 1 goto fail
.venv\Scripts\python.exe -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 goto fail
.venv\Scripts\python.exe bot.py
pause
exit /b
:fail
echo Setup failed. Check Python 3.11 and internet connection.
pause
