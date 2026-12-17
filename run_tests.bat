@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Python не найден. Смотрите README.md, шаг 1.
  pause
  exit /b 1
)
%PY% -m unittest discover -s tests -v
pause
