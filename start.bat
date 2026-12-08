@echo off
setlocal
chcp 65001 > nul
cd /d "%~dp0"
set PYTHONUTF8=1

echo ============================================================
echo Yandex to Spotify Transfer - startup
echo ============================================================
echo.

where py >nul 2>nul
if errorlevel 1 goto no_launcher

if exist ".venv\Scripts\python.exe" goto venv_ready

echo [1/3] Creating a local Python environment...
py -3 -m venv .venv
if errorlevel 1 goto venv_failed

:venv_ready
echo [2/3] Installing required packages...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto pip_upgrade_failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto install_failed

echo.
echo [3/3] Starting the application...
echo Keep this window open while the application is running.
echo.
".venv\Scripts\python.exe" yandex_spotify_transfer.py
if errorlevel 1 goto app_failed

echo.
echo The application has closed.
pause
exit /b 0

:no_launcher
echo ERROR: Python Launcher "py" was not found.
echo Install Python 3.10 or newer and enable the Python Launcher.
goto failed

:venv_failed
echo ERROR: Could not create the local Python environment.
echo Check that Python 3.10 or newer is installed.
goto failed

:pip_upgrade_failed
echo ERROR: Could not update pip.
goto failed

:install_failed
echo ERROR: Could not install application packages.
echo Check the pip output above and your internet connection.
echo Python package installation must support your installed Python version.
goto failed

:app_failed
echo ERROR: The application stopped with an error.
goto failed

:failed
echo.
echo Startup did not complete. Copy the messages above if you need help.
pause
exit /b 1
