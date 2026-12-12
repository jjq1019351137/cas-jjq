@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PATH=%USERPROFILE%\.local;%USERPROFILE%\.local\bin;%PATH%"

echo ========================================
echo   cloud-jjq 一键启动 + 健康验证
echo   后端 : http://127.0.0.1:8000/docs
echo   前端 : http://127.0.0.1:5173/
echo ========================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\dev.ps1" %*
set "ERR=%ERRORLEVEL%"

echo.
if "%ERR%"=="0" (
  echo [启动] 验证通过。可直接打开 http://127.0.0.1:5173/
) else (
  echo [启动] 启动或验证失败，退出码 %ERR%
  echo        请查看新开的 Backend / Frontend 窗口日志
)
echo.
pause
exit /b %ERR%
