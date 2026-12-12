import time
import requests
from pathlib import Path

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from contextlib import closing
from pedidos import criar_tabelas, salvar_pedido, conectar
from tiny_client import consultar
from notas import inicializar_nf, importar_nf


def consulta_segura(endpoint, params=None):
    for tentativa in range(3):
        time.sleep(3)

        try:
            return consultar(endpoint, params)

        except requests.HTTPError as erro:
            if erro.response.status_code != 429:
                raise

            if tentativa == 2:
                raise

            print("Limite da API atingido", flush=True)
            time.sleep(65)


def nf_ja_importada(pedido_id):
    with closing(conectar()) as conn:
        registro = conn.execute("""
            SELECT 1 FROM itens_fiscais
            WHERE pedido_id = ?
            LIMIT 1
        """, (pedido_id,)).fetchone()

    return registro is not None


def pedido_existe(pedido_id):
    with closing(conectar()) as conn:
        return conn.execute("""
            SELECT 1 FROM pedidos WHERE id = ?
        """, (pedido_id,)).fetchone() is not None


def ignorar_incompleto(pedido_id):
    with closing(conectar()) as conn, conn:
        conn.execute("""
            UPDATE pedidos SET situacao = 8
            WHERE id = ?
        """, (pedido_id,))

        conn.execute("""
            UPDATE nf_importacoes
            SET estado = 'Fora do escopo'
            WHERE pedido_id = ?
        """, (pedido_id,))


def sincronizar_recentes(dias=3, incremental=False):
    criar_tabelas()
    inicializar_nf()

    hoje = datetime.now(
        ZoneInfo("America/Sao_Paulo")
    ).date()

    inicio = hoje - timedelta(days=dias-1)

    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    marco = Path(__file__).resolve().parent / "instance" / "ultima_sync_completa_producao.txt"
    filtro_atualizacao = {}

    if incremental:
        try:
            ultima = datetime.fromisoformat(marco.read_text().strip())
            intervalo = agora - ultima

            if ultima.date() == agora.date() and timedelta(0) <= intervalo < timedelta(minutes=30):
                filtro_atualizacao["dataAtualizacao"] = (
                    agora - timedelta(minutes=30)
                ).strftime("%Y-%m-%d %H:%M:%S")

        except (OSError, ValueError, TypeError):
            pass

        print("Sincronizacao:", filtro_atualizacao or "COMPLETA", flush=True)

    offset = 0
    limite = 50
    pedidos = {}

    print("Periodo:", inicio, "ate", hoje, flush=True)

    while True:
        dados = consulta_segura("/pedidos", {
            "dataInicial": inicio.isoformat(),
            "dataFinal": hoje.isoformat(),
            "limit": limite,
            "offset": offset,
            "orderBy": "asc",
            **filtro_atualizacao
        })

        itens = dados["itens"]

        if not itens:
            break

        anterior = len(pedidos)

        for item in itens:
            pedidos[item["id"]] = item

        if len(pedidos) == anterior:
            raise RuntimeError("Paginacao repetida")

        offset += len(itens)

        total = dados.get("paginacao", {}).get("total")

        if total is not None and offset >= int(total):
            break

        if total is None and len(itens) < limite:
            break

    processados = 0
    ignorados = 0
    novas_nf = 0
    reaproveitadas = 0
    erros_nf = 0

    print("Pedidos encontrados:", len(pedidos), flush=True)

    for pedido_id in sorted(pedidos, reverse=True):

        resumo = pedidos[pedido_id]

        if str(resumo.get("situacao")) == "8":
            ignorar_incompleto(pedido_id)
            ignorados += 1
            continue

        pedido = consulta_segura(
            "/pedidos/" + str(pedido_id)
        )

        if str(pedido.get("situacao")) == "8":
            ignorar_incompleto(pedido_id)
            ignorados += 1
            continue

        nf = pedido.get("notaFiscal") or {}

        nota_id = pedido.get("idNotaFiscal") or nf.get("id")

        if not nota_id or str(nota_id).strip() in ("", "0"):

            # Atualiza o historico se ja existir.
            # Nao importa novos pedidos sem NF.

            if pedido_existe(pedido_id):
                salvar_pedido(pedido)

            ignorados += 1
            continue

        salvar_pedido(pedido)

        try:
            if nf_ja_importada(pedido_id):
                reaproveitadas += 1

            elif importar_nf(pedido, consulta_segura):
                novas_nf += 1

        except Exception as erro:
            erros_nf += 1
            print("Falha NF:", pedido_id,
                  type(erro).__name__, flush=True)

        processados += 1

        print(
            "Processados:", processados,
            "| Ignorados:", ignorados,
            "| Novas NFs:", novas_nf,
            "| Reaproveitadas:", reaproveitadas,
            flush=True
        )

    print("\n===== RESULTADO =====")
    print("Pedidos sincronizados:", processados)
    print("Pedidos ignorados:", ignorados)
    print("Novas NFs:", novas_nf)
    print("NFs reaproveitadas:", reaproveitadas)
    print("Erros nas NFs:", erros_nf)

    if erros_nf:
        raise RuntimeError("Existem NFs nao importadas")

    if incremental and not filtro_atualizacao:
        temp = marco.with_suffix(".tmp")
        temp.write_text(agora.isoformat())
        temp.replace(marco)

    return processados
