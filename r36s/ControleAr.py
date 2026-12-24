#!/usr/bin/env python3
"""R36S como controle de PC, sem fio: alto-falante do R36S -> microfone do PC.

O sinal do cabo (ControleSom.py) nao sobrevive ao eco da sala. Aqui cada bit
tem um par de tons proprio e o tom mais forte do par diz se ele vale 0 ou 1.
Todos os bits tocam juntos e sem parar; o PC compara os pares umas 200 vezes
por segundo e so aceita o conjunto se o CRC bater.

Cada tom completa um numero inteiro de ciclos em 768 amostras (16 ms), entao
repetir o mesmo bloco da um som continuo, sem estalos.
"""
import argparse
import math
import struct
import sys
import time

from ControleSom import EIXOS, SAIR, TAXA, Controle, Desenho, Som, acha_controle

BLOCO = 768
BITS_ESTADO, BITS_CRC = 27, 12
PARES = BITS_ESTADO + BITS_CRC
FAIXAS = {"agudo": 232, "audivel": 80}  # primeiro tom, em passos de 62,5 Hz
NIVEIS = [3, 3, 1, 1]                   # passos para cada lado: X, Y, RX, RY
LARGURA_BITS = [3, 3, 2, 2]
SEGURA = 3   # blocos que um estado dura no minimo, para o PC conseguir ler
RAMPA = 192  # amostras de transicao suave entre estados


def crc12(n):
    r = 0xFFF
    for i in range(BITS_ESTADO - 1, -1, -1):
        topo = (r >> 11 ^ n >> i) & 1
        r = r << 1 & 0xFFF
        if topo:
            r ^= 0x80F
    return r


def compacta(botoes, eixos):
    """17 botoes + analogicos em degraus = 27 bits. eixos vao de -1 a 1."""
    n, pos = botoes & 0x1FFFF, 17
    for v, nivel, largura in zip(eixos, NIVEIS, LARGURA_BITS):
        n |= (round(max(-1.0, min(1.0, v)) * nivel) + nivel) << pos
        pos += largura
    return n


class ModuladorAr:
    def __init__(self, faixa="agudo"):
        base = FAIXAS[faixa]
        passo = 2 * math.pi / BLOCO
        ciclo = [math.cos(passo * i) for i in range(BLOCO)]
        quarto = BLOCO // 4
        self.dif = []
        onda = [0.0] * BLOCO
        for p in range(PARES):
            # Fases espalhadas para os tons nao somarem todos no mesmo pico
            fase = math.pi * p * p / PARES
            c, s = math.cos(fase), math.sin(fase)
            zero, um = [[c * ciclo[k * i % BLOCO] + s * ciclo[(k * i + quarto) % BLOCO]
                         for i in range(BLOCO)] for k in (base + 2 * p, base + 2 * p + 1)]
            onda = [a + b for a, b in zip(onda, zero)]
            self.dif.append([b - a for a, b in zip(zero, um)])
        self.escala = 30000 / (3.4 * math.sqrt(PARES / 2))
        self.onda = onda
        self.palavra = 0
        self.som = self._pcm(onda)

    def _pcm(self, onda):
        e = self.escala
        mono = [max(-32000, min(32000, int(v * e))) for v in onda]
        return struct.pack("<%dh" % (2 * len(mono)), *[v for v in mono for _ in (0, 1)])

    def bloco(self, estado):
        palavra = estado << BITS_CRC | crc12(estado)
        muda = palavra ^ self.palavra
        if not muda:
            return self.som
        nova = self.onda
        for p in range(PARES):
            if muda >> p & 1:
                if palavra >> p & 1:
                    nova = [a + d for a, d in zip(nova, self.dif[p])]
                else:
                    nova = [a - d for a, d in zip(nova, self.dif[p])]
        velha, self.onda, self.palavra = self.onda, nova, palavra
        self.som = self._pcm(nova)
        rampa = [(a * (RAMPA - i) + b * i) / RAMPA
                 for i, (a, b) in enumerate(zip(velha[:RAMPA], nova))]
        return self._pcm(rampa) + self.som[RAMPA * 4:]


class Segurador:
    """Segura cada estado por alguns blocos sem perder toques rapidos."""

    def __init__(self):
        self.atual = None
        self.blocos = 0
        self.apertou = 0

    def passa(self, botoes, eixos):
        self.apertou |= botoes
        self.blocos += 1
        if self.atual is None or self.blocos >= SEGURA:
            novo = compacta(self.apertou, eixos)
            if novo != self.atual:
                self.atual, self.blocos = novo, 0
            self.apertou = 0
        return self.atual


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--entrada")
    p.add_argument("--som", default="default")
    p.add_argument("--faixa", choices=sorted(FAIXAS), default="agudo")
    p.add_argument("--segundos", type=float, help="para sozinho depois desse tempo de som")
    p.add_argument("--sem-desenho", action="store_true", help="mostra so o texto")
    a = p.parse_args()

    print("\n  Preparando os tons...")
    sys.stdout.flush()
    controle = Controle(a.entrada or acha_controle())
    mod, segura = ModuladorAr(a.faixa), Segurador()
    som = Som(a.som, 40000)
    print("  R36S ligado como controle sem fio, pelo alto-falante.\n"
          "  Para sair: segure SELECT + START por 3 segundos.\n")
    sys.stdout.flush()
    desenho = None if a.sem_desenho or not sys.stdout.isatty() else Desenho()
    inicio_saida = None
    enviados = 0
    try:
        while a.segundos is None or enviados < a.segundos * TAXA:
            controle.atualiza()
            eixos = []
            for e in EIXOS:
                minimo, maximo = controle.faixa[e]
                eixos.append((2 * controle.valor[e] - minimo - maximo) / (maximo - minimo))
            som.toca(mod.bloco(segura.passa(controle.botoes, eixos)))
            enviados += BLOCO
            if desenho:
                desenho.mostra(controle.estado())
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
