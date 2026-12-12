import requests
import json
import time
from pathlib import Path
from tiny_client import consultar, obter_token, API

ID_PEDIDO = 759927097
ID_NF = 759927102

registro = Path(
    f"instance/teste_expedicao_{ID_NF}.json"
)

if registro.exists():
    raise SystemExit(
        "Ja existe uma tentativa registrada. "
        "Confira o resultado antes de repetir."
    )

pedido = consultar(f"/pedidos/{ID_PEDIDO}")

nf_vinculada = pedido.get("idNotaFiscal") or (
    pedido.get("notaFiscal") or {}
).get("id")

if str(nf_vinculada) != str(ID_NF):
    raise SystemExit("Vinculo da NF foi alterado")

if str(pedido.get("situacao")) not in ("1", "4", "5", "7"):
    raise SystemExit("Situacao comercial exige revisao")

time.sleep(3)

nf = consultar(f"/notas/{ID_NF}")

if str(nf.get("situacao")) != "6":
    raise SystemExit("NF nao autorizada")

if nf.get("tipo") != "S" or not nf.get("itens"):
    raise SystemExit("NF inadequada para expedicao")

for campo, valor in [
    ("idNota", ID_NF),
    ("idPedido", ID_PEDIDO)
]:
    time.sleep(3)

    grupos = consultar("/expedicao", {
        campo: valor,
        "limit": 100,
        "offset": 0
    })

    if grupos["itens"]:
        print("Agrupamentos existentes:",
              [g["id"] for g in grupos["itens"]])
        raise SystemExit("Expedicao ja existente")

print("Pedido: 19954")
print("NF:", ID_NF)

confirmacao = input(
    "Pedido ainda nao expedido? Digite SIM para criar: "
)

if confirmacao.strip() != "SIM":
    raise SystemExit("Operacao cancelada")

token = obter_token()

with registro.open("x") as arquivo:
    json.dump({
        "estado": "Tentativa iniciada",
        "pedido": ID_PEDIDO,
        "nota": ID_NF
    }, arquivo)

try:
    resposta = requests.post(
        API + "/expedicao",
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json"
        },
        json={
            "idsNotasFiscais": [ID_NF]
        },
        timeout=60,
        allow_redirects=False
    )
except requests.RequestException:
    raise SystemExit(
        "Resultado incerto. Consulte o Tiny antes de repetir."
    )

registro.write_text(json.dumps({
    "http": resposta.status_code,
    "resposta": resposta.text
}, ensure_ascii=False, indent=2))

print("\n===== CRIACAO DO AGRUPAMENTO =====")
print("HTTP:", resposta.status_code)

if not 200 <= resposta.status_code < 300:
    print(resposta.text)
    raise SystemExit("Falha na criacao")

dados = resposta.json()

id_grupo = dados.get("id")

print("ID do agrupamento:", id_grupo)
print("IDs das expedicoes:", dados.get("idsExpedicao"))

if not id_grupo:
    raise SystemExit("ID do agrupamento nao retornado")

time.sleep(3)

grupo = consultar("/expedicao/" + str(id_grupo))

expedicoes = grupo.get("expedicoes") or []

print("\n===== CONFERENCIA DO AGRUPAMENTO =====")
print("Identificacao:", grupo.get("identificacao"))
print("Forma de envio:", grupo.get("formaEnvio"))
print("Quantidade de objetos:", len(expedicoes))

for e in expedicoes:
    print({
        "id": e.get("id"),
        "situacao": e.get("situacao"),
        "tipoObjeto": e.get("tipoObjeto"),
        "idObjeto": e.get("idObjeto"),
        "idNotaFiscal": (e.get("notaFiscal") or {}).get("id")
    })

if not expedicoes:
    raise SystemExit("ATENCAO: Agrupamento vazio")

print("\nAgrupamento criado. Confira os objetos acima.")
print("Expedicao ainda nao concluida.")
