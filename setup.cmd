@echo off
rem Headstart setup for Windows: double-click this file.
rem It runs setup.ps1 for this one time without changing your PowerShell settings (no need for
rem Set-ExecutionPolicy or Unblock-File).
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1"
echo.
pause
