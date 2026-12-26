@echo off
setlocal
cd /d "%~dp0"

if not exist "config.json" (
  echo [X Scan] config.json not found.
  echo Copy config.windows.example.json to config.json and fill in the keys first.
  exit /b 1
)

set "XSCAN_CONFIG=%CD%\config.json"

where python >nul 2>nul
if errorlevel 1 goto try_py
if "%~1"=="" goto run_python
python "xscan.py" %*
exit /b %ERRORLEVEL%
:run_python
python "xscan.py" --run
exit /b %ERRORLEVEL%

:try_py
where py >nul 2>nul
if errorlevel 1 goto no_python
if "%~1"=="" goto run_py
py -3 "xscan.py" %*
exit /b %ERRORLEVEL%
:run_py
py -3 "xscan.py" --run
exit /b %ERRORLEVEL%

:no_python
echo [X Scan] Python 3 not found.
echo Install Python 3.10+ and enable "Add python.exe to PATH" during setup.
exit /b 1
