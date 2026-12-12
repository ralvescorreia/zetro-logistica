import json
import time
import requests

from pathlib import Path
from tiny_client import consultar

CACHE = Path("instance/consulta_skus.json")
SAIDA = Path("instance/produtos_autorizados.json")

familias = {
    "LIN": "Bermuda linho",
    "SSO": "Bermuda sarja social",
    "SAR": "Bermuda Sarja"
}

def salvar(arquivo, dados):
    temporario = arquivo.with_suffix(".tmp")
    temporario.write_text(
        json.dumps(dados, indent=4, ensure_ascii=False)
    )
    temporario.replace(arquivo)

def normalizar(texto):
    return " ".join(str(texto).casefold().split())

def pesquisar(sku):

    for tentativa in range(5):

        try:
            time.sleep(5)

            return consultar("/produtos", {
                "codigo": sku,
                "limit": 100,
                "offset": 0
            })

        except requests.HTTPError as erro:

            if (
                erro.response is None
                or erro.response.status_code != 429
                or tentativa == 4
            ):
                raise

            segundos = 65

            try:
                segundos = max(
                    segundos,
                    int(erro.response.headers.get("Retry-After", 0)) + 5
                )
            except (ValueError, TypeError):
                pass

            print(f"Limite da API. Aguardando {segundos}s.")
            time.sleep(segundos)

cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}

encontrados = []
pendentes = []

for prefixo, modelo in familias.items():

    for tamanho in range(34, 53, 2):

        for kit in (2, 3):

            sku = f"ZET-{prefixo}-{tamanho}-K{kit}"
            nome = f"{modelo} kit - Sortidas - {tamanho} kit com {kit}"

            if sku in cache:
                dados = cache[sku]
            else:
                dados = pesquisar(sku)

            matches = [
                p for p in dados["itens"]
                if p.get("sku") == sku
                and p.get("situacao") == "A"
                and p.get("id")
                and normalizar(p.get("descricao")) == normalizar(nome)
            ]

            if len(matches) == 1 and dados["paginacao"]["total"] == 1:

                p = matches[0]

                encontrados.append({
                    "descricao": nome,
                    "produto_id": int(p["id"]),
                    "sku_tiny": sku
                })

                cache[sku] = dados
                salvar(CACHE, cache)

                print(f"OK | {sku} | ID: {p['id']}")

            else:

                pendentes.append(nome)
                print(f"PENDENTE | {sku}")

if len({p["produto_id"] for p in encontrados}) != len(encontrados):
    raise RuntimeError("IDs duplicados. Revisao necessaria")

salvar(SAIDA, {
    "produtos": encontrados,
    "pendentes": pendentes
})

print("\n========== RESULTADO ==========")
print("Autorizados: 60")
print("Identificados:", len(encontrados))
print("Pendentes:", len(pendentes))
print("Arquivo salvo com sucesso.")
