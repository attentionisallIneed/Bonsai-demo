@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run_qwen4.ps1" %*
exit /b %ERRORLEVEL%
