@echo off
setlocal
cd /d "%~dp0"

set "PY=%~dp0..\work\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" goto nopy

"%PY%" "%~dp0lkvm_publisher.py"
if errorlevel 1 goto failed
exit /b 0

:nopy
echo.
echo [ERROR] Project virtualenv python not found.
echo   Expected: %~dp0..\work\.venv\Scripts\python.exe
echo   or:       %~dp0.venv\Scripts\python.exe
echo Run the project setup, or edit this file to use a python.exe with PySide6/OpenCV.
echo.
pause
exit /b 1

:failed
echo.
echo LKVM publisher exited with an error. Press any key to close.
pause
exit /b 1
