@echo off
rem OI Radar: checks Python and libraries, installs missing ones, then starts the program.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher.ps1"
if errorlevel 1 pause
