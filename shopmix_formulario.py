import re
from pathlib import Path
from pypdf import PdfReader, PdfWriter
from io import BytesIO



def preparar_formulario(pagina, pacote, registrar):
    from playwright.sync_api import TimeoutError as PWTimeout
    from urllib.parse import urlsplit

    for tentativa in range(1, 3):

        registrar(f"Tentativa de formulario {tentativa}/2")

        try:
            return _preparar_formulario_uma_tentativa(
                pagina, pacote, registrar
            )

        except PWTimeout as erro:

            registrar(
                f"Timeout na tentativa {tentativa}: "
                + str(erro).splitlines()[0]
            )

            if tentativa == 2:
                registrar("Tentativas esgotadas")
                raise

            registrar("Iniciando recuperacao do formulario")

            resposta = pagina.goto(
                "https://app.gruposhopmix.com.br/dashboard/prepcenter",
                wait_until="domcontentloaded",
                timeout=90000
            )

            atual = urlsplit(pagina.url)

            if (
                resposta is None
                or resposta.status != 200
                or atual.hostname != "app.gruposhopmix.com.br"
                or atual.path.rstrip("/") != "/dashboard/prepcenter"
            ):
                raise RuntimeError(
                    "Nao foi possivel recuperar o Prep Center"
                )

            registrar(
                "Prep Center recuperado. "
                "Reutilizando sessao autenticada"
            )


