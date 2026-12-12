import json
import hashlib

from contextlib import closing
from pedidos import conectar
from expedicao import PASTA


def preparar(numero):

    with closing(conectar()) as conn:

        registros = conn.execute("""
            SELECT
                p.id AS pedido_id,
                p.numero,
                p.marketplace,
                p.nota_fiscal,
                e.expedicao_id,
                e.lote_id,
                n.numero_nf,
                n.arquivos

            FROM pedidos p

            JOIN exp_itens e
                ON e.pedido_id = p.id

            JOIN etiquetas_nf n
                ON n.expedicao_id = e.expedicao_id
                AND n.lote_id = e.lote_id
                AND n.pedido_id = p.id

            WHERE p.numero = ?
              AND e.estado = 'Concluido'
              AND n.nota_id = CAST(p.nota_fiscal AS TEXT)
              AND n.nota_id = CAST(e.nota_id AS TEXT)

        """, (str(numero),)).fetchall()

        if len(registros) != 1:
            raise RuntimeError(
                "Expedicao ou etiqueta individual "
                "nao localizada de forma unica"
            )

        pedido = dict(registros[0])

        produtos = conn.execute("""
            SELECT
                i.sku,
                i.descricao,
                SUM(i.quantidade) AS quantidade,
                v.sku_shopmix

            FROM itens_fiscais i

            LEFT JOIN vinculos_shopmix v
                ON v.sku_tiny = TRIM(i.sku)

            WHERE i.pedido_id = ?

            GROUP BY
                i.produto_id,
                i.sku,
                i.descricao,
                v.sku_shopmix

        """, (pedido["pedido_id"],)).fetchall()

    pedido["produtos"] = [
        dict(p) for p in produtos
    ]

    if not pedido["produtos"]:
        raise RuntimeError("Produtos fiscais indisponiveis")

    pasta = (PASTA / str(pedido["lote_id"])).resolve()

    pdfs = []

    for nome in json.loads(pedido["arquivos"]):

        caminho = (pasta / nome).resolve()

        if caminho.parent != pasta:
            raise RuntimeError("Caminho invalido")

        if (
            caminho.is_file()
            and caminho.suffix.lower() == ".pdf"
        ):
            pdfs.append(caminho)

    if len(pdfs) != 1:
        raise RuntimeError(
            "Pedido nao possui um unico PDF disponivel"
        )

    pdf = pdfs[0]

    conteudo = pdf.read_bytes()

    if not conteudo.startswith(b"%PDF-"):
        raise RuntimeError("Arquivo PDF invalido")

    pedido["etiqueta"] = str(pdf)
    pedido["nome_etiqueta"] = pdf.name
    pedido["bytes"] = len(conteudo)
    pedido["sha256"] = hashlib.sha256(
        conteudo
    ).hexdigest()

    return pedido


if __name__ == "__main__":

    numero = input("Numero do pedido: ").strip()

    dados = preparar(numero)

    print(json.dumps(
        dados,
        ensure_ascii=False,
        indent=2
    ))
