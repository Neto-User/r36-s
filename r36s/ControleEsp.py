#!/usr/bin/env python3
"""R36S como controle de PC, com um ESP32 na porta OTG fazendo o sem fio.

R36S -> USB -> ESP32 -> Wi-Fi -> receptor.py no PC.

O nome e a senha do Wi-Fi ficam no arquivo wifi.txt, ao lado deste.
"""
import argparse
import binascii
import ctypes
import fcntl
import glob
import os
import select
import socket
import struct
import sys
import termios
import threading
import time

from ControleRede import Botoes, Sair
from ControleSom import Controle, Desenho, acha_controle

AQUI = os.path.dirname(os.path.abspath(__file__))
REPETE = 0.05  # o ESP32 repete por conta propria; isto so prova que o R36S esta vivo
SITUACAO = ["ESP32 pronto, enviando o Wi-Fi...", "ESP32 entrando no Wi-Fi...",
            "ESP32 procurando o notebook...", "Conectado"]


def explica_queda(motivo):
    """Motivos de queda do Wi-Fi que o ESP32 informa, em portugues."""
    if motivo in (200, 201, 210, 211, 212):
        return "nao achei a rede. Confira o nome no wifi.txt (precisa ser 2,4 GHz)"
    if motivo in (2, 14, 15, 202, 204):
        return "a senha parece errada. Confira o wifi.txt"
    return "motivo %d" % motivo


def quadro(tipo, dados):
    corpo = tipo + bytes([len(dados)]) + dados
    return b"\xa5\x5a" + corpo + struct.pack(">H", binascii.crc_hqx(corpo, 0xFFFF))


class Leitor:
    """Junta os bytes que chegam e separa os quadros com CRC certo."""

    def __init__(self):
        self.guarda = b""

    def alimenta(self, dados):
        self.guarda += dados
        saida = []
        while True:
            i = self.guarda.find(b"\xa5\x5a")
            if i < 0:
                self.guarda = self.guarda[-1:]
                return saida
            self.guarda = self.guarda[i:]
            if len(self.guarda) < 4 or len(self.guarda) < self.guarda[3] + 6:
                return saida
            n = self.guarda[3] + 6
            q = self.guarda[:n]
            if binascii.crc_hqx(q[2:-2], 0xFFFF) == struct.unpack(">H", q[-2:])[0]:
                saida.append((q[2:3], q[4:-2]))
                self.guarda = self.guarda[n:]
            else:
                self.guarda = self.guarda[2:]


