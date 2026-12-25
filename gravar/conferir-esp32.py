#!/usr/bin/env python3
"""Confere, no computador, se o ESP32 gravado esta falando pela serial."""
import binascii
import os
import sys
import time

import serial
from serial.tools import list_ports


def acha_quadro(dados):
    i = dados.find(b"\xa5\x5aS\x07")
    while i >= 0:
        q = dados[i:i + 13]
        if len(q) == 13 and binascii.crc_hqx(q[2:11], 0xFFFF) == int.from_bytes(q[11:], "big"):
            return True
        i = dados.find(b"\xa5\x5aS\x07", i + 1)
    return False


def guarda_bluetooth(dados):
    """A placa conta o endereco Bluetooth dela; o receptor.py liga direto nele."""
    i = dados.find(b"\xa5\x5aD\x0a")
    q = dados[i:i + 16]
    if i < 0 or len(q) < 16 or binascii.crc_hqx(q[2:14], 0xFFFF) != int.from_bytes(q[14:], "big"):
        return
    pasta = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(pasta, "placa.bt"), "w") as a:
        a.write(":".join("%02X" % b for b in q[8:14]))


def main():
    portas = sys.argv[1:] or [p.device for p in list_ports.comports()
                              if p.vid in (0x10C4, 0x1A86, 0x0403, 0x303A)]
    if not portas:
        sys.exit("Nao achei a placa. Confira o cabo.")
    for porta in portas:
        s = serial.Serial(baudrate=115200, timeout=0.2)
        s.port = porta
        s.dtr = s.rts = False  # nao reinicia a placa
        s.open()
        dados, fim = b"", time.monotonic() + 6
        while time.monotonic() < fim and not acha_quadro(dados):
            dados += s.read(256)
        dados += s.read(256)
        s.close()
        if acha_quadro(dados):
            guarda_bluetooth(dados)
            print("\n   TUDO CERTO: a placa esta falando (%s). Pode ligar no R36S.\n" % porta)
            return
        print("\n   A placa em %s NAO respondeu. Bytes recebidos: %d" % (porta, len(dados)))
        print("   ", dados[-300:])
    sys.exit(1)


if __name__ == "__main__":
    main()
