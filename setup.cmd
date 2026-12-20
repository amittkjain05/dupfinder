@echo off
rem DupFinder one-step setup. Double-click this file, or run it from a terminal.
rem Options are passed to setup.ps1, e.g.:  setup.cmd -NoAutostart   or   setup.cmd -Uninstall
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
set RESULT=%ERRORLEVEL%
echo.
pause
exit /b %RESULT%
