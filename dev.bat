@echo off
chcp 65001 >nul
cd /d "%~dp0"
REM 兼容旧入口：转发到 启动.bat
call "%~dp0启动.bat" %*
