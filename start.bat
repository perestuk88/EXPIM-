@echo off
chcp 65001 >nul
cd /d "%~dp0"
title EXPIM
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY (
  echo.
  echo Python не найден.
  echo Установите его с https://www.python.org/downloads/
  echo и поставьте галочку "Add python.exe to PATH". Потом снова запустите start.bat
  echo.
  start "" https://www.python.org/downloads/
  pause
  exit /b 1
)
%PY% app\server.py
pause
