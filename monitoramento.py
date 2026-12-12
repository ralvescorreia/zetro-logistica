
import json
import time
import math
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Blueprint, session, redirect, render_template

monitoramento = Blueprint("monitoramento", __name__)

ARQUIVO = (
    Path(__file__).resolve().parent
    / "instance"
    / "monitor_snapshot.json"
)



def historico(periodo):
    import sqlite3
    from contextlib import closing

    banco = ARQUIVO.parent / "monitor_historico.db"

    agora = int(time.time())
    corte = agora - (604800 if periodo == "7d" else 86400)
    intervalo = 1800 if periodo == "7d" else 300

    try:
        with closing(sqlite3.connect(
            banco.resolve().as_uri() + "?mode=ro",
            uri=True, timeout=2
        )) as db:
            dados = db.execute("""
                SELECT MIN(horario),
                       MAX(cpu), MAX(ram),
                       MAX(swap), MAX(disco),
                       COUNT(*)
                FROM medicoes
                WHERE horario BETWEEN ? AND ?
                GROUP BY horario / ?
                ORDER BY MIN(horario)
            """, (corte, agora, intervalo)).fetchall()

    except sqlite3.Error:
        return [], 0

    if not dados:
        return [], 0

    inicio = dados[0][0]
    fim = dados[-1][0]
    duracao = max(fim - inicio, 1)

    graficos = []

    for col, nome, cor in [
        (1, "CPU", "#60a5fa"),
        (2, "RAM", "#4ade80"),
        (3, "Swap", "#c084fc"),
        (4, "Disco", "#fbbf24")
    ]:
        pontos = []

        for r in dados:
            x = 350 if inicio == fim else (
                50 + 600 * (r[0]-inicio)/duracao
            )

            pontos.append({
                "x": round(x, 2),
                "y": round(150-r[col]*1.3, 2),
                "valor": r[col],
                "hora": datetime.fromtimestamp(
                    r[0], ZoneInfo("America/Sao_Paulo")
                ).strftime("%d/%m %H:%M")
            })

        graficos.append({
            "nome": nome,
            "cor": cor,
            "pico": max(p["valor"] for p in pontos),
            "pontos": pontos,
            "linha": " ".join(
                f"{p['x']},{p['y']}" for p in pontos
            )
        })

    return graficos, sum(r[5] for r in dados)


@monitoramento.route("/monitoramento")
def painel():
    if "usuario" not in session:
        return redirect("/login")

    indicadores = []
    atualizado = "Indisponivel"
    situacao = "SEM DADOS"

    try:
        dados = json.loads(ARQUIVO.read_text())
        v = dados["indicadores"]
        instante = float(dados["atualizado"])
        idade = time.time() - instante

        regras = [
            ("CPU", "CPU", 85),
            ("RAM", "RAM utilizada", 85),
            ("SWAP", "Swap utilizada", 80),
            ("DISCO", "Disco utilizado", 85)
        ]

        for chave, nome, limite in regras:
            valor = float(v[chave])

            if not math.isfinite(valor) or not 0 <= valor <= 100:
                raise ValueError("Indicador invalido")

            indicadores.append({
                "nome": nome,
                "valor": valor,
                "limite": limite,
                "alerta": valor > limite
            })

        atualizado = datetime.fromtimestamp(
            instante, ZoneInfo("America/Sao_Paulo")
        ).strftime("%d/%m/%Y %H:%M:%S")

        if not 0 <= idade <= 180:
            situacao = "DADOS DESATUALIZADOS"
        elif v["ZETRO"] != 0:
            situacao = "SERVICO INATIVO"
        elif any(i["alerta"] for i in indicadores):
            situacao = "ATENCAO"
        else:
            situacao = "OPERACIONAL"

    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        indicadores = []
        situacao = "SEM DADOS"


    from flask import request

    periodo = request.args.get("periodo", "24h")

    if periodo not in ("24h", "7d"):
        periodo = "24h"

    graficos, total_medicoes = historico(periodo)

    return render_template(
        "monitoramento.html",
        indicadores=indicadores,
        atualizado=atualizado,
        situacao=situacao,
        periodo=periodo,
        graficos=graficos,
        total_medicoes=total_medicoes
    )
