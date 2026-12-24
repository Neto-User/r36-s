"""Confere tudo e monta a lista que o notebook usa para se atualizar. Rode antes de cada commit."""
import hashlib
import json
import os
import re

os.chdir(os.path.dirname(os.path.abspath(__file__)))
versao = int(re.search(r"#define VERSAO (\d+)", open("fonte-da-placa/main/main.c").read())[1])
with open("pc/placa.versao", "w") as a:
    a.write("%d\n" % versao)
for pasta, _, nomes in os.walk("."):
    if "wifi.txt" in nomes:
        raise SystemExit("PARE: %s/wifi.txt pode ter a senha do Wi-Fi" % pasta)
lista = {}
for nome in ("receptor.py", "atualizador.py", "placa.versao"):
    with open("pc/" + nome, "rb") as a:
        lista[nome] = hashlib.sha256(a.read()).hexdigest()
with open("pc/lista.json", "w") as a:
    json.dump(lista, a, indent=1)
print("placa versao %d, %d arquivos na lista" % (versao, len(lista)))
