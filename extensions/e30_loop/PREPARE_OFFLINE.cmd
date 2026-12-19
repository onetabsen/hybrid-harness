@echo off
setlocal
cd /d "%~dp0" || exit /b 1
chcp 65001 >nul
python -I -S -B -c "import sys; sys.exit(0 if sys.version_info[:2] in ((3,12),(3,13)) else 1)" >nul 2>nul
if errorlevel 1 goto pick
python -I -S -B -X utf8 next.py prepare
goto done
:pick
py -3.13 -c "import sys" >nul 2>nul
if errorlevel 1 goto other
py -3.13 -I -S -B -X utf8 next.py prepare
goto done
:other
py -3.12 -I -S -B -X utf8 next.py prepare
:done
set "rc=%ERRORLEVEL%"
pause
exit /b %rc%
