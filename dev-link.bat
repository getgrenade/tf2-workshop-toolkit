@echo off
setlocal
rem Links Blender 5.2's add-on folder to this repository's source.
rem Run "dev-link.bat --unlink" to remove the link again.
set "PS_ARGS="
if /I "%~1"=="--unlink" set "PS_ARGS=-Unlink"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\dev_link.ps1" %PS_ARGS%
set "LINK_RESULT=%ERRORLEVEL%"
if not "%LINK_RESULT%"=="0" echo Linking failed. See the error above.
pause
exit /b %LINK_RESULT%
