from contextlib import closing
from pedidos import conectar, STATUS

DESTINOS = ("Shop Mix", "Propria", "Revisao")


def inicializar():
    with closing(conectar()) as conn, conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS excecoes_pedido (
            pedido_id INTEGER PRIMARY KEY,
            destino TEXT NOT NULL
                CHECK(destino IN ('Shop Mix','Propria','Revisao')),
            atualizado_em TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(pedido_id) REFERENCES pedidos(id)
        );

        DROP VIEW IF EXISTS pedidos_classificados;

        CREATE VIEW pedidos_classificados AS

        WITH ambiguos AS (
            SELECT TRIM(sku) AS sku
            FROM itens_fiscais
            GROUP BY TRIM(sku)
            HAVING COUNT(DISTINCT produto_id) > 1
        ),

        resumo AS (
            SELECT
                i.pedido_id,
                COUNT(*) AS itens,
                SUM(CASE
                    WHEN TRIM(COALESCE(i.sku,'')) = ''
                    OR a.sku IS NOT NULL
                    OR COALESCE(r.destino,'') NOT IN
                        ('Shop Mix','Propria')
                    THEN 1 ELSE 0
                END) AS problemas,

                COUNT(DISTINCT r.destino) AS destinos,
                MIN(r.destino) AS destino_regra

            FROM itens_fiscais i
            LEFT JOIN regras_sku_nf r
                ON r.sku = TRIM(i.sku)
            LEFT JOIN ambiguos a
                ON a.sku = TRIM(i.sku)
            GROUP BY i.pedido_id
        ),

        sugestoes AS (
            SELECT p.*,

                CASE
                    WHEN r.itens IS NULL THEN 'Revisao'
                    WHEN r.problemas > 0 THEN 'Revisao'
                    WHEN r.destinos <> 1 THEN 'Revisao'
                    ELSE r.destino_regra
                END AS destino_sugerido,

                CASE
                    WHEN r.itens IS NULL
                        THEN CASE
                            WHEN p.nota_fiscal IS NULL
                            OR p.nota_fiscal = ''
                            THEN 'Sem NF vinculada'
                            ELSE 'Aguardando itens da NF'
                        END
                    WHEN r.problemas > 0
                        THEN 'SKU sem regra, ambiguo ou em revisao'
                    WHEN r.destinos <> 1
                        THEN 'Destinos diferentes'
                    ELSE 'Regra dos produtos'
                END AS motivo

            FROM pedidos p
            LEFT JOIN resumo r ON r.pedido_id = p.id
        )

        SELECT s.*,
            e.destino AS destino_manual,
            CASE
                WHEN s.motivo IN (
                    'Sem NF vinculada',
                    'Aguardando itens da NF'
                ) THEN 'Revisao'
                ELSE COALESCE(
                    e.destino, s.destino_sugerido
                )
            END
                AS destino_efetivo
        FROM sugestoes s
        LEFT JOIN excecoes_pedido e
            ON e.pedido_id = s.id;
        """)


def salvar_excecao(pedido_id, destino):
    if destino not in ("", *DESTINOS):
        raise ValueError("Destino invalido")

    with closing(conectar()) as conn, conn:
        existe = conn.execute(
            "SELECT 1 FROM pedidos WHERE id=?",
            (pedido_id,)
        ).fetchone()

        if not existe:
            raise ValueError("Pedido inexistente")

        if not destino:
            conn.execute("""
                DELETE FROM excecoes_pedido
                WHERE pedido_id=?
            """, (pedido_id,))
        else:
            conn.execute("""
                INSERT INTO excecoes_pedido
                    (pedido_id, destino)
                VALUES (?, ?)
                ON CONFLICT(pedido_id) DO UPDATE SET
                    destino=excluded.destino,
                    atualizado_em=CURRENT_TIMESTAMP
            """, (pedido_id, destino))


def filtros(canal="", destino="", busca="",
            logistica_status=""):
    condicoes = []
    parametros = []

    if canal:
        condicoes.append("p.marketplace = ?")
        parametros.append(canal)

    if destino in DESTINOS:
        condicoes.append("p.destino_efetivo = ?")
        parametros.append(destino)

    if busca:
        condicoes.append("""
            (
                instr(lower(COALESCE(p.numero,'')), lower(?)) > 0
                OR CAST(p.id AS TEXT) = ?
                OR EXISTS (
                    SELECT 1 FROM itens_fiscais i
                    WHERE i.pedido_id = p.id
                    AND instr(lower(COALESCE(i.sku,'')),
                              lower(?)) > 0
                )
            )
        """)
        parametros.extend([busca, busca, busca])

    if logistica_status:
        condicoes.append("p.status_logistico = ?")
        parametros.append(logistica_status)

    where = (
        " WHERE " + " AND ".join(condicoes)
        if condicoes else ""
    )

    return where, parametros


def contar_classificados(canal="", destino="", busca="",
                           logistica_status=""):
    where, params = filtros(canal, destino, busca, logistica_status)

    with closing(conectar()) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM pedidos_operacionais p"
            + where, params
        ).fetchone()[0]


def listar_classificados(pagina=1, por_pagina=25,
                        canal="", destino="", busca="", logistica_status=""):

    where, params = filtros(canal, destino, busca, logistica_status)

    with closing(conectar()) as conn:
        linhas = conn.execute("""
            SELECT p.*,
                (
                    SELECT GROUP_CONCAT(i.sku, ' / ')
                    FROM itens_fiscais i
                    WHERE i.pedido_id = p.id
                ) AS skus
            FROM pedidos_operacionais p
        """ + where + """
            ORDER BY date(p.data_pedido) DESC, p.id DESC
            LIMIT ? OFFSET ?
        """, params + [
            por_pagina,
            (pagina - 1) * por_pagina
        ]).fetchall()

    resultado = []

    with closing(conectar()) as conn:
        for p in linhas:
            pedido = dict(p)

            pedido["status_nome"] = STATUS.get(
                p["situacao"], "Desconhecido"
            )

            itens = conn.execute("""
                SELECT sku, descricao,
                       SUM(quantidade) AS quantidade
                FROM itens_fiscais
                WHERE pedido_id = ?
                GROUP BY produto_id, sku, descricao
                ORDER BY MIN(id)
            """, (p["id"],)).fetchall()

            pedido["itens"] = [dict(i) for i in itens]
            resultado.append(pedido)

    return resultado
