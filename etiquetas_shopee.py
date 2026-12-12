import re

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
from collections import Counter

from zplkit import Options, render
from zplkit.rendering import Limits
from pypdf import PdfReader

import pypdfium2 as pdfium
import zxingcpp


def converter_zip(arquivo, destino):

    arquivo = Path(arquivo)
    destino = Path(destino)

    if destino.suffix.lower() != ".pdf":
        raise RuntimeError("Destino precisa ser PDF")

    candidatos = []

    with ZipFile(arquivo) as zip:

        for item in zip.infolist():

            if item.is_dir():
                continue

            if item.file_size > 2000000:
                raise RuntimeError("Arquivo muito grande")

            dados = zip.read(item)

            if b"^XA" in dados and b"^XZ" in dados:
                candidatos.append(dados)

    if len(candidatos) != 1:
        raise RuntimeError("Quantidade inesperada de arquivos ZPL")

    zpl = candidatos[0]

    inicio = max(0, len(zpl) - 300)

    cabecalho = zpl[:inicio]
    final = zpl[inicio:]

    # Remover bloco exclusivo de limpeza.

    final = re.sub(
        rb"\^XA\s*\^ID[^^~]*\^FS\s*\^XZ\s*$",
        b"",
        final
    )

    # Remover configuracoes fisicas da impressora.

    regras = {
        "MM": rb"\^MM[A-Z0-9,]*",
        "MN": rb"\^MN[NYWMA](?:,[0-9]+)?",
        "MT": rb"\^MT[DT]",
        "PR": rb"\^PR[A-Z0-9,]*",
        "MD": rb"\^MD[+\-0-9]*",
        "SD": rb"~SD[0-9.]+",
        "PQ": rb"\^PQ1(?:,[A-Z0-9]*)*"
    }

    for padrao in regras.values():

        final = re.sub(
            padrao + rb"[ \t\r\n]*(?=[\^~]|$)",
            b"",
            final
        )

    documento = render(
        cabecalho + final,
        Options(
            profile="specification",
            width=800,
            height=1200,
            dpi=203
        ),
        limits=Limits(graphic_bytes=2000000)
    )

    if documento.warnings:
        raise RuntimeError("Conversao apresentou avisos")

    if len(documento.labels) != 1:
        raise RuntimeError("Quantidade inesperada de etiquetas")

    conteudo = documento.pdf()

    leitor = PdfReader(BytesIO(conteudo))

    if len(leitor.pages) != 1:
        raise RuntimeError("PDF com quantidade incorreta de paginas")

    pagina = leitor.pages[0]

    largura = float(pagina.cropbox.width) * float(
        pagina.user_unit
    ) * 25.4 / 72

    altura = float(pagina.cropbox.height) * float(
        pagina.user_unit
    ) * 25.4 / 72

    if not (
        95 <= largura <= 105
        and 145 <= altura <= 155
    ):
        raise RuntimeError("Dimensoes incorretas")

    # Validar leitura dos codigos.

    pdf = pdfium.PdfDocument(conteudo)

    try:
        imagem = pdf[0].render(
            scale=203/72
        ).to_pil().copy()

        codigos = zxingcpp.read_barcodes(imagem)

        tipos = Counter(
            str(c.format) for c in codigos
        )

    finally:
        pdf.close()

    formatos_validos = [
        {"QR Code": 3, "Code 128": 2},
        {"QR Code": 1, "Code 128": 4, "Data Matrix": 1}
    ]

    if dict(tipos) not in formatos_validos:
        raise RuntimeError(
            f"Codigos de barras exigem conferencia: {tipos}"
        )

    # Salvar somente depois de todas as validacoes.

    temporario = destino.with_suffix(".tmp")
    temporario.write_bytes(conteudo)
    temporario.replace(destino)

    return {
        "arquivo": str(destino),
        "paginas": 1,
        "largura_mm": round(largura, 1),
        "altura_mm": round(altura, 1),
        "codigos_lidos": len(codigos),
        "validado": True
    }
