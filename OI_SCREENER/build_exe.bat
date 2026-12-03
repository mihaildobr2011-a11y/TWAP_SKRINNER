@echo off
rem OI Radar: builds "dist\OI Radar\OI Radar.exe" with PyInstaller.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher.ps1" -Build
if errorlevel 1 pause
