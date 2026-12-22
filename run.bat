@echo off
rem ASCII-only on purpose: cmd.exe parses .bat with the OEM code page, so
rem non-ASCII text (UTF-8 Chinese) corrupts following command lines.
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul 2>&1

set "APP_DIR=%~dp0"
set "LOG_DIR=%APP_DIR%logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%" >nul 2>&1
set "LOG=%LOG_DIR%\launcher.log"

echo [%DATE% %TIME%] launch requested>>"%LOG%"
echo [%DATE% %TIME%] cwd=%CD%>>"%LOG%"

rem ---- locate interpreter: local venv, shared work venv, then PATH ----
set "PYTHON="
if exist "%APP_DIR%.venv\Scripts\python.exe" set "PYTHON=%APP_DIR%.venv\Scripts\python.exe"
if not defined PYTHON if exist "%APP_DIR%..\work\.venv\Scripts\python.exe" set "PYTHON=%APP_DIR%..\work\.venv\Scripts\python.exe"
if not defined PYTHON if exist "%APP_DIR%..\.venv\Scripts\python.exe" set "PYTHON=%APP_DIR%..\.venv\Scripts\python.exe"
if not defined PYTHON for /f "delims=" %%I in ('where python 2^>nul') do if not defined PYTHON set "PYTHON=%%I"

if not defined PYTHON goto :no_python

echo Interpreter: %PYTHON%
echo [%DATE% %TIME%] interpreter=%PYTHON%>>"%LOG%"

rem Deterministic UTF-8 output in console/log, so Chinese errors are readable.
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

"%PYTHON%" -c "import PySide6" >>"%LOG%" 2>&1
if errorlevel 1 goto :no_pyside6

echo Starting app... log: %LOG%
echo [%DATE% %TIME%] starting main.py>>"%LOG%"
"%PYTHON%" main.py %* >>"%LOG%" 2>&1
set "CODE=%ERRORLEVEL%"
>>"%LOG%" echo [%DATE% %TIME%] exit code=%CODE%

if not "%CODE%"=="0" goto :failed

echo App exited normally.
endlocal
exit /b 0

:no_python
echo.
echo [ERROR] No Python interpreter found.
echo   Looked for:
echo     %APP_DIR%.venv\Scripts\python.exe
echo     %APP_DIR%..\work\.venv\Scripts\python.exe
echo     python on PATH
echo   Fix: install Python 3.10+, then run
echo     python -m venv .venv
echo     .venv\Scripts\python.exe -m pip install -r requirements.txt
echo [%DATE% %TIME%] ERROR: no python found>>"%LOG%"
goto :halt

:no_pyside6
echo.
echo [ERROR] PySide6 is not installed in: %PYTHON%
echo   Fix:
echo     "%PYTHON%" -m pip install -r requirements.txt
echo [%DATE% %TIME%] ERROR: PySide6 import failed>>"%LOG%"
goto :halt

:failed
echo.
echo [ERROR] App exited with code %CODE%.
echo   Last log lines from: %LOG%
if exist "%LOG%" powershell -NoProfile -Command "Get-Content -LiteralPath '%LOG%' -Tail 40 -Encoding UTF8"
goto :halt

:halt
echo.
echo This window stays open so the error can be read. Press any key to close.
pause
endlocal
exit /b 1
