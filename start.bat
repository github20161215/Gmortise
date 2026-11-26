@echo off
setlocal
title AgentAncient Launcher (interface + backend + mcp + teacher)
cd /d "%~dp0"

REM ==============================================================
REM  Starts all 4 local services. Code lives in business folders:
REM    interface\interface.py        user business API   (auto port, marker: interface_port.txt)
REM    backend\backendToolLists.py   admin + tools_list  (auto port, marker: port.txt)
REM    mcp\mcp_http.py               MCP gateway         (MCP_PORT, default 8090)
REM    agent\main.py            Doudou teacher      (PORT, default 8300)
REM  Start order matters: interface -> backend -> mcp -> teacher
REM  Logs: logs\interface.log / backend.log / mcp.log / teacher.log
REM ==============================================================

REM ---- local-only admin credentials (env wins if already set) ----
if not defined ADMIN_USER   set "ADMIN_USER=admin"
if not defined ADMIN_PASS   set "ADMIN_PASS=change-me"
if not defined MCP_PORT     set "MCP_PORT=8090"
if not defined TEACHER_PORT set "TEACHER_PORT=8300"

REM ---- 1) pick a Python interpreter ----
set "PY="
where py >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if not defined PY (
  where python >nul 2>&1
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo [ERROR] Python not found. Install Python 3.10+ and enable "Add to PATH".
  pause
  exit /b 1
)

REM ---- 2) core dependencies ----
%PY% -c "import fastapi, uvicorn, multipart, pymysql" >nul 2>&1
if errorlevel 1 (
  echo [INFO] installing fastapi uvicorn python-multipart pymysql ...
  %PY% -m pip install -q fastapi uvicorn python-multipart pymysql
)

REM ---- 3) stop leftovers recorded by the previous run, clean markers ----
if exist "backend\pid.txt"             for /f %%p in (backend\pid.txt)             do taskkill /pid %%p /f >nul 2>&1
if exist "interface\interface_pid.txt" for /f %%p in (interface\interface_pid.txt) do taskkill /pid %%p /f >nul 2>&1
call :killport %MCP_PORT%
call :killport %TEACHER_PORT%
if exist "backend\port.txt"             del /q "backend\port.txt"
if exist "backend\pid.txt"              del /q "backend\pid.txt"
if exist "interface\interface_port.txt" del /q "interface\interface_port.txt"
if exist "interface\interface_pid.txt"  del /q "interface\interface_pid.txt"
if not exist "logs" mkdir "logs"

REM ---- 4) interface ----
echo [1/4] interface ...
start /b "" cmd /c "%PY% interface\interface.py > logs\interface.log 2>&1"
call :waitfile interface\interface_port.txt 40
if errorlevel 1 (
  echo [ERROR] interface failed to start, see logs\interface.log
  goto fail
)

REM ---- 5) backend ----
echo [2/4] backend ...
start /b "" cmd /c "%PY% backend\backendToolLists.py > logs\backend.log 2>&1"
call :waitfile backend\port.txt 40
if errorlevel 1 (
  echo [ERROR] backend failed to start, see logs\backend.log
  goto fail
)

set /p IPORT=<interface\interface_port.txt
set /p BPORT=<backend\port.txt

REM ---- 6) mcp gateway ----
echo [3/4] mcp gateway ...
start /b "" cmd /c "set MCP_PORT=%MCP_PORT%&&%PY% mcp\mcp_http.py > logs\mcp.log 2>&1"

REM ---- 7) teacher (optional: needs langgraph; runs degraded without keys) ----
set "TEACHER_URL=skipped"
%PY% -c "import langgraph" >nul 2>&1
if errorlevel 1 (
  echo [WARN] teacher skipped: langgraph not installed  pip install langgraph
  goto after_teacher
)
echo [4/4] teacher ...
start /b "" cmd /c "set PORT=%TEACHER_PORT%&&%PY% agent\main.py > logs\teacher.log 2>&1"
set "TEACHER_URL=http://127.0.0.1:%TEACHER_PORT%/"
:after_teacher

echo.
echo Waiting for services to answer ...
call :waiturl "http://127.0.0.1:%IPORT%/health"
call :waiturl "http://127.0.0.1:%BPORT%/login"
call :waiturl "http://127.0.0.1:%MCP_PORT%/health"

echo.
echo ==================================================
echo  interface : http://127.0.0.1:%IPORT%/health
echo  backend   : http://127.0.0.1:%BPORT%/     login: %ADMIN_USER%
echo  mcp       : http://127.0.0.1:%MCP_PORT%/mcp
echo  teacher   : %TEACHER_URL%
echo ==================================================
echo  Logs: logs\interface.log backend.log mcp.log teacher.log
echo  Press any key to STOP all services.
if not defined NOBROWSER start "" http://127.0.0.1:%BPORT%/login
pause >nul
goto stop

:fail
echo.
echo Startup aborted. Check the files in logs\ for details.
pause
goto stop

:stop
echo.
echo Stopping ...
if exist "backend\pid.txt"             for /f %%p in (backend\pid.txt)             do taskkill /pid %%p /f >nul 2>&1
if exist "interface\interface_pid.txt" for /f %%p in (interface\interface_pid.txt) do taskkill /pid %%p /f >nul 2>&1
call :killport %MCP_PORT%
call :killport %TEACHER_PORT%
call :killport %BPORT%
call :killport %IPORT%
echo Services stopped.
endlocal
exit /b 0

REM ================= helpers =================
:waitfile
set /a _n=0
:waitfile_loop
if exist "%~1" exit /b 0
set /a _n+=1
if %_n% GEQ %~2 exit /b 1
ping -n 2 127.0.0.1 >nul
goto waitfile_loop

:waiturl
set /a _m=0
:waiturl_loop
curl -s -o nul --max-time 2 "%~1"
if not errorlevel 1 exit /b 0
set /a _m+=1
if %_m% GEQ 15 exit /b 1
ping -n 2 127.0.0.1 >nul
goto waiturl_loop

:killport
for /f %%a in ('powershell -NoProfile -Command "(Get-NetTCPConnection -LocalPort %~1 -State Listen -ErrorAction SilentlyContinue).OwningProcess" 2^>nul') do taskkill /pid %%a /f >nul 2>&1
exit /b 0
