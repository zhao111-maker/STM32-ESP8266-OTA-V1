@echo off
chcp 65001 >nul
cd /d "%~dp0"
title STM32 + ESP8266 OTA 上位机
where py >nul 2>nul
if %errorlevel%==0 (
    py "%~dp0ota_sender.py" %*
) else (
    python "%~dp0ota_sender.py" %*
)
if %errorlevel% neq 0 (
    echo.
    echo [提示] 程序异常退出，请确认已安装 Python 3。
    pause
)
