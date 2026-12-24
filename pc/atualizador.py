"""Baixa do GitHub o que mudou, antes de o controle abrir.

Roda so ao abrir o "esp32 - jogar" ou o "esp32 - testar", nunca durante o jogo. Sem internet,
ou se algo vier errado, nao mexe em nada e o controle abre com o que ja estava na pasta.
"""
import hashlib
import json
import os
import re
import sys
import urllib.request

ORIGEM = "https://raw.githubusercontent.com/Neto-User/r36-s/main/"
PASTA = os.path.dirname(os.path.abspath(__file__))
# So estes tipos entram. Os .bat ficam de fora: o Windows se perde se um .bat muda enquanto roda
NOME_CERTO = re.compile(r"[A-Za-z0-9_-]+\.(py|versao)")


def baixa(caminho, limite=2000000):
    with urllib.request.urlopen(ORIGEM + caminho, timeout=4) as r:
        dados = r.read(limite + 1)
    if len(dados) > limite:
        raise ValueError("arquivo grande demais: " + caminho)
    return dados


def resumo(dados):
    return hashlib.sha256(dados).hexdigest()


def atualiza():
    """Devolve os nomes trocados. So troca depois que todos chegaram inteiros."""
    novos = {}
    for nome, certo in json.loads(baixa("pc/lista.json").decode()).items():
        if not NOME_CERTO.fullmatch(nome):
            raise ValueError("nome nao permitido na lista: " + nome)
        try:
            with open(os.path.join(PASTA, nome), "rb") as a:
                if resumo(a.read()) == certo:
                    continue
        except OSError:
            pass
        dados = baixa("pc/" + nome)
        if resumo(dados) != certo:
            raise ValueError("o arquivo %s ainda nao chegou inteiro" % nome)
        if nome.endswith(".py"):
            compile(dados, nome, "exec")
        novos[nome] = dados
    for nome, dados in novos.items():
        with open(os.path.join(PASTA, nome + ".novo"), "wb") as a:
            a.write(dados)
    for nome in novos:
        os.replace(os.path.join(PASTA, nome + ".novo"), os.path.join(PASTA, nome))
    return sorted(novos)


if __name__ == "__main__":
    print("Procurando atualizacao...")
    try:
        trocados = atualiza()
        print("Atualizado: " + ", ".join(trocados) if trocados else "Ja esta na versao mais nova.")
    except Exception as erro:  # nada aqui pode impedir o controle de abrir
        print("Sem atualizar agora (%s). O controle abre normal." % erro, file=sys.stderr)
