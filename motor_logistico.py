import argparse
import json
import sqlite3
import hashlib
import time

from decimal import Decimal
from pathlib import Path
from collections import defaultdict
from estoque_shopmix import validar_estoque
from telegram_zetro import avisar

PASTA = Path("instance")

config = json.loads(
    (PASTA / "politica_shopmix.json").read_text()
)

catalogo = json.loads(
    (PASTA / "produtos_autorizados.json").read_text()
)

autorizados = {
    str(p["produto_id"]): p
    for p in catalogo["produtos"]
}

if len(autorizados) != 59 or catalogo["pendentes"]:
    raise RuntimeError("Catalogo exige conferencia")

if config["producao_habilitada"]:
    raise RuntimeError("Este programa e somente para simulacao")


def conectar():
    conn = sqlite3.connect(
        "file:instance/zetro.db?mode=ro",
        uri=True
    )
    conn.row_factory = sqlite3.Row
    return conn


def decidir(numero):

    with conectar() as conn:

        pedidos = conn.execute("""
            SELECT id, numero, marketplace, nota_fiscal
            FROM pedidos
            WHERE numero = ?
        """, (numero,)).fetchall()

        if len(pedidos) != 1:
            raise RuntimeError("Pedido ausente ou ambiguo")

        pedido = pedidos[0]

        if not pedido["nota_fiscal"]:
            return "BLOQUEADO", ["Pedido sem nota fiscal"]

        itens = conn.execute("""
            SELECT produto_id, sku, descricao, quantidade
            FROM itens_fiscais
            WHERE pedido_id = ?
        """, (pedido["id"],)).fetchall()

        vinculos = dict(conn.execute("""
            SELECT sku_tiny, sku_shopmix
            FROM vinculos_shopmix
        """).fetchall())

    if not itens:
        return "BLOQUEADO", ["Itens fiscais nao encontrados"]

    quantidades = defaultdict(Decimal)
    motivos = []

    for item in itens:

        if not item["produto_id"]:
            raise RuntimeError("Item sem ID fiscal")

        pid = str(item["produto_id"])
        qtd = Decimal(str(item["quantidade"]))

        if not qtd.is_finite() or qtd <= 0:
            raise RuntimeError("Quantidade invalida")

        quantidades[pid] += qtd

        if pid not in autorizados:
            motivos.append(
                "Produto nao autorizado: "
                + str(item["descricao"])
            )

    if motivos:
        return "MANUAL", motivos

    canal = str(pedido["marketplace"]).lower()

    if "shopee" in canal or "shoppe" in canal:
        return "MANUAL", ["Etiqueta Shopee ainda nao validada"]

    if not any(c in canal for c in (
        "shein", "kwai", "temu", "tiktok", "tik tok"
    )):
        return "BLOQUEADO", ["Marketplace nao reconhecido"]

    insuficientes = []
    sem_vinculo = []

    for pid, qtd in quantidades.items():

        produto = autorizados[pid]

        time.sleep(3)

        estoque = validar_estoque(int(pid), qtd)

        saldo = estoque["saldo_fisico"]

        print(
            produto["sku_tiny"],
            "| Estoque fisico:", saldo,
            "| Pedido:", qtd
        )

        if not estoque["autorizado"]:
            insuficientes.append(
                f"{produto['descricao']}\n"
                f"Estoque fisico: {saldo}\n"
                f"Quantidade pedida: {qtd}"
            )

        if not vinculos.get(produto["sku_tiny"]):
            sem_vinculo.append(
                produto["sku_tiny"]
                + " sem vinculo Shop Mix"
            )

    if insuficientes:
        return "MANUAL", insuficientes

    if sem_vinculo:
        return "PENDENTE", sem_vinculo

    return "CANDIDATO SHOP MIX", [
        "Produtos autorizados e estoque fisico suficiente"
    ]


def notificar(numero, destino, motivos):

    texto = (
        "ZETRO | SIMULACAO\n\n"
        f"Pedido: {numero}\n"
        f"Destino previsto: {destino}\n\n"
        + "\n".join(motivos)
        + "\n\nNenhuma compra realizada."
    )

    chave = hashlib.sha256(
        texto.encode()
    ).hexdigest()

    with sqlite3.connect(
        PASTA / "alertas_logisticos.db"
    ) as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS alertas (
                chave TEXT PRIMARY KEY,
                estado TEXT,
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor = conn.execute("""
            INSERT OR IGNORE INTO alertas
            (chave, estado)
            VALUES (?, 'ENVIANDO')
        """, (chave,))

        if cursor.rowcount == 0:
            print("Alerta ja registrado. Verifique seu estado.")
            return

        conn.commit()

        try:
            avisar(texto)

            conn.execute("""
                UPDATE alertas
                SET estado = 'ENVIADO'
                WHERE chave = ?
            """, (chave,))

            print("Telegram enviado")

        except Exception:
            conn.execute("""
                UPDATE alertas
                SET estado = 'INCERTO'
                WHERE chave = ?
            """, (chave,))

            print("FALHA NO TELEGRAM. Conferencia necessaria.")


parser = argparse.ArgumentParser()

parser.add_argument("pedidos", nargs="+")
parser.add_argument("--avisar", action="store_true")

args = parser.parse_args()

for numero in dict.fromkeys(args.pedidos):

    print("\n========== PEDIDO", numero, "==========")

    try:
        destino, motivos = decidir(numero)

    except Exception as erro:
        destino = "BLOQUEADO"
        motivos = [
            "Falha na analise: " + type(erro).__name__
        ]

    print("Destino previsto:", destino)

    for motivo in motivos:
        print(motivo)

    if args.avisar and destino != "CANDIDATO SHOP MIX":
        notificar(numero, destino, motivos)

print("\nSIMULACAO CONCLUIDA. Nenhuma compra realizada.")
