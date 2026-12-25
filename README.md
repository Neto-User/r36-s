# R36S como controle sem fio de PC

O R36S (ArkOS) manda os botões para um ESP32 na porta OTG. O ESP32 envia tudo por Bluetooth,
direto ao notebook, ou pelo Wi-Fi quando não há Bluetooth, e o notebook com Windows cria um controle de Xbox 360 virtual para os jogos.

- `r36s/`: programas do cartão do R36S. Copie `wifi-modelo.txt` como `wifi.txt` e preencha só no cartão.
- `pc/`: programas do notebook. `1-instalar.bat` uma vez, depois `esp32 - jogar.bat`.
- `gravar/`: primeira gravação do ESP32, pelo cabo USB.
- `placa/`: programa que o ESP32 baixa sozinho pelo Wi-Fi.
- `fonte-da-placa/`: código do ESP32 (ESP-IDF 5.5).

Ao abrir, o `esp32 - jogar` baixa daqui o que mudou e, se preciso, manda a placa se atualizar.
Nada é trocado durante o jogo. Nunca coloque aqui o seu `wifi.txt`: ele tem a senha do Wi-Fi.

Para publicar uma versão: aumente `VERSAO` em `main.c` se a placa mudou, compile, copie o
`r36s_radio.bin` para `placa/placa.bin` e rode `python3 publicar.py` antes do commit.
