@echo off
setlocal
title Sistema de Reconhecimento Facial - TCC ESP32-CAM
set "ROOT_DIR=%~dp0"
cd /d "%ROOT_DIR%"

echo ====================================================================
echo Iniciando Sistema de Reconhecimento Facial (TCC IFSP Birigui)
echo ====================================================================
echo.

:: Garante Node.js no PATH caso nao esteja registrado globalmente
set "PATH=C:\Program Files\nodejs;%PATH%"

if not defined ESP32_URL (
	echo O IP da camera aparece no Monitor Serial do Arduino IDE.
	set /p "ESP32_URL=Informe o IP ou URL base do ESP32-CAM (Enter para iniciar sem camera): "
)
echo.

echo [1/2] Iniciando Servidor Flask (Python - Processamento Facial & API)...
if defined ESP32_URL (
	start "Backend Flask (Port 5000)" cmd /k ""%ROOT_DIR%venv\Scripts\python.exe" "%ROOT_DIR%servidor_reconhecimento.py" --esp32-url "%ESP32_URL%""
	echo O backend tentara conectar ao ESP32-CAM em %ESP32_URL%.
) else (
	start "Backend Flask (Port 5000)" cmd /k ""%ROOT_DIR%venv\Scripts\python.exe" "%ROOT_DIR%servidor_reconhecimento.py""
	echo Camera nao configurada. O backend iniciara sem conexao com o ESP32-CAM.
)

echo [2/2] Iniciando Painel Web Next.js (Port 3000)...
cd /d "%ROOT_DIR%frontend"
start "Frontend Next.js (Port 3000)" cmd /k "npm run dev"

echo.
echo ====================================================================
echo Sistema inicializado com sucesso!
echo - Backend API:  http://localhost:5000
echo - Painel Web:   http://localhost:3000
echo ====================================================================
echo.
pause
