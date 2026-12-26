#!/usr/bin/env python3
"""R36S como controle de PC, pelo cabo de audio (lado do PC).

Escuta a entrada de som, decodifica os quadros e cria um controle de Xbox 360
virtual. Com --teste so mostra os botoes na tela e nao cria controle nenhum.
"""
import os
import json
import argparse
import array
import binascii
import queue
import socket
import struct
import sys
import threading
import time
import wave

NOMES = ["A", "B", "X", "Y", "L1", "R1", "L2", "R2", "CIMA", "BAIXO",
         "ESQUERDA", "DIREITA", "SELECT", "START", "L3", "R3", "FN"]
SEM_SINAL = 0.15  # segundos sem quadro bom ate soltar todos os botoes


class Decodificador:
    """Recebe amostras (-32768 a 32767) e devolve estados de 48 bits validos."""

    def __init__(self, taxa=48000, meio_bit_s=4 / 48000):
        self.t_nominal = taxa * meio_bit_s
        self.t = self.t_nominal
        self.alfa = 1 - 6.2832 * 200 / taxa      # tira a componente continua
        self.queda = 1 - 1 / (0.02 * taxa)       # medidor de volume
        self.x1 = self.y1 = self.pico = 0.0
        self.nivel = False
        self.n = 0
        self.zero = self.borda = 0.0
        self.longos = []
        self.bits = None
        self.meio = False
        self.bons = self.ruins = 0

    def alimenta(self, amostras):
        saida = []
        x1, y1, pico, n = self.x1, self.y1, self.pico, self.n
        nivel, zero = self.nivel, self.zero
        alfa, queda = self.alfa, self.queda
        for x in amostras:
            y = alfa * (y1 + x - x1)
            m = y if y >= 0 else -y
            pico = m if m > pico else pico * queda
            if (y >= 0) != (y1 >= 0):
                zero = n - 1 + y1 / (y1 - y)
            limiar = pico * 0.2 if pico > 150 else 30
            if (y < -limiar) if nivel else (y > limiar):
                nivel = not nivel
                estado = self._intervalo(zero - self.borda)
                self.borda = zero
                if estado is not None:
                    saida.append(estado)
            x1, y1 = x, y
            n += 1
        self.x1, self.y1, self.pico, self.n = x1, y1, pico, n
        self.nivel, self.zero = nivel, zero
        return saida

    def _intervalo(self, d):
        r = d / self.t_nominal
        if 2.5 <= r < 3.6:
            self.bits = None
            self.longos.append(d)
            if len(self.longos) >= 2:
                self.t = (self.longos[-1] + self.longos[-2]) / 6
                self.bits, self.meio, self.longos = [], False, []
            return None
        self.longos = []
        if self.bits is None:
            return None
        r = d / self.t
        if 0.4 < r < 1.5:
            if self.meio:
                self.bits.append(1)
            self.meio = not self.meio
        elif 1.5 <= r < 2.5 and not self.meio:
            self.bits.append(0)
        else:
            self.bits = None
            self.ruins += 1
            return None
        if len(self.bits) < 64:
            return None
        n = 0
        for b in self.bits:
            n = n << 1 | b
        self.bits = None
        dados = n.to_bytes(8, "big")
        # CRC certo e versao 1: qualquer outra coisa e ruido
        if binascii.crc_hqx(dados[:6], 0xFFFF) != n & 0xFFFF or n >> 62 != 1:
            self.ruins += 1
            return None
        self.bons += 1
        return n >> 16


