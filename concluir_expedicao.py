import requests
from tiny_client import consultar, obter_token, API

ID_GRUPO = 742464619
ID_EXPEDICAO = 743209737
ID_NF = 759927102

# Conferir o agrupamento antes de concluir

grupo = consultar(f"/expedicao/{ID_GRUPO}")
objetos = grupo.get("expedicoes") or []

if len(objetos) != 1:
    raise SystemExit("Quantidade de objetos inesperada")

objeto = objetos[0]

if (
    str(objeto.get("id")) != str(ID_EXPEDICAO)
    or str(objeto.get("idObjeto")) != str(ID_NF)
):
    raise SystemExit("Objeto de expedicao incorreto")

nf = consultar(f"/notas/{ID_NF}")

if str(nf.get("situacao")) != "6":
    raise SystemExit("NF nao autorizada")

print("Agrupamento:", ID_GRUPO)
print("Situacao atual:", objeto.get("situacao"))

if str(objeto.get("situacao")) != "1":
    raise SystemExit("Situacao alterada. Confira no Tiny")

if input("Confirma concluir expedicao? Digite SIM: ") != "SIM":
    raise SystemExit("Cancelado")

try:
    resposta = requests.post(
        API + f"/expedicao/{ID_GRUPO}/concluir",
        headers={
            "Authorization": "Bearer " + obter_token()
        },
        timeout=90,
        allow_redirects=False
    )
except requests.RequestException:
    raise SystemExit(
        "Resultado incerto. Confira no Tiny antes de repetir."
    )

print("HTTP:", resposta.status_code)
print("Resposta:", resposta.text)

if not 200 <= resposta.status_code < 300:
    raise SystemExit("Falha na conclusao")

grupo = consultar(f"/expedicao/{ID_GRUPO}")

print("\n===== CONFERENCIA FINAL =====")
print("Agrupamento:", ID_GRUPO)
print("Situacao do grupo:", grupo.get("situacao"))

for objeto in grupo.get("expedicoes") or []:
    print("Expedicao:", objeto.get("id"))
    print("Situacao:", objeto.get("situacao"))

print("Solicitacao de conclusao aceita pela API")
