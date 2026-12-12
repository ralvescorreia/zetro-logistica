import json
import time
import requests

from pathlib import Path
from collections import Counter
from tiny_client import consultar

PASTA = Path("instance")
CACHE = PASTA / "catalogo_shopmix_parcial.json"

config = json.loads(
    (PASTA / "politica_shopmix.json").read_text()
)

familias = [
    "Bermuda linho kit",
    "Bermuda sarja social kit",
    "Bermuda Sarja kit"
]

def normalizar(texto):
    return " ".join(str(texto).casefold().split())

def salvar(arquivo, dados):
    temporario = arquivo.with_suffix(".tmp")
    temporario.write_text(
        json.dumps(dados, indent=4, ensure_ascii=False)
    )
    temporario.replace(arquivo)

def consultar_seguro(params):

    for tentativa in range(5):

        try:
            time.sleep(5)
            return consultar("/produtos", params)

        except requests.HTTPError as erro:

            resposta = erro.response

            if resposta is None or resposta.status_code != 429:
                raise

            if tentativa == 4:
                raise

            segundos = 65

            for campo in (
                "Retry-After",
                "X-RateLimit-Reset"
            ):
                try:
                    segundos = max(
                        segundos,
                        int(resposta.headers.get(campo, 0)) + 5
                    )
                except (ValueError, TypeError):
                    pass

            print(
                f"Limite da API atingido. "
                f"Nova tentativa em {segundos} segundos."
            )

            time.sleep(segundos)

if CACHE.exists():
    cache = json.loads(CACHE.read_text())
else:
    cache = {}

catalogo = {}

for familia in familias:

    estado = cache.setdefault(familia, {
        "itens": [],
        "offset": 0,
        "concluido": False
    })

    print("\nConsultando:", familia)

    while not estado["concluido"]:

        resposta = consultar_seguro({
            "nome": familia,
            "situacao": "A",
            "limit": 100,
            "offset": estado["offset"]
        })

        itens = resposta["itens"]
        total = resposta["paginacao"]["total"]

        if not itens and estado["offset"] < total:
            raise RuntimeError("Pagina vazia inesperada")

        anteriores = {
            str(p["id"]) for p in estado["itens"]
        }

        if any(str(p["id"]) in anteriores for p in itens):
            raise RuntimeError("Paginacao repetida")

        estado["itens"].extend(itens)
        estado["offset"] += len(itens)

        estado["concluido"] = (
            estado["offset"] >= total
        )

        salvar(CACHE, cache)

        print(
            f"Consultados: {estado['offset']} "
            f"de {total}"
        )

    for produto in estado["itens"]:
        catalogo[str(produto["id"])] = produto

candidatos = []
pendentes = []

for nome in config["produtos_autorizados"]:

    matches = [
        p for p in catalogo.values()
        if normalizar(p.get("descricao", "")) == normalizar(nome)
        and p.get("sku")
        and p.get("id")
        and p.get("situacao") == "A"
    ]

    if len(matches) == 1:

        p = matches[0]

        candidatos.append({
            "descricao": nome,
            "produto_id": int(p["id"]),
            "sku_tiny": str(p["sku"])
        })

    else:
        pendentes.append(nome)
        print("PENDENTE:", nome, "| Matches:", len(matches))

contagem = Counter(
    p["sku_tiny"] for p in candidatos
)

autorizados = []

for p in candidatos:

    if contagem[p["sku_tiny"]] != 1:
        pendentes.append(p["descricao"])
        print("SKU DUPLICADO:", p["descricao"])
        continue

    autorizados.append(p)

    print(
        "OK |", p["descricao"],
        "| SKU:", p["sku_tiny"],
        "| ID:", p["produto_id"]
    )

salvar(
    PASTA / "produtos_autorizados.json",
    {
        "produtos": autorizados,
        "pendentes": pendentes
    }
)

print("\n========== RESULTADO ==========")
print("Autorizados:", len(config["produtos_autorizados"]))
print("Identificados:", len(autorizados))
print("Pendentes:", len(pendentes))
print("Arquivo de identificacao salvo.")
