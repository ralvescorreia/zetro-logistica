from tiny_client import consultar
from pedidos import conectar
from contextlib import closing
import time

numero = input("Numero do pedido no Tiny: ").strip()

with closing(conectar()) as conn:
    registros = conn.execute("""
        SELECT id, numero, marketplace,
               nota_fiscal, status_logistico
        FROM pedidos
        WHERE numero = ?
    """, (numero,)).fetchall()

if len(registros) != 1:
    raise SystemExit("Pedido inexistente ou ambiguo")

pedido = dict(registros[0])

if not pedido["nota_fiscal"]:
    raise SystemExit("Pedido sem nota fiscal")

id_pedido = int(pedido["id"])
id_nf = int(pedido["nota_fiscal"])

if id_nf <= 0:
    raise SystemExit("ID da NF invalido")

print("\n===== PEDIDO =====")
print(pedido)

nf = consultar("/notas/" + str(id_nf))

print("\n===== NOTA FISCAL =====")
print("Situacao:", nf.get("situacao"))
print("Tipo:", nf.get("tipo"))
print("Quantidade de itens:", len(nf.get("itens") or []))

for campo, valor in [
    ("idNota", id_nf),
    ("idPedido", id_pedido)
]:
    time.sleep(3)

    resultado = consultar("/expedicao", {
        campo: valor,
        "limit": 100,
        "offset": 0
    })

    grupos = resultado["itens"]

    print("\n===== AGRUPAMENTOS POR", campo, "=====")
    print("Encontrados:", len(grupos))

    for grupo in grupos:
        print({
            "id": grupo.get("id"),
            "identificacao": grupo.get("identificacao"),
            "objetos": grupo.get("quantidadeObjetos"),
            "formaEnvio": grupo.get("formaEnvio")
        })

print("\nDiagnostico concluido.")
print("Nenhuma expedicao foi criada ou alterada.")