class DecodificadorAr:
    """Versao sem fio: compara pares de tons captados pelo microfone.

    Os numeros abaixo tem de ser iguais aos do ControleAr.py.
    """

    BLOCO, JANELA, PASSO = 768, 1536, 240
    BITS_ESTADO, BITS_CRC = 27, 12
    PARES = BITS_ESTADO + BITS_CRC
    FAIXAS = {"agudo": 232, "audivel": 80}
    CERTEZA = 0.5  # diferenca media minima entre os dois tons de cada par

    def __init__(self):
        import numpy as np
        self.np = np
        self.peso = np.hanning(self.JANELA)
        multiplo = self.JANELA // self.BLOCO
        self.tons = {nome: (base + np.arange(2 * self.PARES)) * multiplo
                     for nome, base in self.FAIXAS.items()}
        self.anterior = dict.fromkeys(self.FAIXAS)
        self.guarda = np.zeros(0)
        self.pico = 0.0
        self.bons = self.ruins = 0

    def alimenta(self, amostras):
        np = self.np
        if len(amostras) == 0:
            return []
        novas = np.asarray(amostras, dtype=float)
        self.pico = float(np.abs(novas).max())
        self.guarda = np.concatenate([self.guarda, novas])
        saida, i = [], 0
        while i + self.JANELA <= len(self.guarda):
            espectro = np.abs(np.fft.rfft(self.guarda[i:i + self.JANELA] * self.peso))
            i += self.PASSO
            for faixa, tons in self.tons.items():
                n = self._le(espectro[tons].reshape(self.PARES, 2) + 1e-6)
                # Duas leituras seguidas iguais, para ruido nao virar botao
                if n is not None and n == self.anterior[faixa]:
                    self.bons += 1
                    saida.append(self._converte(n))
                self.anterior[faixa] = n
        self.guarda = self.guarda[i:]
        return saida

    def _le(self, m):
        np = self.np
        if np.mean(np.abs(m[:, 1] - m[:, 0]) / m.sum(axis=1)) < self.CERTEZA:
            return None
        palavra = 0
        for p in np.flatnonzero(m[:, 1] > m[:, 0]):
            palavra |= 1 << int(p)
        n = palavra >> self.BITS_CRC
        r = 0xFFF
        for i in range(self.BITS_ESTADO - 1, -1, -1):
            topo = (r >> 11 ^ n >> i) & 1
            r = r << 1 & 0xFFF
            if topo:
                r ^= 0x80F
        if r != palavra & 0xFFF:
            self.ruins += 1
            return None
        return n

    @staticmethod
    def _converte(n):
        """Passa para o mesmo formato de 48 bits da versao com cabo."""
        estado, pos = n & 0x1FFFF, 17
        for i, (nivel, largura) in enumerate(((3, 3), (3, 3), (1, 2), (1, 2))):
            v = (n >> pos & (1 << largura) - 1) - nivel
            estado |= 64 + round(63 * max(-1.0, min(1.0, v / nivel))) << (18 + 7 * i)
            pos += largura
        return estado


def abre_estado(estado):
    botoes = {nome for i, nome in enumerate(NOMES) if estado >> i & 1}
    eixos = []
    for i in range(4):
        v = max(-1.0, min(1.0, ((estado >> (18 + 7 * i) & 127) - 64) / 63))
        eixos.append(v)
    return botoes, eixos


