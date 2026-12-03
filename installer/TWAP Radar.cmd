@echo off
chcp 65001 >nul
title TWAP Radar
cd /d "%~dp0"
"%~dp0python\python.exe" "%~dp0launch.py"
if errorlevel 1 (
  echo.
  echo Программа завершилась с ошибкой. Подробности - в файле data\twapscan.log
  pause
)
