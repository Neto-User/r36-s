#!/usr/bin/env python3
"""R36S como controle de PC, pelo cabo de audio (lado do R36S).

Le os botoes do aparelho e transforma o estado deles em som na saida de fone.
O programa receptor.py, no PC, faz o caminho contrario.
So usa a biblioteca padrao do Python e a libasound, que o sistema ja tem.

Cada quadro leva o estado COMPLETO do controle, entao perder um quadro nunca
deixa botao preso: o proximo quadro, uns 11 ms depois, corrige.

Quadro: sincronismo (dois pulsos longos) + 48 bits de estado + 16 bits de CRC.
Codigo bifasico: toda virada de bit muda o nivel, e o bit 1 muda tambem no meio.
Assim o sinal nao tem componente continua e pode chegar invertido no PC.
"""
import argparse
import binascii
import ctypes
import fcntl
import os
import select
import shutil
import signal
import struct
import sys
import time

TAXA = 48000
MEIO_BIT = 4  # amostras por meio bit
EVENTO = struct.Struct("llHHi")
EV_KEY, EV_ABS = 1, 3

# Ordem dos bits. Codigos lidos do device tree do R36S.
BOTOES = [
    0x130, 0x131, 0x134, 0x133,  # A (baixo), B (direita), X (esquerda), Y (cima)
    0x136, 0x137, 0x138, 0x139,  # L1, R1, L2, R2
    0x220, 0x221, 0x222, 0x223,  # cima, baixo, esquerda, direita
    0x2C0, 0x2C1, 0x2C2, 0x2C3,  # Select, Start, L3, R3
    0x2C4,                       # FN
]
BIT = {codigo: i for i, codigo in enumerate(BOTOES)}
SAIR = (1 << BIT[0x2C0]) | (1 << BIT[0x2C1])
EIXOS = [0, 1, 3, 4]  # X, Y, RX, RY


class Controle:
    def __init__(self, caminho):
        self.fd = os.open(caminho, os.O_RDONLY | os.O_NONBLOCK)
        self.botoes = 0
        self.valor = {e: 0 for e in EIXOS}
        self.faixa = {e: (-1800, 1800) for e in EIXOS}
        self.sobra = b""
        for e in EIXOS:
            dados = bytearray(24)
            try:
                fcntl.ioctl(self.fd, 0x80184540 + e, dados)  # EVIOCGABS
            except OSError:
                continue
            valor, minimo, maximo = struct.unpack("6i", dados)[:3]
            if maximo > minimo:
                self.valor[e], self.faixa[e] = valor, (minimo, maximo)
        try:
            fcntl.ioctl(self.fd, 0x40044590, 1)  # EVIOCGRAB
        except OSError:
            pass

    def atualiza(self):
        while select.select([self.fd], [], [], 0)[0]:
            try:
                dados = os.read(self.fd, EVENTO.size * 64)
            except BlockingIOError:
                return
            if not dados:
                return
            dados = self.sobra + dados
            fim = len(dados) - len(dados) % EVENTO.size
            self.sobra = dados[fim:]
            for _, _, tipo, codigo, valor in EVENTO.iter_unpack(dados[:fim]):
                if tipo == EV_KEY and codigo in BIT:
                    mascara = 1 << BIT[codigo]
                    self.botoes = self.botoes | mascara if valor else self.botoes & ~mascara
                elif tipo == EV_ABS and codigo in self.valor:
                    self.valor[codigo] = valor

    def estado(self):
        """48 bits: 17 botoes, 1 reservado, 4 eixos de 7 bits (centro 64), 2 de versao."""
        n = self.botoes
        for i, e in enumerate(EIXOS):
            minimo, maximo = self.faixa[e]
            meio, metade = (minimo + maximo) / 2, (maximo - minimo) / 2
            v = 64 + round(63 * max(-1.0, min(1.0, (self.valor[e] - meio) / metade)))
            n |= v << (18 + 7 * i)
        return n | (1 << 46)


class Modulador:
    def __init__(self, meio_bit=MEIO_BIT, amplitude=26000):
        self.pulso = [struct.pack("<hh", a, a) * meio_bit for a in (-amplitude, amplitude)]
        self.nivel = 0

    def _pulso(self, tamanho):
        self.nivel ^= 1
        return self.pulso[self.nivel] * tamanho

    def quadro(self, estado):
        dados = estado.to_bytes(6, "big")
        dados += binascii.crc_hqx(dados, 0xFFFF).to_bytes(2, "big")
        saida = [self._pulso(3), self._pulso(3)]
        for byte in dados:
            for i in range(7, -1, -1):
                if byte >> i & 1:
                    saida += [self._pulso(1), self._pulso(1)]
                else:
                    saida.append(self._pulso(2))
        return b"".join(saida)


