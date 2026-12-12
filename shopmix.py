from contextlib import closing
from pedidos import conectar


def inicializar():
    with closing(conectar()) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vinculos_shopmix (
                sku_tiny TEXT PRIMARY KEY,
                sku_shopmix TEXT NOT NULL,
                atualizado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)


def listar_vinculos():
    with closing(conectar()) as conn:
        return {
            linha["sku_tiny"]: linha["sku_shopmix"]
            for linha in conn.execute("""
                SELECT sku_tiny, sku_shopmix
                FROM vinculos_shopmix
            """)
        }


def salvar_vinculo(sku_tiny, sku_shopmix):
    sku_tiny = sku_tiny.strip()
    sku_shopmix = sku_shopmix.strip()

    with closing(conectar()) as conn, conn:

        existe = conn.execute("""
            SELECT 1 FROM itens_fiscais
            WHERE TRIM(sku) = ?
            LIMIT 1
        """, (sku_tiny,)).fetchone()

        if not existe:
            raise ValueError("SKU fiscal inexistente")

        if not sku_shopmix:
            conn.execute("""
                DELETE FROM vinculos_shopmix
                WHERE sku_tiny = ?
            """, (sku_tiny,))
            return

        conn.execute("""
            INSERT INTO vinculos_shopmix (
                sku_tiny, sku_shopmix
            )
            VALUES (?, ?)
            ON CONFLICT(sku_tiny) DO UPDATE SET
                sku_shopmix=excluded.sku_shopmix,
                atualizado_em=CURRENT_TIMESTAMP
        """, (sku_tiny, sku_shopmix))
