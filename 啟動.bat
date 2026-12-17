@echo off
chcp 65001 >nul
rem 閱卷台 GradeDesk：本機一鍵啟動（雙擊執行），啟動後自動開瀏覽器
cd /d "%~dp0"
set "PY=%USERPROFILE%\anaconda3\envs\ai-grading-assistant\python.exe"
if not exist "%PY%" set "PY=python"
echo 正在啟動閱卷台，網址 http://127.0.0.1:8000 （關閉這個視窗就會停止）
start "" cmd /c "timeout /t 3 >nul & start http://127.0.0.1:8000"
"%PY%" -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
pause
