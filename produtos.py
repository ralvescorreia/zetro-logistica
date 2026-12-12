import sqlite3
from pathlib import Path
from contextlib import closing

DB = Path(__file__).resolve().parent / "instance/zetro.db"

DESTINOS = {
    "": "Sem regra",
    "Shop Mix": "Shop Mix",
    "Propria": "Expedicao propria",
    "Revisao": "Revisao manual"
}

def conectar():
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn

def inicializar():
    with closing(conectar()) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS regras_sku_nf (
                sku TEXT PRIMARY KEY,
                destino TEXT NOT NULL,
                atualizado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

def listar_produtos():
    with closing(conectar()) as conn:
        linhas = conn.execute("""
            SELECT
                TRIM(i.sku) AS sku,
                MAX(i.descricao) AS descricao,
                COUNT(DISTINCT i.pedido_id) AS pedidos,
                SUM(i.quantidade) AS quantidade,
                COUNT(DISTINCT i.produto_id) AS ids_produto,
                COALESCE(r.destino, '') AS destino
            FROM itens_fiscais i
            LEFT JOIN regras_sku_nf r ON r.sku = TRIM(i.sku)
            WHERE i.sku IS NOT NULL
              AND TRIM(i.sku) <> ''
            GROUP BY TRIM(i.sku), r.destino
            ORDER BY descricao, sku
        """).fetchall()

    return [dict(p) for p in linhas]

def salvar_regra(sku, destino):
    sku = sku.strip()

    if not sku or destino not in DESTINOS:
        raise ValueError("Regra invalida")

    with closing(conectar()) as conn, conn:
        existe = conn.execute("""
            SELECT 1 FROM itens_fiscais
            WHERE TRIM(sku) = ? LIMIT 1
        """, (sku,)).fetchone()

        if not existe:
            raise ValueError("SKU inexistente")

        if not destino:
            conn.execute(
                "DELETE FROM regras_sku_nf WHERE sku=?",
                (sku,)
            )
            return

        conn.execute("""
            INSERT INTO regras_sku_nf (sku, destino)
            VALUES (?, ?)
            ON CONFLICT(sku) DO UPDATE SET
                destino=excluded.destino,
                atualizado_em=CURRENT_TIMESTAMP
        """, (sku, destino))
