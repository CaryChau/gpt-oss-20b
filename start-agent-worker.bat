
@echo off
setlocal

REM ==========================================
REM GPT-OSS Agent Worker Launch
REM ==========================================

cd /d D:\gpt-oss-20b

REM Activate Python virtual environment
call .venv\Scripts\activate.bat

REM ==========================================
REM Agent Worker Configuration
REM ==========================================

set "AGENT_POLL_URL=https://bizinfo.world/k_sys/api/agent/poll"
set "AGENT_RESPONSE_URL=https://bizinfo.world/k_sys/api/agent/response"
set "AGENT_HEARTBEAT_URL=https://bizinfo.world/k_sys/api/agent/heartbeat"

set "AGENT_TOKEN=1234567890"

REM Optional worker configuration
set "LLAMA_SERVER_URL=http://127.0.0.1:9931"
set "AGENT_LEASE_SECONDS=90"


REM ==========================================
REM Start llama.cpp Server
REM ==========================================

echo.
echo Starting llama.cpp server...

start "GPT-OSS llama-server" cmd /k ^
"cd /d D:\gpt-oss-20b && llama-server -m D:/models/gpt-oss-20b-MXFP4.gguf --host 0.0.0.0 --port 9931 --ctx-size 0 --jinja -ub 2048 -b 2048 --n-cpu-moe 22"

REM ==========================================
REM Wait for llama-server health check
REM ==========================================

echo.
echo Waiting for llama-server...

:WAIT_LLAMA
curl.exe -s http://127.0.0.1:9931/health >nul

if errorlevel 1 (
    timeout /t 3 /nobreak >nul
    goto WAIT_LLAMA
)

echo llama-server is ready!

REM ==========================================
REM Start Agent Worker
REM ==========================================

echo.
echo Starting GPT-OSS Agent Worker...

python -m gpt_oss.responses_api.agent_worker

pause
