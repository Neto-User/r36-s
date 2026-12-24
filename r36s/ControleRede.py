#!/usr/bin/env python3
"""R36S como controle de PC pela rede.

Pensado para a ponte pelo celular: R36S -> cabo USB -> celular Android com
"ancoragem USB" -> Wi-Fi -> PC. Tambem serve para um adaptador Wi-Fi no R36S.

O celular faz NAT, entao o R36S nao enxerga o PC por anuncio na rede. Para achar
o PC, ele descobre qual e a rede do outro lado do celular e pergunta a cada
endereco dela se o receptor esta ali. Se nao der certo, da para digitar o IP.
"""
import argparse
import os
import select
import socket
import struct
import sys
import time

from ControleSom import BIT, SAIR, Controle, Desenho, acha_controle

PORTA = 36036
OI, ESTADO, PC = b"R36SO", b"R36SE", b"R36SP"
REPETE = 0.015     # repete o estado mesmo sem mudanca, para cobrir perdas
SEM_RESPOSTA = 2.0
ARQUIVO_IP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pc.txt")


def meu_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 9))  # em UDP isto so escolhe a rota, nao envia nada
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def roteador(salto, espera=0.4):
    """IP do roteador que esta a tantos saltos (o pacote morre nele, de proposito)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, salto)
        s.setsockopt(socket.IPPROTO_IP, 11, 1)  # IP_RECVERR
        s.sendto(b"", ("8.8.8.8", 33434 + salto))
        fim = time.monotonic() + espera
        while time.monotonic() < fim:
            try:
                _, extras, _, _ = s.recvmsg(64, 512, 0x2000)  # MSG_ERRQUEUE
            except BlockingIOError:
                time.sleep(0.02)
                continue
            for nivel, tipo, dados in extras:
                if (nivel, tipo) == (0, 11) and len(dados) >= 24 and dados[5] == 11:
                    return socket.inet_ntoa(dados[20:24])
    except OSError:
        pass
    finally:
        s.close()
    return None


def particular(ip):
    a, b = [int(x) for x in ip.split(".")[:2]]
    return a == 10 or (a, b) == (192, 168) or (a == 172 and 16 <= b < 32)


def redes():
    """Prefixos /24 onde o PC pode estar, so em redes particulares."""
    achadas = []
    for ip in (roteador(2), meu_ip()):
        if ip and particular(ip):
            prefixo = ip.rsplit(".", 1)[0]
            if prefixo not in achadas:
                achadas.append(prefixo)
    return achadas


def ip_salvo():
    try:
        with open(ARQUIVO_IP) as f:
            ip = f.read().strip()
        socket.inet_aton(ip)
        return ip if ip.count(".") == 3 else None
    except (OSError, ValueError):
        return None


def salva_ip(ip):
    try:
        with open(ARQUIVO_IP, "w") as f:
            f.write(ip + "\n")
    except OSError:
        pass


class Sair(Exception):
    pass


class Botoes:
    """Diz quais botoes acabaram de ser apertados e cuida do SELECT + START."""

    def __init__(self, controle):
        self.controle = controle
        self.antes = controle.botoes
        self.inicio = None

    def novos(self):
        self.controle.atualiza()
        agora = self.controle.botoes
        novos, self.antes = agora & ~self.antes, agora
        if agora & SAIR == SAIR:
            self.inicio = self.inicio or time.monotonic()
            if time.monotonic() - self.inicio > 3:
                raise Sair
        else:
            self.inicio = None
        return {codigo for codigo, i in BIT.items() if novos >> i & 1}


def digita_ip(botoes, inicial):
    partes, campo = [int(x) for x in inicial.split(".")], 3
    muda = {0x220: 1, 0x221: -1, 0x137: 10, 0x136: -10}
    print("\n\n  IP que aparece na tela do notebook:\n"
          "  esquerda/direita: escolhe   cima/baixo: 1 em 1\n"
          "  L1/R1: 10 em 10             A: confirma\n")
    while True:
        texto = ".".join("[%d]" % v if i == campo else "%d" % v for i, v in enumerate(partes))
        print("\r   " + texto.ljust(30), end="")
        sys.stdout.flush()
        novos = botoes.novos()
        while not novos:
            time.sleep(0.02)
            novos = botoes.novos()
        for codigo in novos:
            if codigo in muda:
                partes[campo] = (partes[campo] + muda[codigo]) % 256
            elif codigo in (0x222, 0x223):
                campo = (campo + (1 if codigo == 0x223 else -1)) % 4
        if 0x130 in novos:
            print("\n")
            return ".".join(str(v) for v in partes)


def procura(rede, botoes, fixo):
    """Pergunta pela rede ate um receptor responder. Devolve (ip, porta)."""
    print("\n  Procurando o notebook...\n"
          "  No notebook, abra a versao pelo celular.\n"
          "  Y: digitar o IP    SELECT + START por 3s: sair\n")
    sys.stdout.flush()
    aviso = None
    conhecido = fixo or ip_salvo()
    while True:
        prefixos = [] if fixo else redes()
        texto = "  Rede: " + (", ".join(p + ".x" for p in prefixos) or fixo or
                              "nenhuma. Ligue a ancoragem USB no celular.")
        if texto != aviso:
            aviso = texto
            print(texto)
            sys.stdout.flush()
        alvos = [conhecido] if conhecido else []
        alvos += ["%s.%d" % (p, i) for p in prefixos for i in range(1, 255)]
        for i, ip in enumerate(alvos):
            try:
                rede.sendto(OI, (ip, PORTA))
            except OSError:
                pass
            if i % 8 == 0 or ip == alvos[-1]:
                fim = time.monotonic() + (0.7 if ip == alvos[-1] else 0.004)
                while True:
                    if 0x133 in botoes.novos():
                        base = conhecido or (prefixos[0] + ".100" if prefixos else "192.168.0.100")
                        conhecido = digita_ip(botoes, base)
                        salva_ip(conhecido)
                    resta = fim - time.monotonic()
                    if resta <= 0:
                        break
                    if select.select([rede], [], [], min(resta, 0.05))[0]:
                        try:
                            dados, origem = rede.recvfrom(64)
                        except OSError:
                            continue
                        if dados == PC:
                            salva_ip(origem[0])
                            return origem
        if not alvos:
            time.sleep(0.3)
            botoes.novos()


def transmite(rede, pc, controle, botoes, desenho, ate=None):
    """Manda o estado ate o PC parar de responder."""
    sessao, seq = os.urandom(4), 0
    ouvido = time.monotonic()
    ultimo, enviado, ping = None, 0.0, 0
    horas = {}  # quando cada pacote saiu, para medir o ping
    while ate is None or time.monotonic() < ate:
        espera = max(0.0, enviado + REPETE - time.monotonic())
        prontos = select.select([rede, controle.fd], [], [], espera)[0]
        agora = time.monotonic()
        if rede in prontos:
            try:
                dados, origem = rede.recvfrom(64)
                if dados[:5] == PC and origem == pc:
                    ouvido = agora
                    if len(dados) == 9:
                        saiu = horas.get(struct.unpack(">I", dados[5:])[0])
                        if saiu is not None:
                            ping = min(65535, round((agora - saiu) * 10000))
            except OSError:
                pass
        botoes.novos()
        estado = controle.estado()
        if estado != ultimo or agora - enviado >= REPETE:
            seq += 1
            horas[seq] = agora
            horas.pop(seq - 256, None)
            try:
                rede.sendto(ESTADO + sessao + struct.pack(">IH", seq, ping) + estado.to_bytes(6, "big"), pc)
            except OSError:
                pass
            ultimo, enviado = estado, agora
            if desenho:
                desenho.mostra(estado)
        if agora - ouvido > SEM_RESPOSTA:
            return


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--entrada")
    p.add_argument("--ip", help="IP do PC, se a busca automatica nao achar")
    p.add_argument("--segundos", type=float)
    p.add_argument("--sem-desenho", action="store_true", help="mostra so o texto")
    a = p.parse_args()

    controle = Controle(a.entrada or acha_controle())
    botoes = Botoes(controle)
    rede = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rede.setblocking(False)
    ate = time.monotonic() + a.segundos if a.segundos else None
    try:
        while ate is None or time.monotonic() < ate:
            pc = procura(rede, botoes, a.ip)
            print("  Conectado ao notebook em %s." % pc[0])
            sys.stdout.flush()
            desenho = None if a.sem_desenho or not sys.stdout.isatty() else Desenho()
            try:
                transmite(rede, pc, controle, botoes, desenho, ate)
            finally:
                if desenho:
                    desenho.fecha()
            print("  O notebook parou de responder.")
    except (Sair, KeyboardInterrupt):
        pass


if __name__ == "__main__":
    main()
