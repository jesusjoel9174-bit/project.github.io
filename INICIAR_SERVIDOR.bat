@echo off
title PXFX IA - Servidor Backend
color 0A
echo.
echo  ==========================================
echo    PXFX IA - EL PROFE FENIX FOREX
echo    Iniciando servidor backend...
echo  ==========================================
echo.

cd /d "%~dp0"

REM Intentar arrancar con Python directamente
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --reload

if %ERRORLEVEL% neq 0 (
    echo.
    echo  [ERROR] Fallo al iniciar. Intentando con ruta alternativa...
    cd backend
    python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
)

pause