def versao_nova():
    """Versao do programa da placa que esta no GitHub, trazida pelo atualizador.py."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "placa.versao")) as a:
            return int(a.read())
    except (OSError, ValueError):
        return None


class Rede:
    """Versao pela rede: recebe os estados por UDP e responde ao R36S.

    Os textos e a porta tem de ser iguais aos do ControleRede.py.
    """

    PORTA = 36036
    OI, ESTADO, PC, NOVO, POR_BT = b"R36SO", b"R36SE", b"R36SP", b"R36SU", b"R36SB"

    def __init__(self, porta=PORTA):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", porta))
        self.sock.settimeout(0.02)
        self.dono = self.sessao = None
        self.seq = 0
        self.pings = []  # ida e volta em ms, medida pelo R36S
        self.visto = self.respondeu = 0.0
        self.placa = None  # informacoes que o ESP32 manda junto
        self.versao = None  # do programa da placa; None se ela ainda nao atualiza pela rede
        self.atualizando = 0  # 0 nada, 1 baixando, 2 falhou
        self.endereco_bt = None
        self.pausa = 0.0  # maior tempo sem receber nada, enquanto ligado

    def recebe(self, agora):
        """Espera um pouco por pacotes. Devolve a lista de estados novos."""
        estados = self._le_um(agora)
        # Se juntou fila, esvazia de uma vez para o jogo nunca ver botao atrasado
        self.sock.setblocking(False)
        for _ in range(500):
            novo = self._le_um(agora)
            if novo is None:
                break
            estados = (estados or []) + novo
        self.sock.settimeout(0.02)
        return estados or []

    def _le_um(self, agora):
        try:
            dados, origem = self.sock.recvfrom(64)
        except OSError:  # nada chegou, ou aviso do Windows sobre envio anterior
            return None
        if dados == self.OI:
            self._responde(origem)
            return []
        if len(dados) not in (21, 29, 32, 38) or dados[:5] != self.ESTADO:
            return []
        sessao = dados[5:9]
        seq, ping = struct.unpack(">IH", dados[9:15])
        if sessao != self.sessao:
            # Um R36S por vez: outro so entra se o atual parou
            if self.sessao is not None and agora - self.visto < 1 and origem[0] != self.dono:
                return []
            self.sessao, self.dono, self.seq, self.pings = sessao, origem[0], 0, []
        if seq <= self.seq:
            return []  # atrasado ou repetido
        if agora - self.visto < 1:
            self.pausa = max(self.pausa, agora - self.visto)
        self.seq, self.visto, self.origem = seq, agora, origem
        if ping:
            self.pings = self.pings[-199:] + [ping / 10]
        if agora - self.respondeu > 0.1:
            self.respondeu = agora
            self._responde(origem, dados[9:13])
        if len(dados) >= 29:
            self.placa = struct.unpack(">BBBBbH", dados[21:28])
        if len(dados) >= 32:
            self.versao, self.atualizando = struct.unpack(">HB", dados[29:32])
        if len(dados) == 38:
            self.endereco_bt = ":".join("%02X" % b for b in dados[32:38])
        return [int.from_bytes(dados[15:21], "big")]

    def atualiza_placa(self, versao):
        """Avisa a placa que ha programa novo. Ela mesma baixa, do endereco gravado nela."""
        try:
            self.sock.sendto(self.NOVO + struct.pack(">H", versao), self.origem)
        except OSError:
            pass

    def passa_para_bluetooth(self):
        """Pede a placa que reinicie falando por Bluetooth."""
        try:
            self.sock.sendto(self.POR_BT, self.origem)
        except OSError:
            pass

    def _responde(self, origem, seq=b""):
        try:
            self.sock.sendto(self.PC + seq, origem)
        except OSError:
            pass


def quadro(tipo, dados):
    corpo = tipo + bytes([len(dados)]) + dados
    return b"\xa5\x5a" + corpo + binascii.crc_hqx(corpo, 0xFFFF).to_bytes(2, "big")


def separa_quadros(sobra):
    """Tira de um monte de bytes os quadros inteiros. Devolve (quadros, o que sobrou)."""
    quadros = []
    while True:
        i = sobra.find(b"\xa5\x5a")
        if i < 0:
            return quadros, sobra[-1:]
        sobra = sobra[i:]
        if len(sobra) < 4 or len(sobra) < sobra[3] + 6:
            return quadros, sobra
        n = sobra[3]
        if binascii.crc_hqx(sobra[2:4 + n], 0xFFFF) == int.from_bytes(sobra[4 + n:6 + n], "big"):
            quadros.append((sobra[2:3], sobra[4:4 + n]))
            sobra = sobra[6 + n:]
        else:
            sobra = sobra[2:]


def abre_bluetooth(endereco):
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    try:
        s.connect((endereco, 1))  # sem prazo: o Windows pode estar esperando o emparelhamento
    except OSError:
        s.close()
        raise
    return s


class Bluetooth(threading.Thread):
    """Liga direto na placa, sem roteador, e entrega tudo a classe Rede como se fosse UDP.

    Assim o resto do programa e um so para os dois caminhos.
    """

    ARQUIVO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "placa.bt")
    # No Bluetooth a placa so pode falar logo depois de ouvir o computador, e parado ele
    # so chama a cada 25 ms. Um byte vazio neste ritmo da a vez a placa muito antes.
    RITMO = 0.003

    def __init__(self):
        super().__init__(daemon=True)
        self.envio = threading.Lock()
        self.aberto = False
        self.erro = None  # texto para mostrar uma vez
        self.parado = False
        self.tem = hasattr(socket, "AF_BLUETOOTH")
        if self.tem:
            try:  # sem radio Bluetooth ligado, o Windows recusa ja aqui
                socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM).close()
            except OSError:
                self.tem = False
        try:
            with open(self.ARQUIVO) as a:
                self.endereco = a.read().strip() or None
        except OSError:
            self.endereco = None

    def aprende(self, endereco):
        """Guarda o endereco da placa, que ela conta quando conecta."""
        if endereco == self.endereco:
            return
        self.endereco = endereco
        try:
            with open(self.ARQUIVO, "w") as a:
                a.write(endereco)
        except OSError:
            pass  # vale so desta vez

    def run(self):
        while self.tem and not self.parado:
            if not self.endereco:
                time.sleep(0.2)
                continue
            try:
                radio = abre_bluetooth(self.endereco)
            except OSError as erro:
                self.erro = str(erro)
                if getattr(erro, "winerror", None) in (10047, 10050):
                    self.tem = False  # o radio Bluetooth do computador esta desligado
                time.sleep(1)
                continue
            self.erro, self.aberto = None, True
            try:
                self._liga(radio)
            except OSError:
                pass
            self.aberto = False
            radio.close()

    def _liga(self, radio):
        ponta = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ponta.connect(("127.0.0.1", Rede.PORTA))
        volta = threading.Thread(target=self._volta, args=(ponta, radio), daemon=True)
        volta.start()
        threading.Thread(target=self._chama, args=(radio,), daemon=True).start()
        sobra = b""
        try:
            while not self.parado:
                lido = radio.recv(1024)
                if not lido:
                    return
                quadros, sobra = separa_quadros(sobra + lido)
                for tipo, dados in quadros:
                    if tipo == b"E":
                        try:
                            ponta.send(Rede.ESTADO + dados)
                        except OSError:
                            pass  # o Windows repete aqui um aviso de envio anterior
        finally:
            self.aberto = False
            volta.join(1)
            ponta.close()

    def _chama(self, radio):
        """Da a vez a placa o tempo todo. Ela ignora o byte zero entre os quadros."""
        while self.aberto:
            try:
                with self.envio:
                    radio.sendall(b"\0")
            except OSError:
                return
            time.sleep(self.RITMO)

    def _volta(self, ponta, radio):
        """Respostas do programa para a placa."""
        ponta.settimeout(0.2)
        while self.aberto:
            try:
                dados = ponta.recv(64)
            except OSError:
                time.sleep(0.001)
                continue
            tipo = {Rede.PC: b"P", Rede.NOVO: b"U"}.get(dados[:5])
            if tipo and len(dados) > 5:
                try:
                    with self.envio:
                        radio.sendall(quadro(tipo, dados[5:]))
                except OSError:
                    return


def meus_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 9))  # em UDP isto so escolhe a rota, nao envia nada
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        ips += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    return [ip for i, ip in enumerate(ips) if ip not in ips[:i] and not ip.startswith("127.")]


def motivo_da_queda(antes, depois, por_bt=False):
    """Compara o que o ESP32 contou antes e depois de sumir."""
    if not antes or not depois:
        return None
    if depois[5] < antes[5]:
        if depois[0] == 3:
            return "a placa reiniciou sozinha (programa novo)"
        if depois[0] == 9:
            return "a placa reiniciou por FALTA DE ENERGIA na porta OTG"
        return "a placa reiniciou (codigo %d). Pode ser o cabo ou a energia" % depois[0]
    if depois[2] != antes[2]:
        return "a placa perdeu o Wi-Fi (codigo %d)" % depois[1]
    if depois[3] != antes[3]:
        return "o R36S parou de mandar os botoes por um instante"
    if por_bt:
        return "o Bluetooth perdeu o sinal. Chegue mais perto do notebook"
    return "a rede travou entre a placa, o roteador e este computador"


def ajusta_windows():
    """Evita que o Windows deixe este programa lento enquanto o jogo roda."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes
    k = ctypes.windll.kernel32
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.SetPriorityClass(k.GetCurrentProcess(), 0x80)  # HIGH_PRIORITY_CLASS
    # O Windows economiza energia nos programas que ficam atras do jogo; aqui nao pode
    try:
        k.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        for quais in (5, 1):  # velocidade e relogio fino; o Windows 10 so conhece a velocidade
            semfreio = (wintypes.DWORD * 3)(1, quais, 0)  # versao, o que controla, sem economia
            if k.SetProcessInformation(k.GetCurrentProcess(), 4, ctypes.byref(semfreio), 12):
                break
    except AttributeError:
        pass  # Windows antigo nao tem essa economia
    # Pausas de 3 ms precisam do relogio fino; o normal do Windows anda de 15 em 15 ms
    ctypes.windll.winmm.timeBeginPeriod(1)
    # Sem isto, um clique dentro da janela preta congela o programa
    k.GetStdHandle.restype = wintypes.HANDLE
    k.GetStdHandle.argtypes = [wintypes.DWORD]
    k.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    entrada, modo = k.GetStdHandle(-10 & 0xFFFFFFFF), wintypes.DWORD()
    if k.GetConsoleMode(entrada, ctypes.byref(modo)):
        k.SetConsoleMode(entrada, modo.value & ~0x40 | 0x80)


