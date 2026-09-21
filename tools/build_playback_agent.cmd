@echo off
setlocal

set "ROOT=%~dp0.."
set "DIST=%ROOT%\release-next"
set "WORK=%ROOT%\build\pyinstaller-next"

python -m PyInstaller --noconfirm --clean --onedir --console --name PlaybackAgent ^
  --distpath "%DIST%" ^
  --workpath "%WORK%" ^
  --specpath "%WORK%" ^
  --paths "%ROOT%\agent" ^
  --collect-all playwright ^
  "%ROOT%\agent\playback_http_service.py"

if errorlevel 1 exit /b %errorlevel%

echo.
echo Package created: "%DIST%\PlaybackAgent\PlaybackAgent.exe"
