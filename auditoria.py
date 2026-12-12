import json
from pathlib import Path

from flask import (
    Blueprint, session, redirect,
    render_template, send_from_directory
)

auditoria = Blueprint("auditoria", __name__)

BASE = Path(__file__).resolve().parent
PASTA = BASE / "instance" / "auditoria_shopmix"



def registros_operacionais():
    import sqlite3
    from contextlib import closing

    consultas = {
        "Tarefas e sincronizacoes": """
            SELECT finalizado_em AS horario,
                   'Job ' || id AS referencia,
                   status AS situacao,
                   tipo || ' | ' || COALESCE(mensagem,'') AS detalhe
            FROM jobs
            ORDER BY id DESC LIMIT 50
        """,
        "Historico logistico": """
            SELECT criado_em AS horario,
                   'Pedido ID ' || pedido_id AS referencia,
                   status_novo AS situacao,
                   status_anterior || ' -> ' ||
                   status_novo || ' | ' || origem AS detalhe
            FROM historico_logistico
            ORDER BY criado_em DESC LIMIT 50
        """,
        "Expedicoes": """
            SELECT j.finalizado_em AS horario,
                   'Pedido ' || e.numero ||
                   ' | NF ID ' || e.nota_id AS referencia,
                   e.estado AS situacao,
                   e.destino AS detalhe
            FROM exp_itens e
            LEFT JOIN jobs j ON j.id=e.job_id
            ORDER BY e.job_id DESC LIMIT 50
        """,
        "Lotes de expedicao": """
            SELECT criado_em AS horario,
                   'Lote ' || id AS referencia,
                   estado AS situacao,
                   destino || ' | ' || forma AS detalhe
            FROM exp_lotes
            ORDER BY id DESC LIMIT 50
        """,
        "Importacoes fiscais": """
            SELECT atualizado_em AS horario,
                   'NF ID ' || nota_id AS referencia,
                   estado AS situacao,
                   'Pedido ID ' || pedido_id AS detalhe
            FROM nf_importacoes
            ORDER BY atualizado_em DESC LIMIT 50
        """,
        "Notificacoes Telegram": """
            SELECT tentativa_em AS horario,
                   'Job ' || job_id AS referencia,
                   'Tentativa registrada' AS situacao,
                   'Entrega nao confirmada neste registro' AS detalhe
            FROM job_alertas
            ORDER BY tentativa_em DESC LIMIT 50
        """
    }

    grupos = {}

    def consultar(banco, sql):
        with closing(sqlite3.connect(
            banco.resolve().as_uri() + "?mode=ro",
            uri=True, timeout=5
        )) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(sql)]

    banco = BASE / "instance" / "zetro.db"

    for nome, sql in consultas.items():
        try:
            grupos[nome] = {
                "registros": consultar(banco, sql)
            }
        except sqlite3.Error as erro:
            grupos[nome] = {
                "registros": [],
                "erro": type(erro).__name__
            }

    baixas = BASE / "instance" / "baixas_shopmix_homologacao.db"

    grupos["Baixas de estoque Shop Mix"] = {"registros": []}

    if baixas.exists():
        try:
            grupos["Baixas de estoque Shop Mix"] = {
                "registros": consultar(baixas, """
                    SELECT atualizado AS horario,
                           'NF ID ' || nf AS referencia,
                           estado AS situacao,
                           'Homologacao Shop Mix' AS detalhe
                    FROM baixas
                    ORDER BY atualizado DESC LIMIT 50
                """)
            }
        except sqlite3.Error as erro:
            grupos["Baixas de estoque Shop Mix"]["erro"] = (
                type(erro).__name__
            )

    return grupos


@auditoria.route("/auditoria")
def painel():

    if "usuario" not in session:
        return redirect("/login")

    execucoes = []

    if PASTA.exists():
        arquivos = sorted(
            PASTA.glob("*/log.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True
        )

        for arquivo in arquivos[:20]:
            try:
                execucoes.append(
                    json.loads(arquivo.read_text())
                )
            except (OSError, ValueError):
                continue

    return render_template(
        "auditoria.html",
        execucoes=execucoes,
        registros=registros_operacionais()
    )


@auditoria.route(
    "/auditoria/imagem/<uuid:codigo>/<int:etapa>.png"
)
def imagem(codigo, etapa):

    if "usuario" not in session:
        return redirect("/login")

    resposta = send_from_directory(
        PASTA / str(codigo),
        f"{etapa}.png"
    )

    resposta.headers["Cache-Control"] = "no-store"

    return resposta