class Som:
    def __init__(self, dispositivo, latencia_us=25000):
        self.lib = ctypes.CDLL("libasound.so.2")
        self.lib.snd_strerror.restype = ctypes.c_char_p
        self.lib.snd_pcm_writei.restype = ctypes.c_long
        self.lib.snd_pcm_writei.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_ulong]
        self.pcm = ctypes.c_void_p()
        self._ok(self.lib.snd_pcm_open(ctypes.byref(self.pcm), dispositivo.encode(), 0, 0))
        # 2 = S16_LE, 3 = RW_INTERLEAVED
        self._ok(self.lib.snd_pcm_set_params(self.pcm, 2, 3, 2, TAXA, 1, latencia_us))

    def _ok(self, r):
        if r < 0:
            raise RuntimeError("som: " + self.lib.snd_strerror(r).decode())
        return r

    def toca(self, dados):
        while dados:
            n = self.lib.snd_pcm_writei(self.pcm, dados, len(dados) // 4)
            if n < 0:
                self._ok(self.lib.snd_pcm_recover(self.pcm, int(n), 1))
            else:
                dados = dados[n * 4:]

    def fecha(self):
        self.lib.snd_pcm_close(self.pcm)


class Desenho:
    """Controle animado na tela, em um processo separado.

    O som nunca espera pela tela: o estado vai por um pipe que nao bloqueia e,
    se o desenho estiver atrasado ou parar, o quadro da tela e so descartado.
    """

    ARTE = [
        "    [ L2 ]                [ R2 ]    ",
        "   _[ L1 ]________________[ R1 ]_   ",
        "  /                              \\  ",
        " /     ^                    Y     \\ ",
        "|    <   >    SEL  STA    X   B    |",
        "|      v         FN         A      |",
        "|                                  |",
        "|        .....        .....        |",
        "|        .....        .....        |",
        "|        .....        .....        |",
        " \\      ____________________      / ",
        "  \\____/                    \\____/  ",
    ]
    # linha, coluna, texto, bit em BOTOES, cor
    PECAS = [
        (0, 4, "[ L2 ]", 6, 36), (0, 26, "[ R2 ]", 7, 36),
        (1, 4, "[ L1 ]", 4, 36), (1, 26, "[ R1 ]", 5, 36),
        (3, 7, "^", 8, 37), (5, 7, "v", 9, 37), (4, 5, "<", 10, 37), (4, 9, ">", 11, 37),
        (3, 28, "Y", 3, 33), (4, 26, "X", 2, 34), (4, 30, "B", 1, 31), (5, 28, "A", 0, 32),
        (4, 14, "SEL", 12, 37), (4, 19, "STA", 13, 37), (5, 17, "FN", 16, 37),
    ]
    ANALOGICOS = [(8, 11, 14, 0), (8, 24, 15, 2)]  # centro, bit do clique, eixo
    BALANCO = [0, 0, 0, 0, 1, 1, 1, 1]
    LARGURA = 36
    ALTURA = 17

    def __init__(self):
        leitura, self.fd = os.pipe()
        os.set_blocking(self.fd, False)
        sys.stdout.flush()
        self.pid = os.fork()
        if self.pid == 0:
            try:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                os.close(self.fd)
                os.nice(10)
                self._roda(leitura)
            except BaseException:
                pass
            os._exit(0)
        os.close(leitura)
        self.ultimo = None

    def mostra(self, estado):
        if estado == self.ultimo:
            return
        try:
            os.write(self.fd, estado.to_bytes(6, "big"))
            self.ultimo = estado
        except OSError:
            pass  # tela atrasada: tenta de novo no proximo quadro

    def fecha(self):
        """Encerra o desenho, sem esperar para sempre por uma tela travada."""
        os.close(self.fd)
        for _ in range(50):
            if os.waitpid(self.pid, os.WNOHANG)[0]:
                return
            time.sleep(0.01)
        os.kill(self.pid, signal.SIGKILL)

    def _roda(self, leitura):
        colunas, linhas = shutil.get_terminal_size()
        esquerda = max(0, (colunas - self.LARGURA) // 2)
        topo = max(0, (linhas - self.ALTURA) // 2)
        estado, passo, antes = 64 << 18 | 64 << 25 | 64 << 32 | 64 << 39, 0, {}
        sys.stdout.write("\x1b[2J\x1b[?25l")
        proximo = 0.0
        while True:
            espera = max(0.0, proximo - time.monotonic())
            if select.select([leitura], [], [], espera)[0]:
                dados = os.read(leitura, 6 * 512)
                if not dados:
                    break
                estado = int.from_bytes(dados[-6:], "big")
                time.sleep(0.03)  # no maximo uns 30 desenhos por segundo
            if time.monotonic() >= proximo:
                passo += 1
                proximo = time.monotonic() + 0.2
            for i, linha in enumerate(self.quadro(estado, passo)):
                if antes.get(i) != linha:
                    antes[i] = linha
                    sys.stdout.write("\x1b[%d;%dH%s" % (topo + i + 1, esquerda + 1, linha))
            sys.stdout.flush()
        sys.stdout.write("\x1b[0m\x1b[?25h\x1b[2J\x1b[H")
        sys.stdout.flush()

    def quadro(self, estado, passo):
        tela = [[(c, "0") for c in linha] for linha in self.ARTE]

        def poe(linha, coluna, texto, cor):
            for i, c in enumerate(texto):
                tela[linha][coluna + i] = (c, cor)

        for linha, coluna, texto, bit, cor in self.PECAS:
            poe(linha, coluna, texto, "1;7;%d" % cor if estado >> bit & 1 else "1;%d" % cor)
        for linha, coluna, bit, eixo in self.ANALOGICOS:
            x, y = [((estado >> (18 + 7 * e) & 127) - 64) / 63 for e in (eixo, eixo + 1)]
            cor = "1;7;35" if estado >> bit & 1 else "1;35"
            poe(linha + round(y), coluna + round(2 * x), "O", cor)

        vazia = " " * self.LARGURA
        saida = [self._pinta(l) for l in tela]
        desce = self.BALANCO[passo % len(self.BALANCO)]
        saida = [vazia] * desce + saida + [vazia] * (2 - desce)
        onda = "".join("~" if (i - passo) % 4 < 2 else "-" for i in range(20))
        saida.append("    \x1b[0;1;32mR36S \x1b[36m%s\x1b[32m PC\x1b[0m    " % onda)
        saida.append(vazia)
        saida.append(" Sair: segure SELECT + START por 3s ")
        return saida

    @staticmethod
    def _pinta(celulas):
        saida, atual = [], None
        for c, cor in celulas:
            if cor != atual:
                saida.append("\x1b[0m" if cor == "0" else "\x1b[0;%sm" % cor)
                atual = cor
            saida.append(c)
        return "".join(saida) + "\x1b[0m"


def acha_controle():
    for i in range(32):
        try:
            with open("/sys/class/input/event%d/device/name" % i) as f:
                nome = f.read().strip()
        except OSError:
            continue
        if "gamepad" in nome.lower() or "joypad" in nome.lower():
            print("Controle encontrado:", nome)
            return "/dev/input/event%d" % i
    sys.exit("Nao achei o controle em /dev/input.")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--entrada")
    p.add_argument("--som", default="default")
    p.add_argument("--segundos", type=float, help="para sozinho depois desse tempo de som")
    p.add_argument("--sem-desenho", action="store_true", help="mostra so o texto")
    a = p.parse_args()

    controle = Controle(a.entrada or acha_controle())
    som = Som(a.som)
    mod = Modulador()
    print("\n  R36S ligado como controle pelo cabo de som.\n"
          "  Para sair: segure SELECT + START por 3 segundos.\n")
    sys.stdout.flush()
    # Sem tela de verdade (saida para arquivo), fica so o texto
    desenho = None if a.sem_desenho or not sys.stdout.isatty() else Desenho()
    inicio_saida = None
    enviados = 0
    try:
        while a.segundos is None or enviados < a.segundos * TAXA:
            controle.atualiza()
            estado = controle.estado()
            quadro = mod.quadro(estado)
            som.toca(quadro)
            if desenho:
                desenho.mostra(estado)
            enviados += len(quadro) // 4
            if controle.botoes & SAIR == SAIR:
                inicio_saida = inicio_saida or time.monotonic()
                if time.monotonic() - inicio_saida > 3:
                    break
            else:
                inicio_saida = None
    except KeyboardInterrupt:
        pass
    finally:
        som.fecha()
        if desenho:
            desenho.fecha()


if __name__ == "__main__":
    main()
