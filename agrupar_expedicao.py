import requests
import json
from pathlib import Path
from getpass import getpass
from tiny_client import obter_token, consultar, API

ID_EXPEDICAO = 743209737
ID_NF = 759927102

registro = Path(f"instance/agrupamento_{ID_EXPEDICAO}.json")

if registro.exists():
    raise SystemExit("Tentativa anterior registrada. Confira antes de repetir.")

token_v2 = getpass("Token API V2: ").strip()

r = requests.post(
    "https://api.tiny.com.br/api2/expedicao.obter.php",
    data={
        "token": token_v2,
        "formato": "json",
        "idObjeto": ID_NF,
        "tipoObjeto": "notafiscal"
    },
    timeout=30
)

r.raise_for_status()
retorno = r.json()["retorno"]
expedicao = retorno.get("expedicao") or {}

if (
    retorno.get("status") != "OK"
    or str(expedicao.get("id")) != str(ID_EXPEDICAO)
    or str(expedicao.get("idObjeto")) != str(ID_NF)
    or str(expedicao.get("idAgrupamento")) != "0"
    or str(expedicao.get("situacao")) != "0"
):
    raise SystemExit("Expedicao indisponivel ou ja agrupada.")

print("Pedido: 19954")
print("Expedicao:", ID_EXPEDICAO)

if input("Confirma criar agrupamento? Digite SIM: ") != "SIM":
    raise SystemExit("Cancelado")

token = obter_token()

with registro.open("x") as arquivo:
    json.dump({"estado": "Tentativa iniciada"}, arquivo)

resposta = requests.post(
    API + "/expedicao",
    headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json"
    },
    json={
        "idsExpedicoes": [ID_EXPEDICAO]
    },
    timeout=60,
    allow_redirects=False
)

registro.write_text(json.dumps({
    "http": resposta.status_code,
    "resposta": resposta.text
}, indent=2))

print("HTTP:", resposta.status_code)
print(resposta.text)

if not resposta.ok:
    raise SystemExit("Falha na criacao")

grupo_id = resposta.json().get("id")

if not grupo_id:
    raise SystemExit("Agrupamento nao identificado")

grupo = consultar(f"/expedicao/{grupo_id}")
objetos = grupo.get("expedicoes") or []

print("\n===== AGRUPAMENTO =====")
print("ID:", grupo_id)
print("Forma de envio:", grupo.get("formaEnvio"))
print("Quantidade de objetos:", len(objetos))

for obj in objetos:
    print({
        "id": obj.get("id"),
        "idObjeto": obj.get("idObjeto"),
        "situacao": obj.get("situacao")
    })

if len(objetos) != 1 or str(objetos[0].get("id")) != str(ID_EXPEDICAO):
    raise SystemExit("Agrupamento exige conferencia")

print("Agrupamento validado com sucesso")
