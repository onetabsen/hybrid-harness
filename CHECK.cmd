@echo off
setlocal
cd /d "%~dp0" || exit /b 1
python -I -B -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if not errorlevel 1 goto python_found
py -3 -I -B -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if errorlevel 1 goto missing
py -3 -I -B -X utf8 check_bridge.py
goto finish
:python_found
python -I -B -X utf8 check_bridge.py
goto finish
:missing
echo Please install Python 3.10+ and enable python in PATH.
:finish
pause
endlocal
