#!/bin/bash
# Aparece no menu Ports. Coloque junto do ControleSom.py e do ControleAr.py.
cd "$(dirname "$0")" || exit 1
sudo chmod 666 /dev/tty1 2>/dev/null
exec > /dev/tty1 2>&1
printf '\033c'
if ! sudo -E python3 ControleAr.py --faixa audivel; then
  echo "Deu erro. Tire uma foto desta tela. Voltando em 15 segundos."
  sleep 15
fi
printf '\033c'
