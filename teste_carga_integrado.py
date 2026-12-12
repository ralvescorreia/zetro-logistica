import json
import time
import hashlib
import tempfile
import requests
import fcntl
import threading

from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from tiny_client import obter_token, API
from expedicao import v3, baixar_resposta, salvar_arquivo
from credenciais_shopmix import obter_credenciais
from monitor_vps import coletar
import robo_fluxo_real as robo
import shopmix_formulario as formulario

dados = json.loads(
    Path("/tmp/zetro_carga_4d5demm0/manifesto.json").read_text()
)

assert len(dados) == 5

import sqlite3
import os

with sqlite3.connect(
    "file:instance/zetro.db?mode=ro", uri=True
) as db:
    for c in dados:
        registros = db.execute("""
            SELECT sku_shopmix
            FROM vinculos_shopmix
            WHERE sku_tiny = ?
        """, (c["sku"],)).fetchall()

        if len(registros) != 1 or not registros[0][0]:
            raise RuntimeError("Vinculo invalido")

        c["sku_shopmix"] = registros[0][0]

        print("SKU atualizado:", c["sku_shopmix"])

total = int(os.environ.get("TOTAL_TESTES", "1"))
assert 1 <= total <= 20

pasta = Path(tempfile.mkdtemp(prefix="zetro_integrado_"))
email, senha = obter_credenciais()

original = formulario.preparar_formulario
medicoes = []
resultados = []
parar = threading.Event()
confirmado = False
bloqueios = []

def monitorar():
    while not parar.is_set():
        try:
            medicoes.append(coletar())
        except Exception as erro:
            print("Monitor:", type(erro).__name__)
        parar.wait(1)

def formulario_seguro(pagina, pacote, registrar):
    global confirmado

    original(pagina, pacote, registrar)

    confirmado = True

def recuperar(c, destino):
    nf = v3("/notas/" + c["nf"])

    if str(nf.get("situacao")) != "6":
        raise RuntimeError("NF nao autorizada")

    if nf.get("tipo") != "S":
        raise RuntimeError("NF nao e de saida")

    time.sleep(3)

    endpoint = (
        f"/expedicao/{c['grupo']}"
        f"/expedicao/{c['expedicao']}/etiquetas"
    )

    nomes = []

    with requests.get(
        API + endpoint,
        headers={
            "Authorization": "Bearer " + obter_token()
        },
        stream=True,
        timeout=90,
        allow_redirects=False
    ) as r:

        r.raise_for_status()

        if r.status_code != 200:
            raise RuntimeError("HTTP inesperado")

        if "json" in r.headers.get("Content-Type", "").lower():

            urls = r.json().get("urls") or []

            if len(urls) != 1:
                raise RuntimeError("Quantidade de URLs inesperada")

            with baixar_resposta(urls[0]) as arquivo:
                nomes.append(
                    salvar_arquivo(arquivo, destino, 1)
                )
        else:
            nomes.append(
                salvar_arquivo(r, destino, 1)
            )

    pdf = destino / nomes[0]

    conteudo = pdf.read_bytes()

    if not conteudo.startswith(b"%PDF-"):
        raise RuntimeError("PDF invalido")

    return {
        "numero": str(c["pedido"]),
        "numero_nf": c["numero_nf"],
        "marketplace": c["marketplace"],
        "etiqueta": str(pdf),
        "bytes": len(conteudo),
        "sha256": hashlib.sha256(conteudo).hexdigest(),
        "produtos": [{
            "sku": c["sku"],
            "sku_shopmix": c["sku_shopmix"],
            "quantidade": 1
        }]
    }

robo.AUDITORIA.mkdir(mode=0o700, exist_ok=True)

with (robo.AUDITORIA / "robo.lock").open("a") as lock:

    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    monitor = threading.Thread(
        target=monitorar, daemon=True
    )

    inicio = time.monotonic()
    monitor.start()

    try:
        with patch.object(
            formulario,
            "preparar_formulario",
            formulario_seguro
        ):

            for i in range(total):

                c = dados[i % len(dados)]
                confirmado = False
                bloqueios.clear()

                destino = pasta / str(i + 1)
                destino.mkdir(mode=0o700)

                t = time.monotonic()

                print(
                    f"\n===== TESTE {i+1}/{total} =====",
                    flush=True
                )

                try:
                    pacote = recuperar(c, destino)

                    tempo_tiny = time.monotonic() - t
                    t_robo = time.monotonic()

                    robo.executar(
                        email,
                        senha,
                        "Teste " + str(i+1),
                        pacote
                    )

                    tempo_robo = time.monotonic() - t_robo

                    if not confirmado or bloqueios:
                        raise RuntimeError(
                            "Formulario nao concluido com seguranca"
                        )

                    resultado = {
                        "teste": i+1,
                        "nf": c["numero_nf"],
                        "tiny": round(tempo_tiny, 2),
                        "playwright": round(tempo_robo, 2),
                        "total": round(time.monotonic()-t, 2),
                        "status": "OK"
                    }

                    resultados.append(resultado)
                    print(resultado, flush=True)

                except Exception as erro:
                    resultados.append({
                        "teste": i+1,
                        "status": "Erro",
                        "erro": type(erro).__name__,
                        "bloqueios": list(bloqueios)
                    })

                    print("Teste interrompido:", erro)
                    break

    finally:
        parar.set()
        monitor.join()

        relatorio = {
            "tempo_total": round(time.monotonic()-inicio, 2),
            "resultados": resultados,
            "recursos": medicoes
        }

        arquivo = pasta / "relatorio.json"

        arquivo.write_text(
            json.dumps(relatorio, indent=2, default=str)
        )

        print("\n===== RESULTADO FINAL =====")

        for r in resultados:
            print(r)

        print("Tempo total:", relatorio["tempo_total"], "s")
        print("Relatorio:", arquivo)
