import sqlite3
import time
from pathlib import Path
from contextlib import closing
from tiny_client import consultar

DB = Path(__file__).resolve().parent / "instance/zetro.db"

STATUS = {
    0: "Aberto",
    1: "Faturado",
    2: "Cancelado",
    3: "Aprovado",
    4: "Preparando envio",
    5: "Enviado",
    6: "Entregue",
    7: "Pronto para envio",
    8: "Dados incompletos",
    9: "Nao entregue",
    10: "Em devolucao"
}

def conectar():
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def criar_tabelas():
    with closing(conectar()) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS pedidos (
            id INTEGER PRIMARY KEY,
            numero TEXT,
            marketplace TEXT,
            situacao INTEGER,
            data_pedido TEXT,
            data_envio TEXT,
            prazo_despacho TEXT,
            nota_fiscal TEXT,
            rastreamento TEXT,
            destino TEXT DEFAULT 'Revisao',
            status_logistico TEXT DEFAULT 'Nao validado',
            atualizado_em TEXT
        );

        CREATE TABLE IF NOT EXISTS itens_pedido (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pedido_id INTEGER NOT NULL,
            produto_id INTEGER,
            sku TEXT,
            descricao TEXT,
            quantidade REAL,
            FOREIGN KEY(pedido_id) REFERENCES pedidos(id)
        );
        """)

def salvar_pedido(p):
    ecommerce = p.get("ecommerce") or {}
    transportador = p.get("transportador") or {}
    nf = p.get("notaFiscal") or {}

    marketplace = (
        ecommerce.get("nome")
        or ecommerce.get("nomeEcommerce")
        or ecommerce.get("plataforma")
        or "Nao identificado"
    )

    nota = p.get("idNotaFiscal") or nf.get("id")

    with closing(conectar()) as conn, conn:
        conn.execute("""
            INSERT INTO pedidos (
                id, numero, marketplace, situacao,
                data_pedido, data_envio, prazo_despacho,
                nota_fiscal, rastreamento, atualizado_em
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(id) DO UPDATE SET
                numero=excluded.numero,
                marketplace=excluded.marketplace,
                situacao=excluded.situacao,
                data_pedido=excluded.data_pedido,
                data_envio=excluded.data_envio,
                prazo_despacho=excluded.prazo_despacho,
                nota_fiscal=excluded.nota_fiscal,
                rastreamento=excluded.rastreamento,
                atualizado_em=datetime('now')
        """, (
            p["id"],
            p.get("numeroPedido") or p.get("numero"),
            marketplace,
            p.get("situacao"),
            p.get("data"),
            p.get("dataEnvio"),
            p.get("dataLimiteDespacho"),
            nota,
            transportador.get("codigoRastreamento")
        ))

        conn.execute(
            "DELETE FROM itens_pedido WHERE pedido_id=?",
            (p["id"],)
        )

        for item in p.get("itens") or []:
            produto = item.get("produto") or {}

            conn.execute("""
                INSERT INTO itens_pedido (
                    pedido_id, produto_id, sku,
                    descricao, quantidade
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                p["id"],
                produto.get("id"),
                produto.get("sku") or produto.get("codigo"),
                produto.get("descricao") or produto.get("nome"),
                item.get("quantidade")
            ))

def sincronizar(limite=10):
    criar_tabelas()

    dados = consultar("/pedidos", {
        "limit": limite,
        "offset": 0,
        "orderBy": "desc"
    })

    total = 0

    for resumo in dados.get("itens", []):
        pedido = consultar(
            "/pedidos/" + str(resumo["id"])
        )

        salvar_pedido(pedido)
        total += 1

        print("Pedido importado:", pedido["id"])
        time.sleep(1)

    print("Total sincronizado:", total)

def listar_pedidos(pagina=1, por_pagina=25):
    with closing(conectar()) as conn:
        linhas = conn.execute("""
            SELECT p.*,
                (SELECT GROUP_CONCAT(i.sku, ' / ')
                 FROM itens_pedido i
                 WHERE i.pedido_id = p.id) AS skus
            FROM pedidos p
            ORDER BY date(p.data_pedido) DESC, p.id DESC
            LIMIT ? OFFSET ?
        """, (
            por_pagina,
            (pagina - 1) * por_pagina
        )).fetchall()

    return [
        dict(p, status_nome=STATUS.get(
            p["situacao"], "Desconhecido"
        ))
        for p in linhas
    ]

if __name__ == "__main__":
    sincronizar(10)
