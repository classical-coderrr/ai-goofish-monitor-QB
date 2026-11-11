@echo off
chcp 65001 >nul
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$p=Join-Path '%~dp0' 'start-mardi.ps1'; & ([scriptblock]::Create([IO.File]::ReadAllText($p,[Text.Encoding]::UTF8))) -LauncherRoot '%~dp0'"
if errorlevel 1 pause
