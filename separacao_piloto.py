import json
import time
import sqlite3
import argparse

from pathlib import Path
from decimal import Decimal
from collections import defaultdict, Counter
from datetime import datetime
from estoque_depositos import estoque_por_deposito

parser = argparse.ArgumentParser()
parser.add_argument("--teste-hoje", action="store_true")
args = parser.parse_args()

pasta = Path("instance")

config = json.loads(
    (pasta / "piloto_shopmix.json").read_text()
)

catalogo = json.loads(
    (pasta / "produtos_autorizados.json").read_text()
)

habilitados = set(config["produtos_habilitados"])

produtos = {
    str(p["produto_id"]): p
    for p in catalogo["produtos"]
    if p["sku_tiny"] in habilitados
}

if len(produtos) != len(habilitados):
    raise RuntimeError("Catalogo incompleto ou ambiguo")

corte = datetime.fromisoformat(
    config["data_corte"]
).date()

saldos = {}

print("Consultando estoque dos produtos habilitados...")

for pid, produto in produtos.items():

    saldos[pid] = estoque_por_deposito(int(pid))

    print(
        produto["sku_tiny"],
        "| Geral:", saldos[pid]["geral"],
        "| Shop Mix:", saldos[pid]["shopmix"],
        "| Reserva:", saldos[pid]["reserva"]
    )

    time.sleep(3)

conn = sqlite3.connect(
    "file:instance/zetro.db?mode=ro",
    uri=True
)

conn.row_factory = sqlite3.Row

pedidos = conn.execute("""
    SELECT id, numero, marketplace,
           data_pedido, situacao
    FROM pedidos
    WHERE status_logistico = 'Aguardando'
      AND nota_fiscal IS NOT NULL
      AND TRIM(CAST(nota_fiscal AS TEXT)) <> ''
    ORDER BY id
""").fetchall()

vinculos = dict(conn.execute("""
    SELECT sku_tiny, sku_shopmix
    FROM vinculos_shopmix
""").fetchall())

contagem = Counter()


def data_pedido(valor):

    texto = str(valor)

    try:
        return datetime.fromisoformat(texto).date()
    except ValueError:
        return datetime.strptime(
            texto[:10], "%d/%m/%Y"
        ).date()


def classificar(pedido):

    itens = conn.execute("""
        SELECT produto_id, quantidade
        FROM itens_fiscais
        WHERE pedido_id = ?
    """, (pedido["id"],)).fetchall()

    if not itens:
        return "PENDENCIA", "Sem itens fiscais"

    quantidades = defaultdict(Decimal)

    for item in itens:

        if not item["produto_id"]:
            return "PENDENCIA", "Produto sem ID"

        qtd = Decimal(str(item["quantidade"]))

        if not qtd.is_finite() or qtd <= 0:
            return "PENDENCIA", "Quantidade invalida"

        quantidades[str(item["produto_id"])] += qtd

    if not args.teste_hoje:
        if data_pedido(pedido["data_pedido"]) < corte:
            return "PROPRIA", "Anterior a data de corte"

    elegiveis = [
        pid for pid in quantidades
        if pid in produtos
    ]

    if not elegiveis:
        return "PROPRIA", "Fora dos cinco SKUs"

    if len(elegiveis) != len(quantidades):
        return "PENDENCIA", "Pedido com produtos mistos"

    for pid in quantidades:

        sku = produtos[pid]["sku_tiny"]

        if not vinculos.get(sku):
            return "PENDENCIA", "SKU sem vinculo"

    if all(
        saldos[pid]["shopmix"] >= qtd
        for pid, qtd in quantidades.items()
    ):

        # Consumo virtual, somente nesta simulacao.
        for pid, qtd in quantidades.items():
            saldos[pid]["shopmix"] -= qtd

        return "SHOP MIX", "Estoque suficiente em simulacao"

    if all(
        saldos[pid]["geral"] >= qtd
        for pid, qtd in quantidades.items()
    ):
        return "PROPRIA", "Shop Mix sem saldo suficiente"

    return (
        "PENDENCIA",
        "Conferir estoque e baixa anterior da NF"
    )


print("\n========== SEPARACAO LOGISTICA ==========\n")

for pedido in pedidos:

    try:
        destino, motivo = classificar(pedido)

    except Exception as erro:
        destino = "PENDENCIA"
        motivo = type(erro).__name__

    contagem[destino] += 1

    print(
        pedido["numero"],
        "|", pedido["marketplace"],
        "|", destino,
        "|", motivo
    )

conn.close()

print("\n========== RESUMO ==========")
print("Pedidos analisados:", len(pedidos))
print("Shop Mix:", contagem["SHOP MIX"])
print("Expedicao propria:", contagem["PROPRIA"])
print("Pendencias:", contagem["PENDENCIA"])
print("SIMULACAO - Nenhum envio autorizado")
