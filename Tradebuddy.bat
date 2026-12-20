@echo off
setlocal
title Tradebuddy
rem Double-click to update Tradebuddy and start it.
rem Your .env, data\ and .venv\ are never touched by the update (they are gitignored).
cd /d "%~dp0"
if "%~1"=="--updated" goto packages

echo.
echo === 1/3  Getting the latest version ===
call :update
rem The update may have changed this file while it runs, so start the new copy fresh (all on one line).
call "%~f0" --updated & exit /b

:packages
echo.
echo === 2/3  Checking Python packages ===
if exist ".venv\Scripts\python.exe" goto haspython
echo Creating the Python environment, this takes a minute the first time...
py -m venv .venv
if not exist ".venv\Scripts\python.exe" python -m venv .venv
if exist ".venv\Scripts\python.exe" goto haspython
echo Could not create .venv. Install Python from https://www.python.org/downloads/ and tick Add to PATH.
pause
exit /b 1

:haspython
set "REQ=requirements.txt"
if exist "requirements-mt5.txt" set "REQ=requirements-mt5.txt"
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r "%REQ%"
if errorlevel 1 echo Package install had a problem - see above. Trying to start anyway.

if exist ".env" goto start
copy /y ".env.example" ".env" >nul
echo Created .env from .env.example. Add your keys with: notepad .env

:start
echo.
echo === 3/3  Starting Tradebuddy at http://127.0.0.1:8080 ===
echo Keep this window open. Close it, or press Ctrl+C, to stop Tradebuddy.
echo.
start "" /b powershell -NoProfile -Command "Start-Sleep 5; Start-Process 'http://127.0.0.1:8080'"
".venv\Scripts\python.exe" -m uvicorn ta.api:app --port 8080

echo.
echo Tradebuddy stopped.
pause
exit /b 0

rem ---------------------------------------------------------------------------
rem Update step. Never blocks startup: no password prompts, 60 second limit.
:update
where git >nul 2>nul
if errorlevel 1 goto :nogit
if not exist ".git" goto :norepo
set GIT_TERMINAL_PROMPT=0
set GCM_INTERACTIVE=never
set GIT_ASKPASS=
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Start-Process git -ArgumentList 'pull','--ff-only','--autostash','origin','main' -NoNewWindow -PassThru; $null = $p.Handle; if (-not $p.WaitForExit(60000)) { & taskkill /T /F /PID $p.Id | Out-Null; exit 999 }; exit $p.ExitCode"
if errorlevel 999 goto :timeout
if errorlevel 1 goto :pullfail
echo Update step done.
exit /b 0
:nogit
echo Git is not installed, so skipping the update. Install it from https://git-scm.com/download/win
exit /b 0
:norepo
echo This folder is not linked to GitHub yet, so skipping the update.
exit /b 0
:timeout
echo Update took over 60 seconds and was stopped. Starting the version you already have.
echo If this keeps happening, open PowerShell in this folder and run: git pull
exit /b 0
:pullfail
echo Update failed - see the message above. Starting the version you already have.
echo If it mentions sign-in or authentication, open PowerShell in this folder and run: git fetch origin
exit /b 0
