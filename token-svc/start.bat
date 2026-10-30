@echo off
title Token Service Launcher (backend + interface)
cd /d "%~dp0"

REM ---- 1) pick a Python interpreter (prefer py -3, fallback python) ----
set PY=
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
  where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
  echo [ERROR] Python not found. Install Python 3.10+ and enable "Add to PATH".
  pause
  exit /b 1
)

REM ---- 2) ensure dependencies (fastapi / uvicorn / python-multipart / pymysql) ----
%PY% -c "import fastapi, uvicorn, multipart, pymysql" >nul 2>&1
if errorlevel 1 (
  echo [INFO] dependencies missing, installing fastapi uvicorn python-multipart pymysql ...
  %PY% -m pip install -q fastapi uvicorn python-multipart pymysql
)

REM ---- 3) clean stale markers from previous run ----
if exist port.txt           del /q port.txt
if exist pid.txt            del /q pid.txt
if exist interface_port.txt del /q interface_port.txt
if exist interface_pid.txt  del /q interface_pid.txt

REM ---- 4) launch BOTH services (each auto-picks a free port) ----
REM   backendToolLists.py :8000  后台管理 + 给 MCP 提供 tools_list
REM   interface.py        :8001  用户信息业务接口（/api/kb/*）
start /b "" %PY% backendToolLists.py
start /b "" %PY% interface.py

REM ---- 5) wait for both port files ----
echo Starting services ...
:wait
if not exist port.txt goto wait1
if not exist interface_port.txt goto wait1
goto opened
:wait1
timeout /t 1 >nul
goto wait
:opened

set /p PORT=<port.txt
set /p IPORT=<interface_port.txt
echo.
echo ==================================================
echo  Backend   (admin + tools_list) : http://127.0.0.1:%PORT%/
echo  Interface (user info business) : http://127.0.0.1:%IPORT%/health
echo ==================================================
echo  Opening browser ...
start "" http://127.0.0.1:%PORT%/
echo  Press any key to STOP both services.
pause >nul

REM ---- 6) stop both services by PID ----
if exist pid.txt (
  set /p PID=<pid.txt
  taskkill /pid %PID% /f >nul 2>&1
)
if exist interface_pid.txt (
  set /p IPID=<interface_pid.txt
  taskkill /pid %IPID% /f >nul 2>&1
)
echo Services stopped.
