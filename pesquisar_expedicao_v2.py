import requests
import json
import time
from getpass import getpass
from tiny_client import consultar

ID_PEDIDO = 759927097
ID_NF = 759927102

# Buscar forma de envio no pedido de venda

pedido = consultar(f"/pedidos/{ID_PEDIDO}")

transportador = pedido.get("transportador") or {}
forma = transportador.get("formaEnvio")

print("\n===== FORMA DE ENVIO - PEDIDO =====")
print(json.dumps(forma, ensure_ascii=False, indent=2))

# Consultar API V2

token = getpass("\nToken API V2: ").strip()

def consultar_v2(servico, parametros):
    time.sleep(3)

    resposta = requests.post(
        "https://api.tiny.com.br/api2/" + servico,
        data={
            "token": token,
            "formato": "json",
            **parametros
        },
        timeout=30
    )

    resposta.raise_for_status()
    retorno = resposta.json().get("retorno", {})

    print("Status:", retorno.get("status"))
    print("Erros:", retorno.get("erros"))

    return retorno

def mostrar_expedicao(obj):
    campos = [
        "id", "idExpedicao", "idObjeto",
        "tipoObjeto", "idAgrupamento",
        "situacao", "formaEnvio", "idFormaEnvio"
    ]

    if isinstance(obj, dict):
        if "idObjeto" in obj or "idExpedicao" in obj:
            print({
                k: obj[k] for k in campos
                if k in obj
            })

        for valor in obj.values():
            mostrar_expedicao(valor)

    elif isinstance(obj, list):
        for valor in obj:
            mostrar_expedicao(valor)

# Teste 1: consultar diretamente pela NF

print("\n===== CONSULTA DIRETA DA EXPEDICAO =====")

retorno = consultar_v2("expedicao.obter.php", {
    "idObjeto": ID_NF,
    "tipoObjeto": "notafiscal"
})

print("Campos:", list(retorno.keys()))
mostrar_expedicao(retorno)

# Teste 2: pesquisar pela forma de envio

if isinstance(forma, dict):
    candidatos = [
        forma.get("id"),
        forma.get("codigo"),
        forma.get("nome")
    ]
else:
    candidatos = [forma]

candidatos = list(dict.fromkeys(
    str(v) for v in candidatos if v
))

for valor in candidatos:

    print("\n===== PESQUISA POR FORMA DE ENVIO =====")
    print("Parametro formaEnvio:", valor)

    retorno = consultar_v2("expedicao.pesquisa.php", {
        "formaEnvio": valor,
        "dataInicial": "04/12/2026",
        "dataFinal": "04/12/2026",
        "incluirAgrupadas": "N",
        "pagina": 1
    })

    print("Campos:", list(retorno.keys()))
    print("Paginas:", retorno.get("numero_paginas"))

    if retorno.get("status") == "OK":
        mostrar_expedicao(retorno)
        break

