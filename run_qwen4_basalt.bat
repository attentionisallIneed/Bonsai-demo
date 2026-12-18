@echo off
"%~dp0.venv-basalt\Scripts\python.exe" "%~dp0run_qwen4_basalt.py" %*
exit /b %ERRORLEVEL%
