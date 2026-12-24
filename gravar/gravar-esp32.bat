@echo off
cd /d "%~dp0"
echo Isto apaga o programa que estiver hoje no ESP32.
echo Ligue o ESP32 neste computador pelo cabo USB e
pause
py -m pip install esptool
py -m esptool --chip esp32 --baud 460800 write-flash 0x0 r36s-esp32.bin
if errorlevel 1 goto erro
echo.
echo Conferindo se a placa responde...
py conferir-esp32.py
pause
exit /b
:erro
echo.
echo Nao gravou. Se parou em "Connecting...", rode de novo segurando o botao BOOT da placa.
pause
