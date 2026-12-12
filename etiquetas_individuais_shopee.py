import json
import time
import requests
import tempfile
import hashlib
import os

from pathlib import Path
from contextlib import closing
from pedidos import conectar
from tiny_client import obter_token, API


def inicializar():
    with closing(conectar()) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS etiquetas_nf (
                expedicao_id INTEGER PRIMARY KEY,
                pedido_id INTEGER NOT NULL,
                nota_id TEXT NOT NULL,
                numero_nf TEXT NOT NULL,
                lote_id INTEGER NOT NULL,
                arquivos TEXT NOT NULL,
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)


VERSAO_CONVERSAO = 1


def _shopee(lote):
    forma = str(lote["forma"] or "").casefold()
    return "shopee" in forma or "shoppe" in forma


def _caminho(pasta, nome):
    if not isinstance(nome, str) or Path(nome).name != nome or nome in ("", ".", ".."):
        raise RuntimeError("Nome de etiqueta invalido")
    arquivo = pasta / nome
    if arquivo.is_symlink() or arquivo.resolve().parent != pasta.resolve():
        raise RuntimeError("Caminho de etiqueta invalido")
    return arquivo


def _sha256(arquivo):
    with arquivo.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _salvar_json(arquivo, dados):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=arquivo.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(dados, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(arquivo)
    finally:
        temp.unlink(missing_ok=True)


def _registrar_individual(lote, item, numero_nf, nomes):
    with closing(conectar()) as conn, conn:
        conn.execute("""
            INSERT INTO etiquetas_nf (
                expedicao_id, pedido_id, nota_id, numero_nf, lote_id, arquivos
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(expedicao_id) DO UPDATE SET
                nota_id=excluded.nota_id,
                numero_nf=excluded.numero_nf,
                lote_id=excluded.lote_id,
                arquivos=excluded.arquivos
        """, (item["expedicao_id"], item["pedido_id"], str(item["nota_id"]),
              numero_nf, lote["id"], json.dumps(nomes)))


def _avisar_falha(lote, item, numero_nf, motivo):
    # Sem dados de clientes, URLs, tokens ou conteudo da etiqueta.
    chave = (int(lote["id"]), int(item["expedicao_id"]), str(item["nota_id"]), motivo)
    try:
        with closing(conectar()) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS alertas_conversao_shopee (
                    lote_id INTEGER, expedicao_id INTEGER, nota_id TEXT,
                    motivo TEXT, estado TEXT NOT NULL,
                    PRIMARY KEY(lote_id, expedicao_id, nota_id, motivo)
                )
            """)
            c = conn.execute("""
                INSERT OR IGNORE INTO alertas_conversao_shopee
                VALUES (?, ?, ?, ?, 'ENVIANDO')
            """, chave)
            if c.rowcount == 0:
                print("Alerta de conversao ja registrado; conferir estado", flush=True)
                return
        try:
            from telegram_zetro import avisar
            avisar(
                "ZETRO | FALHA NA ETIQUETA SHOPEE\n"
                f"Pedido: {item['numero']}\nNF: {numero_nf}\n"
                f"Lote: {lote['id']}\nMotivo: {motivo}\n"
                "PDF nao liberado. Conferir o painel. Nao repetir a expedicao."
            )
            estado_alerta = "ENVIADO"
        except Exception:
            estado_alerta = "INCERTO"
        with closing(conectar()) as conn, conn:
            conn.execute("""
                UPDATE alertas_conversao_shopee SET estado=?
                WHERE lote_id=? AND expedicao_id=? AND nota_id=? AND motivo=?
            """, (estado_alerta, *chave))
        print("Alerta Telegram:", estado_alerta, flush=True)
    except Exception as e:
        print("Falha ao registrar alerta Telegram:", type(e).__name__, flush=True)


def _converter_shopee(lote, item, pasta, numero_nf, nomes):
    from expedicao import Bloqueio

    try:
        if not isinstance(nomes, list) or not nomes or len(set(nomes)) != len(nomes):
            raise RuntimeError("Lista de etiquetas invalida")
        caminhos = [_caminho(pasta, n) for n in nomes]
        zips = [p for p in caminhos if p.suffix.lower() == ".zip"]
        if len(zips) != 1:
            raise RuntimeError("Shopee exige um ZIP individual")
        original = zips[0]
        if not original.is_file() or original.stat().st_size <= 0:
            raise RuntimeError("ZIP original ausente")
        destino = _caminho(pasta, original.stem + "_shopee.pdf")
        comprovante = _caminho(pasta, original.stem + "_shopee.validacao.json")
        if any(p not in (original, destino) for p in caminhos):
            raise RuntimeError("Arquivos adicionais exigem conferencia")

        # Antes de converter, manter apenas o ZIP no registro individual.
        # Assim, uma falha nunca publica um PDF antigo como validado.
        _registrar_individual(lote, item, numero_nf, [original.name])
        origem_hash = _sha256(original)
        identidade = {
            "versao": VERSAO_CONVERSAO,
            "expedicao_id": int(item["expedicao_id"]),
            "nota_id": str(item["nota_id"]),
            "zip_sha256": origem_hash
        }
        cache_ok = False
        if comprovante.is_file() and destino.is_file():
            try:
                prova = json.loads(comprovante.read_text(encoding="utf-8"))
                cache_ok = (
                    all(prova.get(k) == v for k, v in identidade.items())
                    and prova.get("pdf_sha256") == _sha256(destino)
                    and prova.get("validado") is True
                )
            except (OSError, ValueError, TypeError, AttributeError):
                cache_ok = False

        if not cache_ok:
            from etiquetas_shopee import converter_zip
            # O conversor existente valida dimensoes, pagina e cinco codigos.
            # A pasta temporaria evita publicar arquivos incompletos.
            with tempfile.TemporaryDirectory(dir=pasta) as temp:
                pdf_temp = Path(temp) / "etiqueta.pdf"
                resultado = converter_zip(original, pdf_temp)
                if resultado.get("validado") is not True or resultado.get("codigos_lidos") not in (5, 6):
                    raise RuntimeError("Conversao nao validada")
                if _sha256(original) != origem_hash:
                    raise RuntimeError("ZIP mudou durante conversao")
                pdf_temp.chmod(0o600)
                pdf_hash = _sha256(pdf_temp)
                pdf_temp.replace(destino)
            _salvar_json(comprovante, {**identidade, "pdf_sha256": pdf_hash, "validado": True})
            print("PDF Shopee validado:", destino.name, flush=True)
        else:
            print("PDF Shopee reaproveitado e hashes conferidos:", destino.name, flush=True)

        arquivos = [original.name, destino.name]
        _registrar_individual(lote, item, numero_nf, arquivos)
        return arquivos

    except Exception as e:
        motivo = type(e).__name__
        # Mensagens conhecidas, sem respostas externas ou dados pessoais.
        if isinstance(e, RuntimeError) and str(e) in {
            "Lista de etiquetas invalida", "Nome de etiqueta invalido", "Caminho de etiqueta invalido",
            "Shopee exige um ZIP individual", "ZIP original ausente", "Arquivos adicionais exigem conferencia",
            "Conversao nao validada", "ZIP mudou durante conversao", "Conversao apresentou avisos",
            "Dimensoes incorretas", "Quantidade inesperada de etiquetas", "PDF com quantidade incorreta de paginas"
        }:
            motivo = str(e)
        print("Falha na conversao Shopee:", motivo, flush=True)
        _avisar_falha(lote, item, numero_nf, motivo)
        raise Bloqueio("Conversao Shopee pendente: " + motivo) from None


def baixar_individual(lote, item):

    from expedicao import (
        PASTA, v3, baixar_resposta,
        salvar_arquivo, Bloqueio
    )

    lid = lote["id"]
    eid = item["expedicao_id"]
    nid = str(item["nota_id"])
    gid = lote["grupo_id"]

    pasta = PASTA / str(lid)
    pasta.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Reaproveitar etiquetas existentes

    with closing(conectar()) as conn:
        existente = conn.execute("""
            SELECT * FROM etiquetas_nf
            WHERE expedicao_id = ?
              AND nota_id = ?
              AND lote_id = ?
        """, (eid, nid, lid)).fetchone()

    if existente:

        nomes = json.loads(existente["arquivos"])

        if _shopee(lote):
            # Reaproveitar o ZIP mesmo quando o PDF ainda nao existe.
            return _converter_shopee(lote, item, pasta, existente["numero_nf"], nomes)

        if nomes and all(
            (pasta / nome).is_file()
            and (pasta / nome).stat().st_size > 0
            for nome in nomes
        ):
            print(
                "Etiqueta reaproveitada:",
                existente["numero_nf"],
                flush=True
            )

            return nomes

    # Consultar o numero real da NF

    nf = v3("/notas/" + nid)

    if str(nf.get("situacao")) != "6":
        raise Bloqueio("NF nao autorizada")

    if nf.get("tipo") != "S":
        raise Bloqueio("NF nao e de saida")

    numero_nf = str(nf.get("numero") or "").strip()

    if not numero_nf.isdigit():
        raise Bloqueio("Numero da NF nao identificado")

    numero_nf = numero_nf.zfill(6)

    print(
        "Pedido:", item["numero"],
        "| NF:", numero_nf,
        flush=True
    )

    # Obter somente a etiqueta desta expedicao

    endpoint = (
        f"/expedicao/{gid}"
        f"/expedicao/{eid}/etiquetas"
    )

    time.sleep(3)

    with tempfile.TemporaryDirectory(
        dir=pasta
    ) as temporario:

        temp = Path(temporario)
        recebidos = []

        with requests.get(
            API + endpoint,
            headers={
                "Authorization": "Bearer " + obter_token()
            },
            stream=True,
            timeout=90,
            allow_redirects=False
        ) as resposta:

            resposta.raise_for_status()

            tipo = resposta.headers.get(
                "Content-Type", ""
            ).lower()

            if "json" in tipo:

                urls = resposta.json().get("urls") or []

                if (
                    not isinstance(urls, list)
                    or not urls
                    or len(urls) > 100
                    or not all(
                        isinstance(u, str) for u in urls
                    )
                ):
                    raise Bloqueio(
                        "Nenhuma etiqueta individual retornada"
                    )

                for n, url in enumerate(urls, 1):

                    with baixar_resposta(url) as arquivo:
                        recebidos.append(
                            salvar_arquivo(
                                arquivo, temp, n
                            )
                        )

            else:
                recebidos.append(
                    salvar_arquivo(resposta, temp, 1)
                )

        nomes = []

        for n, recebido in enumerate(recebidos, 1):

            origem = temp / recebido
            extensao = origem.suffix.lower()

            sufixo = (
                "" if len(recebidos) == 1
                else f"_{n:02d}"
            )

            nome = numero_nf + sufixo + extensao
            destino = pasta / nome

            # Evitar sobrescrever outra NF
            # com numero igual.

            contador = 0

            while destino.exists():
                contador += 1

                nome = (
                    f"{numero_nf}{sufixo}"
                    f"_{nid}_{contador}{extensao}"
                )

                destino = pasta / nome

            origem.chmod(0o600)
            origem.replace(destino)

            nomes.append(nome)

            print(
                "Etiqueta salva:", nome,
                "| Bytes:", destino.stat().st_size,
                flush=True
            )

    # Registrar os arquivos originais antes de qualquer conversao.
    _registrar_individual(lote, item, numero_nf, nomes)

    if _shopee(lote):
        return _converter_shopee(lote, item, pasta, numero_nf, nomes)

    return nomes


def baixar_lote(lid):

    from expedicao import (
        linha, linhas, estado,
        conferir_grupo, Bloqueio
    )

    inicializar()

    lote = linha("""
        SELECT * FROM exp_lotes
        WHERE id = ?
    """, (lid,))

    if not lote or lote["estado"] not in (
        "Concluido",
        "Etiquetas pendentes",
        "Etiquetas OK"
    ):
        raise Bloqueio("Lote nao concluido")

    itens = linhas("""
        SELECT * FROM exp_itens
        WHERE lote_id = ?
        ORDER BY numero
    """, (lid,))

    if not itens or any(
        not i["expedicao_id"]
        or i["estado"] != "Concluido"
        for i in itens
    ):
        raise Bloqueio("Itens do lote invalidos")

    # Conferir se os objetos continuam
    # vinculados ao agrupamento correto.

    conferir_grupo(lote, itens)

    estado(lid, "Etiquetas pendentes")

    arquivos = []

    for n, item in enumerate(itens, 1):

        print(
            "Baixando etiqueta:",
            n, "/", len(itens),
            flush=True
        )

        arquivos.extend(
            baixar_individual(lote, item)
        )

    with closing(conectar()) as conn, conn:

        conn.execute("""
            DELETE FROM exp_arquivos
            WHERE lote_id = ?
        """, (lid,))

        conn.executemany("""
            INSERT INTO exp_arquivos (
                lote_id, nome
            )
            VALUES (?, ?)
        """, [
            (lid, nome) for nome in arquivos
        ])

        conn.execute("""
            UPDATE exp_lotes
            SET estado = 'Etiquetas OK',
                mensagem = NULL
            WHERE id = ?
        """, (lid,))

    print(
        "Total de arquivos:", len(arquivos),
        flush=True
    )

    return arquivos


if __name__ == "__main__":
    inicializar()
    print("Controle de etiquetas individuais criado")
