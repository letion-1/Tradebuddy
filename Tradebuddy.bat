@echo off
setlocal
title Tradebuddy
rem Double-click to update Tradebuddy and start it.
rem Your .env, data\ and .venv\ are never touched by the update (they are gitignored).
cd /d "%~dp0"

echo.
echo === 1/3  Getting the latest version ===
where git >nul 2>nul
if errorlevel 1 (
  echo Git is not installed, so skipping the update. Install it from https://git-scm.com/download/win
) else if not exist ".git" (
  echo This folder is not linked to GitHub yet, so skipping the update.
) else (
  git pull --ff-only --autostash origin main
  if errorlevel 1 (
    echo.
    echo Update failed - see the message above. Starting the version you already have.
  )
)

echo.
echo === 2/3  Checking Python packages ===
if not exist ".venv\Scripts\python.exe" (
  echo Creating the Python environment, this takes a minute the first time...
  py -m venv .venv || python -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
  echo Could not create .venv. Install Python from https://www.python.org/downloads/ and tick "Add to PATH".
  pause
  exit /b 1
)
if exist "requirements-mt5.txt" (
  ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements-mt5.txt
) else (
  ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
)
if errorlevel 1 echo Package install had a problem - see above. Trying to start anyway.

if not exist ".env" (
  copy /y ".env.example" ".env" >nul
  echo Created .env from .env.example. Add your keys with: notepad .env
)

echo.
echo === 3/3  Starting Tradebuddy at http://127.0.0.1:8080 ===
echo Keep this window open. Close it, or press Ctrl+C, to stop Tradebuddy.
echo.
start "" /b powershell -NoProfile -Command "Start-Sleep 5; Start-Process 'http://127.0.0.1:8080'"
".venv\Scripts\python.exe" -m uvicorn ta.api:app --port 8080

echo.
echo Tradebuddy stopped.
pause
