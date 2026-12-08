@echo off
rem Start the Content Factory web app on http://127.0.0.1:8770 (Windows)
rem data\.env is loaded by the backend itself (app/env.py); existing non-empty env vars win.
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

if "%CF_PORT%"=="" set "CF_PORT=8770"
if "%CF_HOST%"=="" set "CF_HOST=127.0.0.1"
if "%NO_PROXY%"=="" (set "NO_PROXY=127.0.0.1,localhost,::1") else (set "NO_PROXY=%NO_PROXY%,127.0.0.1,localhost,::1")
set "no_proxy=%NO_PROXY%"

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo 找不到 .venv。請先在這個資料夾執行：
  echo   uv venv .venv
  echo   uv pip install --python .venv\Scripts\python.exe -r requirements.txt
  pause
  exit /b 1
)

curl.exe -fsS -o NUL --max-time 2 http://127.0.0.1:8090/health >nul 2>&1
if errorlevel 1 echo 提醒：audio.cpp 伺服器（:8090）沒在跑，配音會失敗。可先執行 audiocpp-webui。

echo 內容工廠啟動中：http://%CF_HOST%:%CF_PORT%  （按 Ctrl+C 停止）
if /i "%~1"=="--open" start "" "http://%CF_HOST%:%CF_PORT%"
"%PY%" -m uvicorn app.main:app --host %CF_HOST% --port %CF_PORT%
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
