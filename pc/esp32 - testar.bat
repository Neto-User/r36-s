@echo off
cd /d "%~dp0"
py atualizador.py
py receptor.py --rede --teste
pause
