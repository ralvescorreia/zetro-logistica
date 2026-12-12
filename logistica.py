from contextlib import closing
from pedidos import conectar

STATUS_LOGISTICOS = {
    "A conferir": "A conferir",
    "Aguardando": "Aguardando expedição",
    "Processando": "Em processamento",
    "Expedido": "Expedição registrada",
    "Shop Mix": "Encaminhado à Shop Mix",
    "Postado": "Postagem confirmada",
    "Erro": "Erro"
}

TRANSICOES = {
    "A conferir": {"Aguardando", "Expedido", "Postado"},
    "Aguardando": {"A conferir", "Expedido", "Postado"},
    "Expedido": {"Postado"},
    "Shop Mix": {"Postado"},
    "Postado": set(),
    "Processando": set(),
    "Erro": {"A conferir"}
}


def inicializar():
    with closing(conectar()) as conn, conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS historico_logistico (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pedido_id INTEGER NOT NULL,
            status_anterior TEXT,
            status_novo TEXT NOT NULL,
            usuario TEXT NOT NULL,
            origem TEXT NOT NULL,
            criado_em TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(pedido_id) REFERENCES pedidos(id)
        );

        CREATE INDEX IF NOT EXISTS idx_historico_pedido
        ON historico_logistico(pedido_id);

        UPDATE pedidos
        SET status_logistico = 'A conferir'
        WHERE status_logistico IS NULL
           OR status_logistico = 'Nao validado';

        CREATE TRIGGER IF NOT EXISTS novo_pedido_logistico
        AFTER INSERT ON pedidos

        WHEN NEW.status_logistico IS NULL
          OR NEW.status_logistico = 'Nao validado'

        BEGIN

            UPDATE pedidos
            SET status_logistico = 'Aguardando'
            WHERE id = NEW.id;

        END;
        """)


def indicadores_logisticos():
    resultado = {
        status: 0 for status in STATUS_LOGISTICOS
    }

    with closing(conectar()) as conn:
        linhas = conn.execute("""
            SELECT status_logistico, COUNT(*) AS total
            FROM pedidos_operacionais
            GROUP BY status_logistico
        """).fetchall()

        for linha in linhas:
            resultado[linha["status_logistico"]] = linha["total"]

    return resultado


def alterar_status(ids, novo_status, usuario):

    if novo_status not in STATUS_LOGISTICOS:
        raise ValueError("Status invalido")

    ids = list(set(int(i) for i in ids))

    if not ids or len(ids) > 100:
        raise ValueError("Selecao invalida")

    with closing(conectar()) as conn, conn:

        conn.execute("BEGIN IMMEDIATE")

        marcadores = ",".join("?" for _ in ids)

        pedidos = conn.execute(
            "SELECT id, status_logistico "
            "FROM pedidos_operacionais "
            f"WHERE id IN ({marcadores})",
            ids
        ).fetchall()

        if len(pedidos) != len(ids):
            raise ValueError(
                "Existem pedidos fora do escopo operacional"
            )

        alterados = 0

        for pedido in pedidos:

            anterior = pedido["status_logistico"]

            if anterior == novo_status:
                continue

            if novo_status not in TRANSICOES.get(anterior, set()):
                raise ValueError(
                    f"Transicao nao permitida: "
                    f"{anterior} -> {novo_status}"
                )

            conn.execute("""
                UPDATE pedidos
                SET status_logistico = ?
                WHERE id = ?
            """, (novo_status, pedido["id"]))

            conn.execute("""
                INSERT INTO historico_logistico (
                    pedido_id,
                    status_anterior,
                    status_novo,
                    usuario,
                    origem
                )
                VALUES (?, ?, ?, ?, 'Manual')
            """, (
                pedido["id"],
                anterior,
                novo_status,
                usuario
            ))

            alterados += 1

    return alterados
