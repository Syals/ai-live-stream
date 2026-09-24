@echo off
rem 用 PyInstaller 把 agent 的 HTTP 服务打成 onedir 可执行包（含 Playwright 全部依赖）
setlocal

rem 发行目录与构建中间目录都放在仓库内，避免污染系统临时目录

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
