from contextlib import closing
from pedidos import conectar
from tiny_client import consultar


def inicializar_nf():
    with closing(conectar()) as conn, conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS nf_importacoes (
            pedido_id INTEGER PRIMARY KEY,
            nota_id TEXT,
            estado TEXT,
            atualizado_em TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS itens_nf (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pedido_id INTEGER NOT NULL,
            nota_id TEXT NOT NULL,
            item_nf_id INTEGER NOT NULL,
            produto_id INTEGER,
            sku TEXT,
            descricao TEXT,
            quantidade REAL,
            UNIQUE(pedido_id, item_nf_id)
        );

        CREATE INDEX IF NOT EXISTS idx_itens_nf_pedido
        ON itens_nf(pedido_id);

        CREATE VIEW IF NOT EXISTS itens_fiscais AS
        SELECT i.*
        FROM itens_nf i
        JOIN pedidos p ON p.id = i.pedido_id
        JOIN nf_importacoes n ON n.pedido_id = i.pedido_id
        WHERE n.estado = 'OK'
          AND n.nota_id = i.nota_id
          AND i.nota_id = CAST(p.nota_fiscal AS TEXT);
        """)


def registrar_estado(pedido_id, nota_id, estado):
    with closing(conectar()) as conn, conn:
        conn.execute("""
            INSERT INTO nf_importacoes
                (pedido_id, nota_id, estado)
            VALUES (?, ?, ?)
            ON CONFLICT(pedido_id) DO UPDATE SET
                nota_id=excluded.nota_id,
                estado=excluded.estado,
                atualizado_em=CURRENT_TIMESTAMP
        """, (pedido_id, nota_id, estado))


def importar_nf(pedido, consulta=consultar):
    pedido_id = pedido["id"]

    with closing(conectar()) as conn:
        registro = conn.execute("""
            SELECT nota_fiscal FROM pedidos WHERE id=?
        """, (pedido_id,)).fetchone()

    nota_id = registro["nota_fiscal"]

    if not nota_id:
        registrar_estado(pedido_id, None, "Sem NF")
        return False

    nota_id = str(nota_id)

    registrar_estado(pedido_id, nota_id, "Consultando")

    try:
        nf = consulta("/notas/" + nota_id)
        itens = nf.get("itens") or []

        if not itens:
            raise ValueError("NF sem itens")

        with closing(conectar()) as conn, conn:
            conn.execute("""
                DELETE FROM itens_nf WHERE pedido_id=?
            """, (pedido_id,))

            for item in itens:
                conn.execute("""
                    INSERT INTO itens_nf (
                        pedido_id, nota_id, item_nf_id,
                        produto_id, sku, descricao, quantidade
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    pedido_id,
                    nota_id,
                    item["idItem"],
                    item.get("idProduto"),
                    item.get("codigo"),
                    item.get("descricao"),
                    item["quantidade"]
                ))

            conn.execute("""
                UPDATE nf_importacoes
                SET estado='OK',
                    atualizado_em=CURRENT_TIMESTAMP
                WHERE pedido_id=?
            """, (pedido_id,))

        return True

    except Exception:
        registrar_estado(pedido_id, nota_id, "Erro")
        raise