def _preparar_formulario_uma_tentativa(pagina, pacote, registrar):

    produtos = pacote["produtos"]

    if len(produtos) != 1:
        raise RuntimeError("Teste exige um unico SKU")

    produto = produtos[0]
    sku = produto.get("sku_shopmix")

    if not sku:
        raise RuntimeError("SKU Shop Mix sem vinculo")

    from decimal import Decimal

    quantidade = Decimal(str(produto["quantidade"]))

    if (
        not quantidade.is_finite()
        or quantidade <= 0
        or quantidade != quantidade.to_integral_value()
    ):
        raise RuntimeError("Quantidade fiscal invalida")

    quantidade = int(quantidade)

    pdf = Path(pacote["etiqueta"])

    if not pdf.is_file():
        raise RuntimeError("Etiqueta nao encontrada")

    leitor = PdfReader(str(pdf))

    canal = str(pacote["marketplace"]).strip().lower()

    arquivo_upload = str(pdf)

    registrar(f"Marketplace: {canal}")
    registrar(f"Total de paginas: {len(leitor.pages)}")

    if len(leitor.pages) > 1:

        if canal not in ("shein", "kwai"):
            raise RuntimeError("PDF com varias paginas exige conferencia")

        escritor = PdfWriter()
        escritor.add_page(leitor.pages[0])

        memoria = BytesIO()
        escritor.write(memoria)

        arquivo_upload = {
            "name": pdf.stem + "_etiqueta.pdf",
            "mimeType": "application/pdf",
            "buffer": memoria.getvalue()
        }

        registrar("Primeira pagina extraida automaticamente")

    elif len(leitor.pages) == 0:
        raise RuntimeError("PDF sem paginas")

    folha = leitor.pages[0]

    largura = float(folha.cropbox.width) * float(
        folha.user_unit
    ) * 25.4 / 72

    altura = float(folha.cropbox.height) * float(
        folha.user_unit
    ) * 25.4 / 72

    registrar(
        f"Dimensoes PDF: {largura:.1f} x {altura:.1f} mm"
    )

    if (
        not 95 <= largura <= 110
        or not 140 <= altura <= 160
        or folha.rotation != 0
    ):
        raise RuntimeError("Formato da etiqueta exige conferencia")

    # BUSCAR PRODUTO NO PREP CENTER

    from urllib.parse import urlsplit, parse_qs

    termo = sku.strip().lower()

    registrar("Buscando SKU: " + termo, pagina)

    busca = pagina.locator(
        'input[name="name"][placeholder="Buscar produtos..."]'
    )

    busca.wait_for(state="visible", timeout=30000)

    formulario = busca.locator("xpath=ancestor::form[1]")

    metodo = formulario.get_attribute("method")

    if str(metodo).upper() != "GET":
        raise RuntimeError("Formulario de busca inesperado")

    acao = formulario.evaluate("(e) => e.action")
    destino = urlsplit(acao)

    if (
        destino.hostname != "app.gruposhopmix.com.br"
        or destino.path.rstrip("/") != "/dashboard/prepcenter"
    ):
        raise RuntimeError("Destino da busca incorreto")

    busca.fill(termo)

    if busca.input_value() != termo:
        raise RuntimeError("SKU preenchido incorretamente")

    from urllib.parse import urlencode, urlunsplit

    endereco = urlunsplit((
        "https",
        "app.gruposhopmix.com.br",
        "/dashboard/prepcenter",
        urlencode({"name": termo}),
        ""
    ))

    registrar("Executando busca direta: " + termo)

    resposta = pagina.goto(
        endereco,
        wait_until="domcontentloaded",
        timeout=60000
    )

    if resposta is None or resposta.status != 200:
        raise RuntimeError("Falha HTTP na busca")

    atual = urlsplit(pagina.url)

    if (
        atual.hostname != "app.gruposhopmix.com.br"
        or atual.path.rstrip("/") != "/dashboard/prepcenter"
        or parse_qs(atual.query).get("name") != [termo]
    ):
        raise RuntimeError("Navegacao da busca divergente")

    url = urlsplit(pagina.url)

    registrar("Busca concluida: " + url.path)
    registrar(
        "Parametro enviado: "
        + str(parse_qs(url.query).get("name"))
    )

    # Mostrar os SKUs efetivamente retornados.

    encontrados = pagina.get_by_text(
        re.compile(r"SKU\s*:", re.I)
    ).all_text_contents()

    print(
        "SKUs retornados:",
        encontrados[:20],
        flush=True
    )

    registrar("Resultado da busca", pagina)

    resultado = pagina.get_by_text(
        re.compile(
            r"^\s*SKU\s*:\s*"
            + re.escape(sku.strip())
            + r"\s*$",
            re.I
        )
    )

    resultado.wait_for(
        state="visible", timeout=30000
    )

    if resultado.count() != 1:
        raise RuntimeError("SKU ausente ou ambiguo")

    registrar("SKU correto localizado", pagina)

    # Validar que a busca retornou somente o SKU solicitado

    skus = [
        re.sub(r"\s+", "", texto).upper()
        for texto in encontrados
    ]

    esperado = "SKU:" + sku.strip().upper()

    if skus != [esperado]:
        raise RuntimeError("Resultado da busca divergente")

    botao_pedido = pagina.locator(
        "a.btn-success.w-100:visible"
    ).filter(
        has_text=re.compile(r"Fazer\s+Pedido", re.I)
    )

    botao_pedido.first.wait_for(
        state="visible", timeout=30000
    )

    total_botoes = botao_pedido.count()

    registrar(f"Botoes Fazer Pedido encontrados: {total_botoes}")

    if total_botoes != 1:
        raise RuntimeError(
            f"Esperado 1 botao, encontrados {total_botoes}"
        )

    from urllib.parse import urljoin, urlsplit

    href = botao_pedido.get_attribute(
        "href", timeout=30000
    )

    if not href:
        raise RuntimeError("Link Fazer Pedido sem endereco")

    destino = urljoin(pagina.url, href)
    rota = urlsplit(destino)

    if (
        rota.scheme != "https"
        or rota.netloc != "app.gruposhopmix.com.br"
        or not re.fullmatch(
            r"/dashboard/prepcenter/buy/[0-9]+/?",
            rota.path
        )
    ):
        raise RuntimeError("Endereco do formulario invalido")

    registrar("Abrindo formulario diretamente: " + rota.path)

    resposta = pagina.goto(
        destino,
        wait_until="domcontentloaded",
        timeout=90000
    )

    if resposta is None or resposta.status != 200:
        raise RuntimeError("Falha HTTP ao abrir formulario")

    atual = urlsplit(pagina.url)

    if (
        atual.netloc != rota.netloc
        or atual.path.rstrip("/") != rota.path.rstrip("/")
    ):
        raise RuntimeError("Formulario aberto incorretamente")

    pagina.locator(
        'input[type="number"].qtd_comprar:visible'
    ).first.wait_for(
        state="visible",
        timeout=60000
    )


    registrar("Formulario aberto", pagina)

    # QUANTIDADE DINAMICA

    campo_qtd = pagina.locator(
        'input[type="number"].qtd_comprar:visible'
    )

    campo_qtd.first.wait_for(
        state="visible", timeout=20000
    )

    if campo_qtd.count() != 1:
        raise RuntimeError("Campo de quantidade ambiguo")

    campo_qtd.fill(str(quantidade))
    campo_qtd.press("Tab")

    if campo_qtd.input_value() != str(quantidade):
        raise RuntimeError("Quantidade preenchida divergente")

    if not campo_qtd.evaluate("(e) => e.checkValidity()"):
        raise RuntimeError("Quantidade rejeitada pelo formulario")

    registrar(
        f"Quantidade fiscal validada: {quantidade}",
        pagina
    )

    # ANEXAR ETIQUETA REAL

    pagina.get_by_role(
        "radio",
        name=re.compile("Anexar PDF da etiqueta")
    ).check()

    registrar("Anexando PDF: " + pdf.name)

    pagina.get_by_role(
        "button", name="Choose File"
    ).set_input_files(arquivo_upload)

    localizar = """
        () => {
            const global = typeof cropper !== 'undefined'
                ? cropper
                : window.cropper;

            const candidatos = [
                global,
                ...[...document.querySelectorAll('img')]
                    .map(img =>
                        img.cropper ||
                        (window.jQuery &&
                        window.jQuery(img).data('cropper'))
                    )
            ];

            return [...new Set(candidatos)].filter(c =>
                c &&
                typeof c.getImageData === 'function' &&
                typeof c.getData === 'function' &&
                typeof c.setData === 'function'
            );
        }
    """


    from playwright.sync_api import TimeoutError as PWTimeout

    miniaturas = pagina.locator("#thumbnails canvas")

    pronto = """
        () => {
            const lista = (""" + localizar + """)();

            return lista.length === 1 &&
                   lista[0].ready === true &&
                   !lista[0].disabled &&
                   lista[0].getImageData().naturalWidth > 0 &&
                   lista[0].getImageData().naturalHeight > 0;
        }
    """

    def diagnosticar_editor():
        try:
            estado = pagina.evaluate("""
                () => {
                    const lista = (""" + localizar + """)();

                    return {
                        biblioteca: typeof Cropper,
                        pdfjs: typeof pdfjsLib,
                        global: typeof cropper,
                        miniaturas: document.querySelectorAll(
                            "#thumbnails canvas"
                        ).length,
                        containers: document.querySelectorAll(
                            ".cropper-container"
                        ).length,
                        instancias: lista.length,
                        editores: lista.map(c => ({
                            ready: c.ready,
                            disabled: c.disabled,
                            largura: c.getImageData().naturalWidth,
                            altura: c.getImageData().naturalHeight
                        }))
                    };
                }
            """)

            registrar("Diagnostico Cropper: " + str(estado))

        except Exception as erro:
            registrar(
                "Falha no diagnostico: " + type(erro).__name__
            )

    for tentativa_editor in range(1, 3):

        registrar(
            f"Selecao da miniatura {tentativa_editor}/2"
        )

        try:
            miniaturas.first.wait_for(
                state="visible", timeout=30000
            )

            if miniaturas.count() != 1:
                raise RuntimeError(
                    "Quantidade de miniaturas inesperada"
                )

            # Nao reinicializar um editor que ja esteja pronto
            if tentativa_editor == 1 or not pagina.evaluate(pronto):
                miniaturas.first.click(timeout=30000)

            pagina.wait_for_function(
                pronto,
                polling=250,
                timeout=30000
            )

            break

        except PWTimeout:
            diagnosticar_editor()

            if tentativa_editor == 2:
                registrar("Recuperacao local do editor esgotada")
                raise

            registrar(
                "Editor nao respondeu. Repetindo selecao"
            )

    registrar("Cropper.js inicializado", pagina)

    # SELECIONAR 100% DA ETIQUETA

    recorte = pagina.evaluate("""
        () => {
            const lista = (""" + localizar + """)();

            if (lista.length !== 1) {
                return {ok: false};
            }

            const editor = lista[0];
            const imagem = editor.getImageData();

            if (typeof editor.setAspectRatio === 'function') {
                editor.setAspectRatio(
                    imagem.naturalWidth /
                    imagem.naturalHeight
                );
            }

            editor.setData({
                x: 0,
                y: 0,
                width: imagem.naturalWidth,
                height: imagem.naturalHeight
            });

            const area = editor.getData();

            return {
                ok:
                    Math.abs(area.x) <= 1 &&
                    Math.abs(area.y) <= 1 &&
                    Math.abs(
                        area.width - imagem.naturalWidth
                    ) <= 1 &&
                    Math.abs(
                        area.height - imagem.naturalHeight
                    ) <= 1,

                largura_original: imagem.naturalWidth,
                altura_original: imagem.naturalHeight,
                largura_selecionada: area.width,
                altura_selecionada: area.height
            };
        }
    """)

    registrar(
        "Resultado do recorte: " + str(recorte),
        pagina
    )

    if not recorte["ok"]:
        raise RuntimeError("Etiqueta incompleta")

    registrar("Recorte integral validado", pagina)

    # CONFIRMAR SOMENTE A ETIQUETA

    pagina.get_by_role(
        "button",
        name=re.compile("Confirmar Seleção da")
    ).click(timeout=30000)

    registrar("Selecao da etiqueta confirmada", pagina)

    finalizar = pagina.get_by_role(
        "button",
        name=re.compile("Finalizar Compra")
    )

    finalizar.wait_for(
        state="visible", timeout=30000
    )

    if (
        campo_qtd.count() != 1
        or campo_qtd.input_value() != str(quantidade)
        or not campo_qtd.evaluate("(e) => e.checkValidity()")
    ):
        raise RuntimeError("Quantidade final divergente")

    registrar(
        "Formulario preparado. Compra NAO finalizada",
        pagina
    )