class SerialTty:
    """Placas com CP210x, FTDI, PL2303 ou USB nativo: o sistema ja cria a porta."""

    def __init__(self, caminho):
        self.fd = os.open(caminho, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        a = termios.tcgetattr(self.fd)
        a[0] = a[1] = a[3] = 0
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        a[4] = a[5] = termios.B115200
        a[6][termios.VMIN] = a[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSANOW, a)

    def le(self):
        try:
            return os.read(self.fd, 256)
        except BlockingIOError:
            return b""

    def escreve(self, dados):
        try:
            os.write(self.fd, dados)
        except BlockingIOError:
            pass  # porta cheia: o proximo quadro leva o estado mais novo

    def fecha(self):
        os.close(self.fd)


class _Controle(ctypes.Structure):
    _fields_ = [("tipo", ctypes.c_uint8), ("pedido", ctypes.c_uint8), ("valor", ctypes.c_uint16),
                ("indice", ctypes.c_uint16), ("tamanho", ctypes.c_uint16),
                ("espera", ctypes.c_uint32), ("dados", ctypes.c_void_p)]


class _Bloco(ctypes.Structure):
    _fields_ = [("ponta", ctypes.c_uint), ("tamanho", ctypes.c_uint),
                ("espera", ctypes.c_uint), ("dados", ctypes.c_void_p)]


def _iowr(n, estrutura):
    return 3 << 30 | ctypes.sizeof(estrutura) << 16 | ord("U") << 8 | n


class SerialCh340:
    """Placas com CH340. O kernel do ArkOS vem sem esse driver, entao falamos
    direto com o chip pelo USB, com os mesmos comandos que o driver do Linux usa."""

    def __init__(self, caminho):
        self.fd = os.open(caminho, os.O_RDWR)
        fcntl.ioctl(self.fd, 0x8004550F, struct.pack("I", 0))  # USBDEVFS_CLAIMINTERFACE
        self._pede(0x5F, 0, 0, 2)            # versao do chip
        self._manda(0xA1, 0, 0)              # inicia a serial
        self._manda(0x9A, 0x1312, 0xCC83)    # 115200, sem segurar bytes
        self._manda(0x9A, 0x2518, 0x00C3)    # liga envio e recepcao, 8N1
        self._manda(0x9A, 0x0F2C, 0x0008)    # ajuste fino da velocidade
        self._manda(0xA4, 0xFFFF, 0)         # DTR e RTS soltos: nao reinicia o ESP32
        self.chegou = []
        self.erro = None
        threading.Thread(target=self._ouve, daemon=True).start()

    def _manda(self, pedido, valor, indice):
        fcntl.ioctl(self.fd, _iowr(0, _Controle),
                    bytearray(_Controle(0x40, pedido, valor, indice, 0, 1000, None)))

    def _pede(self, pedido, valor, indice, n):
        dados = ctypes.create_string_buffer(n)
        fcntl.ioctl(self.fd, _iowr(0, _Controle), bytearray(
            _Controle(0xC0, pedido, valor, indice, n, 1000, ctypes.addressof(dados))))
        return dados.raw

    def _bloco(self, ponta, dados, espera):
        return fcntl.ioctl(self.fd, _iowr(2, _Bloco), bytearray(
            _Bloco(ponta, len(dados), espera, ctypes.addressof(dados))))

    def _ouve(self):
        dados = ctypes.create_string_buffer(32)
        while True:
            try:
                n = self._bloco(0x82, dados, 1000)
                if n:
                    self.chegou.append(dados.raw[:n])
            except TimeoutError:
                continue
            except OSError as e:
                self.erro = e
                return

    def le(self):
        if self.erro:
            raise self.erro
        saida = b""
        while self.chegou:
            saida += self.chegou.pop(0)
        return saida

    def escreve(self, dados):
        for i in range(0, len(dados), 32):
            parte = dados[i:i + 32]
            self._bloco(0x02, ctypes.create_string_buffer(parte, len(parte)), 200)

    def fecha(self):
        os.close(self.fd)


def le_texto(caminho):
    try:
        with open(caminho) as f:
            return f.read().strip()
    except OSError:
        return ""


def acha_esp():
    for porta in sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")):
        return SerialTty(porta)
    for pasta in glob.glob("/sys/bus/usb/devices/*"):
        if (le_texto(pasta + "/idVendor"), le_texto(pasta + "/idProduct")) in (
                ("1a86", "7523"), ("1a86", "5523")):
            return SerialCh340("/dev/bus/usb/%03d/%03d" % (
                int(le_texto(pasta + "/busnum")), int(le_texto(pasta + "/devnum"))))
    return None


def le_wifi(caminho):
    """wifi.txt tem duas linhas: nome=... e senha=..."""
    achado = {}
    try:
        with open(caminho, encoding="utf-8-sig") as f:
            for linha in f:
                chave, igual, valor = linha.rstrip("\r\n").partition("=")
                if igual:
                    achado[chave.strip().lower()] = valor.strip()
    except (OSError, UnicodeDecodeError):
        pass
    nome, senha = achado.get("nome", ""), achado.get("senha", "")
    if not nome or nome == "NOME_DO_WIFI":
        sys.exit("Falta preencher o arquivo wifi.txt com o nome e a senha do Wi-Fi.")
    if len(nome.encode()) > 32 or len(senha.encode()) > 63:
        sys.exit("O nome ou a senha no wifi.txt esta grande demais.")
    return nome.encode() + b"\0" + senha.encode() + b"\0"


def usa(serial, wifi, controle, botoes, com_desenho, ate):
    """Conversa com o ESP32 ate ele ser desligado (OSError) ou o tempo acabar."""
    leitor, desenho = Leitor(), None
    situacao, desde = None, time.monotonic()
    ultimo, enviado, pediu, avisou = None, 0.0, 0.0, False
    ouvido = time.monotonic()
    bytes_lidos, amostra, extra = 0, b"", None
    try:
        while ate is None or time.monotonic() < ate:
            select.select([controle.fd], [], [], 0.01)
            botoes.novos()
            agora = time.monotonic()
            lido = serial.le()
            bytes_lidos += len(lido)
            amostra = (amostra + lido)[-120:]
            for tipo, dados in leitor.alimenta(lido):
                if tipo == b"D" and len(dados) >= 2:
                    if extra is None and dados[0] == 9:
                        print("  Faltou energia para o ESP32; ele reiniciou com o radio mais fraco.")
                    extra = dados
                if tipo != b"S" or len(dados) != 7:
                    continue
                ouvido = agora
                if dados[0] == 0 and agora - pediu > 0.5:
                    pediu = agora
                    serial.escreve(quadro(b"W", wifi))
                if dados[0] == situacao or dados[0] >= len(SITUACAO):
                    continue
                situacao, desde, avisou = dados[0], agora, False
                if desenho:
                    desenho.fecha()
                    desenho = None
                texto = SITUACAO[situacao]
                if situacao == 3:
                    texto += " ao notebook em %s." % socket.inet_ntoa(dados[3:7])
                    desenho = Desenho() if com_desenho else None
                if not desenho:
                    print("  " + texto)
                    sys.stdout.flush()
            if agora - ouvido > 5 and not avisou:
                avisou = True
                print("  O ESP32 nao responde. Grave de novo a versao mais nova.")
                print("  Diagnostico: %d bytes recebidos" % bytes_lidos)
                if bytes_lidos:
                    print("  " + "".join(chr(b) if 32 <= b < 127 else "." for b in amostra))
                sys.stdout.flush()
            elif situacao == 1 and agora - desde > 15 and not avisou:
                avisou = True
                print("  Nao entrou no Wi-Fi: " + explica_queda(extra[1] if extra else 0))
                sys.stdout.flush()
            estado = controle.estado()
            if estado != ultimo or agora - enviado > REPETE:
                serial.escreve(quadro(b"E", estado.to_bytes(6, "big")))
                ultimo, enviado = estado, agora
                if desenho:
                    desenho.mostra(estado)
    finally:
        if desenho:
            desenho.fecha()
        serial.fecha()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--entrada")
    p.add_argument("--serial", help="porta do ESP32, se a busca nao achar")
    p.add_argument("--wifi", default=os.path.join(AQUI, "wifi.txt"))
    p.add_argument("--segundos", type=float)
    p.add_argument("--sem-desenho", action="store_true", help="mostra so o texto")
    a = p.parse_args()

    wifi = le_wifi(a.wifi)
    controle = Controle(a.entrada or acha_controle())
    botoes = Botoes(controle)
    com_desenho = not a.sem_desenho and sys.stdout.isatty()
    ate = time.monotonic() + a.segundos if a.segundos else None
    print("\n  Para sair: segure SELECT + START por 3 segundos.\n")
    esperando = False
    try:
        while ate is None or time.monotonic() < ate:
            try:
                serial = SerialTty(a.serial) if a.serial else acha_esp()
                if serial:
                    print("  ESP32 ligado.")
                    sys.stdout.flush()
                    esperando = False
                    usa(serial, wifi, controle, botoes, com_desenho, ate)
                    continue
            except (OSError, termios.error) as e:
                print("  ESP32 desligado ou com problema:", e)
            if not esperando:
                esperando = True
                print("  Ligue o ESP32 na porta OTG...")
            sys.stdout.flush()
            for _ in range(25):
                botoes.novos()
                time.sleep(0.02)
    except (Sair, KeyboardInterrupt):
        pass


if __name__ == "__main__":
    main()