def roda_rede(ponte):
    ajusta_windows()
    rede = Rede()
    bt = Bluetooth()
    bt.start()
    if not bt.tem:
        print("Bluetooth desligado ou ausente neste computador: vou usar so o Wi-Fi.")
    elif bt.endereco:
        print("Tentando primeiro o Bluetooth, direto na placa (%s)." % bt.endereco)
        print("Se o Windows pedir para emparelhar com 'Controle R36S', aceite.")
    print("Esperando o R36S pela rede. IP deste computador:", " ou ".join(meus_ips()) or "sem rede")
    print("Ao conectar, gire os dois analogicos ate o fim, em circulo, por 3 segundos.")
    print("Se o Windows perguntar do firewall, permita. Ctrl+C para sair.")
    conectado, mostrou, antes, inicio = False, 0.0, None, time.monotonic()
    nova, pediu, repetiu = versao_nova(), None, 0.0
    de_proposito = False  # a placa sumiu porque este programa pediu
    trocou, avisou_bt, travou, passou = False, False, 0.0, time.monotonic()
    while True:
        estados = rede.recebe(time.monotonic())
        agora = time.monotonic()
        travou, passou = max(travou, agora - passou), agora
        ponte.recebe(estados, agora)
        ligado = ponte.quando is not None and agora - ponte.quando < 1
        if ligado != conectado:
            conectado = ligado
            hora = time.strftime("%H:%M:%S")
            if ligado:
                motivo = None if de_proposito else motivo_da_queda(antes, rede.placa, bt.aberto)
                de_proposito = False
                rede.pausa, travou, rede.pings, mostrou = 0.0, 0.0, [], agora
                print("\n%s R36S conectado por %s." % (hora, "BLUETOOTH, direto" if bt.aberto else "Wi-Fi")
                      + (" Motivo da queda: %s." % motivo if motivo else ""),
                      flush=True)
            else:
                antes, inicio = rede.placa, agora
                print("\n%s R36S sumiu. Esperando ele voltar..." % hora, flush=True)
        if bt.erro and bt.endereco and not ligado and not avisou_bt and agora - inicio > 20:
            avisou_bt = True
            print("\nO Bluetooth ainda nao ligou (%s).\nNo Windows, abra Configuracoes, Bluetooth e "
                  "dispositivos, Adicionar dispositivo, e escolha 'Controle R36S'." % bt.erro, flush=True)
        if ligado and rede.endereco_bt:
            bt.aprende(rede.endereco_bt)
        # Se veio pelo Wi-Fi e ha Bluetooth, troca de caminho uma vez, logo ao conectar
        if ligado and rede.endereco_bt and bt.tem and not bt.aberto and not trocou \
                and (not nova or rede.versao >= nova):
            trocou = de_proposito = True
            print("Passando para o Bluetooth, direto na placa. Espere uns 10 segundos...", flush=True)
            rede.passa_para_bluetooth()
        # So na primeira conexao depois de abrir: nunca reinicia a placa no meio do jogo
        if ligado and nova and pediu is None and rede.versao is not None:
            pediu = agora
            if nova > rede.versao:
                print("Atualizando a placa pela rede (versao %d para %d). Espere ela voltar, "
                      "uns 30 segundos..." % (rede.versao, nova), flush=True)
            else:
                nova = None
        # O aviso pode se perder no ar: repete por 3 segundos, ate a placa dizer que comecou
        if ligado and nova and pediu is not None and agora - pediu < 3 and rede.versao < nova \
                and not rede.atualizando and agora - repetiu > 0.5:
            repetiu, de_proposito = agora, True
            rede.atualiza_placa(nova)
        if nova and pediu is not None and (rede.versao >= nova or rede.atualizando == 2):
            print("\nPlaca atualizada para a versao %d." % rede.versao if rede.versao >= nova else
                  "\nA placa nao conseguiu baixar a versao nova. Ela segue com a atual.", flush=True)
            nova = None
        if ligado and rede.pings and agora - mostrou > 3:
            mostrou = agora
            p = sorted(rede.pings)
            sinal = rede.placa[4] if rede.placa else 0
            print("\nPing do R36S (ida e volta) por %s: normal %.1f ms, pior %.1f ms" % (
                "Bluetooth" if bt.aberto else "Wi-Fi", p[len(p) // 2], p[-1])
                  + ", maior pausa %.0f ms" % (1000 * rede.pausa)
                  + (", ESTE COMPUTADOR travou %.0f ms" % (1000 * travou) if travou > 0.08 else "")
                  + (", sinal da placa %d dBm (%s)" % (sinal, "bom" if sinal >= -65 else
                                                       "medio" if sinal >= -75 else "FRACO")
                     if sinal else ""), flush=True)
            rede.pausa = travou = 0.0
            if ponte.calibracao:
                print(ponte.calibracao.texto(), flush=True)


class ControleXbox:
    def __init__(self):
        import vgamepad as vg
        self.pad = vg.VX360Gamepad()
        b = vg.XUSB_BUTTON
        self.mapa = {
            "A": b.XUSB_GAMEPAD_A, "B": b.XUSB_GAMEPAD_B,
            "X": b.XUSB_GAMEPAD_X, "Y": b.XUSB_GAMEPAD_Y,
            "L1": b.XUSB_GAMEPAD_LEFT_SHOULDER, "R1": b.XUSB_GAMEPAD_RIGHT_SHOULDER,
            "CIMA": b.XUSB_GAMEPAD_DPAD_UP, "BAIXO": b.XUSB_GAMEPAD_DPAD_DOWN,
            "ESQUERDA": b.XUSB_GAMEPAD_DPAD_LEFT, "DIREITA": b.XUSB_GAMEPAD_DPAD_RIGHT,
            "SELECT": b.XUSB_GAMEPAD_BACK, "START": b.XUSB_GAMEPAD_START,
            "L3": b.XUSB_GAMEPAD_LEFT_THUMB, "R3": b.XUSB_GAMEPAD_RIGHT_THUMB,
            "FN": b.XUSB_GAMEPAD_GUIDE,
        }

    def aplica(self, botoes, eixos):
        for nome, botao in self.mapa.items():
            (self.pad.press_button if nome in botoes else self.pad.release_button)(button=botao)
        self.pad.left_trigger(value=255 if "L2" in botoes else 0)
        self.pad.right_trigger(value=255 if "R2" in botoes else 0)
        # No Linux "para cima" e negativo; no Xbox e positivo
        self.pad.left_joystick_float(eixos[0], -eixos[1])
        self.pad.right_joystick_float(eixos[2], -eixos[3])
        self.pad.update()


class Tela:
    def aplica(self, botoes, eixos):
        nomes = " ".join(n for n in NOMES if n in botoes) or "(nada apertado)"
        texto = "%-45s analogicos %+.2f %+.2f | %+.2f %+.2f" % ((nomes,) + tuple(eixos))
        print("\r" + texto, end="   ", flush=True)


class Calibracao:
    """Aprende ate onde cada analogico chega e estica esse alcance para 100%.

    Comeca supondo alcance curto. Quando o analogico vai mais longe, guarda o novo limite,
    um para cada lado, porque um analogico pode ser curto so para um lado.
    """
    MINIMO = 0.3  # alcance suposto antes de aprender
    PARADO = 0.05  # tremida do analogico solto
    LEITURAS = 5  # leituras seguidas para acreditar num limite novo

    def __init__(self, arquivo=None):
        self.arquivo = arquivo
        self.limite = [[self.MINIMO, self.MINIMO] for _ in range(4)]  # (negativo, positivo)
        self.ultimas = [[] for _ in range(4)]
        self.mudou = None
        try:
            with open(arquivo) as a:
                lidos = [[min(1.0, max(self.MINIMO, float(v))) for v in par] for par in json.load(a)]
            if [len(p) for p in lidos] == [2] * 4:
                self.limite = lidos
        except (OSError, TypeError, ValueError):
            pass

    def passa(self, eixos, agora):
        saida = []
        for limite, ultimas, v in zip(self.limite, self.ultimas, eixos):
            ultimas.append(v)
            del ultimas[:-self.LEITURAS]
            if len(ultimas) == self.LEITURAS:
                for lado, firme in ((0, -max(ultimas)), (1, min(ultimas))):
                    if firme > limite[lado]:
                        limite[lado], self.mudou = firme, agora
            x = (abs(v) - self.PARADO) / (limite[v > 0] - self.PARADO)
            saida.append(max(0.0, min(1.0, x)) * (1 if v > 0 else -1))
        if self.mudou is not None and agora - self.mudou > 1:
            self.mudou = None
            self.guarda()
        return saida

    def guarda(self):
        try:
            with open(self.arquivo, "w") as a:
                json.dump(self.limite, a)
        except (OSError, TypeError):
            pass  # sem o arquivo, so precisa girar de novo na proxima vez

    def texto(self):
        # No Linux "para cima" e o lado negativo
        return "Alcance dos analogicos: " + "; ".join(
            "%s esq %d%% dir %d%% cima %d%% baixo %d%%" % (
                (nome,) + tuple(round(100 * v) for v in self.limite[i] + self.limite[i + 1]))
            for nome, i in (("ESQUERDO", 0), ("DIREITO", 2)))


class Ponte:
    """Liga o decodificador ao controle e solta tudo quando o sinal some."""

    def __init__(self, destino, sem_sinal=SEM_SINAL, calibracao=None):
        self.destino = destino
        self.calibracao = calibracao
        self.sem_sinal = sem_sinal
        self.ultimo = None
        self.quando = None

    def recebe(self, estados, agora):
        for e in estados:
            self.quando = agora
            botoes, eixos = abre_estado(e)
            if self.calibracao:
                eixos = self.calibracao.passa(eixos, agora)
            novo = (botoes, eixos)
            if novo != self.ultimo:
                self.ultimo = novo
                self.destino.aplica(botoes, eixos)
        if self.ultimo is not None and agora - self.quando > self.sem_sinal:
            self.ultimo = None
            self.destino.aplica(set(), [0.0] * 4)


def main():
    p = argparse.ArgumentParser(description="R36S como controle, pelo cabo de som")
    p.add_argument("--teste", action="store_true", help="so mostra os botoes")
    p.add_argument("--lista", action="store_true", help="mostra as entradas de som")
    p.add_argument("--entrada", type=int, help="numero da entrada de som")
    p.add_argument("--wav", help="le de uma gravacao em vez do microfone")
    p.add_argument("--ar", action="store_true", help="versao sem fio, pelo microfone")
    p.add_argument("--gravar", metavar="ARQUIVO", help="grava 10 segundos do microfone")
    p.add_argument("--rede", action="store_true", help="versao pelo celular ou por Wi-Fi")
    a = p.parse_args()
    if a.rede:
        roda_rede(Ponte(Tela() if a.teste else ControleXbox(), 0.3, Calibracao(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibracao.json"))))
    sem_sinal = 0.4 if a.ar else SEM_SINAL

    if a.wav:
        with wave.open(a.wav) as w:
            canais, taxa = w.getnchannels(), w.getframerate()
            amostras = array.array("h", w.readframes(w.getnframes()))[::canais]
        dec = DecodificadorAr() if a.ar else Decodificador(taxa)
        ponte = Ponte(Tela(), sem_sinal)
        for i in range(0, len(amostras), 480):
            ponte.recebe(dec.alimenta(amostras[i:i + 480]), i / taxa)
        print("\nquadros bons: %d, com erro: %d" % (dec.bons, dec.ruins))
        return

    import sounddevice as sd
    if a.lista:
        print(sd.query_devices())
        return
    taxa = 48000
    if a.gravar:
        print("Gravando 10 segundos. Aperte varios botoes do R36S...")
        with sd.RawInputStream(samplerate=taxa, device=a.entrada, channels=1,
                               dtype="int16") as entrada, wave.open(a.gravar, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(taxa)
            for _ in range(100):
                w.writeframes(bytes(entrada.read(taxa // 10)[0]))
        print("Pronto:", a.gravar)
        return
    ponte = Ponte(Tela() if a.teste else ControleXbox(), sem_sinal)
    dec = DecodificadorAr() if a.ar else Decodificador(taxa)
    fila = queue.Queue()
    with sd.RawInputStream(samplerate=taxa, device=a.entrada, channels=1, dtype="int16",
                           latency="low", callback=lambda d, *_: fila.put(bytes(d))):
        print("Escutando. Aperte Ctrl+C para sair.")
        aviso = time.monotonic()
        while True:
            try:
                amostras = array.array("h", fila.get(timeout=0.05))
            except queue.Empty:
                amostras = []
            agora = time.monotonic()
            ponte.recebe(dec.alimenta(amostras), agora)
            if ponte.quando is not None and agora - ponte.quando < 1:
                aviso = agora
            elif agora - aviso > 3:
                aviso = agora
                print("\nSem sinal do R36S. Volume da entrada agora: %d%%. Confira o cabo, "
                      "o volume e a entrada (--lista).".replace(
                          "o cabo", "a distancia" if a.ar else "o cabo") % (100 * dec.pico / 32768))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nEncerrado.")
