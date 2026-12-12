import re
import os
import json
import uuid
import fcntl

from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from getpass import getpass
from playwright.sync_api import sync_playwright
from playwright.sync_api import TimeoutError

BASE = Path(__file__).resolve().parent
AUDITORIA = BASE / "instance" / "auditoria_shopmix"


def executar(email, senha, sku):

    os.umask(0o077)

    AUDITORIA.mkdir(mode=0o700, exist_ok=True)

    codigo = str(uuid.uuid4())
    pasta = AUDITORIA / codigo
    pasta.mkdir(mode=0o700)

    dados = {
        "id": codigo,
        "sku": sku,
        "modo": "Simulacao",
        "status": "Executando",
        "etapas": []
    }

    def salvar():
        temp = pasta / "log.tmp"

        temp.write_text(json.dumps(
            dados, ensure_ascii=False, indent=2
        ))

        temp.replace(pasta / "log.json")

    def registrar(mensagem, pagina=None):

        horario = datetime.now(
            ZoneInfo("America/Sao_Paulo")
        ).strftime("%d/%m/%Y %H:%M:%S")

        etapa = {
            "horario": horario,
            "mensagem": mensagem,
            "imagem": None
        }

        if pagina and "/login" not in pagina.url:
            numero = len(dados["etapas"]) + 1
            nome = f"{numero}.png"

            try:
                pagina.screenshot(
                    path=str(pasta / nome),
                    timeout=5000
                )
                etapa["imagem"] = nome

            except Exception:
                pass

        dados["etapas"].append(etapa)
        salvar()

        print(horario, mensagem, flush=True)

    salvar()

    try:
        with sync_playwright() as p:

            navegador = p.chromium.launch(
                headless=True
            )

            contexto = navegador.new_context(
                viewport={"width": 1280, "height": 800}
            )

            pagina = contexto.new_page()
            pagina.set_default_timeout(20000)

            registrar("Navegador iniciado")

            pagina.goto(
                "https://app.gruposhopmix.com.br/login",
                timeout=60000
            )

            registrar("Pagina de login carregada")

            pagina.get_by_role(
                "textbox", name="E-mail"
            ).fill(email)

            pagina.get_by_role(
                "textbox", name="Senha"
            ).fill(senha)

            pagina.get_by_role(
                "button", name="Entrar", exact=True
            ).click()

            registrar("Autenticacao solicitada")

            prep = pagina.get_by_role(
                "link",
                name=re.compile(r"Prep Center\s*$")
            )

            prep.wait_for(
                state="visible",
                timeout=30000
            )

            registrar("Login realizado", pagina)

            modal = pagina.locator("#newsModal")

            def fechar_aviso():
                try:
                    modal.wait_for(
                        state="visible",
                        timeout=12000
                    )
                except TimeoutError:
                    return

                registrar(
                    "Janela de noticias identificada",
                    pagina
                )

                fechar = modal.get_by_role(
                    "button",
                    name="Close",
                    exact=True
                )

                fechar.click(timeout=15000)

                modal.wait_for(
                    state="hidden",
                    timeout=15000
                )

                registrar(
                    "Janela de noticias fechada",
                    pagina
                )

            try:
                fechar_aviso()

                registrar("Acessando Pedido Manual")

                menu = pagina.get_by_role(
                    "link",
                    name=re.compile(r"Pedido Manual\s*$")
                )

                menu.click(timeout=30000)

                pagina.wait_for_load_state(
                    "domcontentloaded"
                )

                registrar("Pedido Manual acessado", pagina)

                # Gerar PDF ficticio para teste

                pdf = pasta / "TESTE_NAO_POSTAR.pdf"

                auxiliar = contexto.new_page()

                auxiliar.set_content(
                    "<h1>ETIQUETA DE TESTE</h1>"
                    "<p>ZETRO - NAO POSTAR</p>"
                )

                auxiliar.pdf(
                    path=str(pdf),
                    width="100mm",
                    height="150mm"
                )

                auxiliar.close()

                registrar(
                    "PDF de teste criado: "
                    + str(pdf.stat().st_size)
                    + " bytes"
                )

                # Identificar campo de upload

                campos = pagina.locator(
                    'input[type="file"]'
                )

                try:
                    campos.first.wait_for(
                        state="attached",
                        timeout=10000
                    )
                except TimeoutError:
                    pass

                registrar(
                    "Campos de upload encontrados: "
                    + str(campos.count()),
                    pagina
                )

                candidatos = []

                for i in range(campos.count()):

                    campo = campos.nth(i)

                    accept = (
                        campo.get_attribute("accept") or ""
                    ).lower()

                    registrar(
                        "Campo " + str(i)
                        + " | Formatos: " + accept
                    )

                    if "pdf" in accept and campo.is_enabled():
                        candidatos.append(campo)

                if len(candidatos) != 1:

                    registrar(
                        "Campo PDF nao identificado "
                        "de forma unica",
                        pagina
                    )

                    raise RuntimeError(
                        "Mapear campo de etiqueta"
                    )

                campo = candidatos[0]

                respostas = []

                def observar(resposta):
                    req = resposta.request
                    tipo = req.headers.get(
                        "content-type", ""
                    ).lower()

                    if req.method in ("POST", "PUT", "PATCH"):
                        if "multipart/form-data" in tipo or "application/pdf" in tipo:
                            respostas.append(
                                resposta.status
                            )

                pagina.on("response", observar)

                registrar("Anexando PDF de teste", pagina)

                campo.set_input_files(str(pdf))

                pagina.wait_for_timeout(5000)

                arquivos = campo.evaluate("""
                    el => Array.from(el.files).map(f => ({
                        nome: f.name,
                        tamanho: f.size,
                        tipo: f.type
                    }))
                """)

                registrar(
                    "Arquivos selecionados: "
                    + json.dumps(arquivos),
                    pagina
                )

                registrar(
                    "Respostas HTTP de upload: "
                    + str(respostas)
                )

                if arquivos and arquivos[0]["nome"] == pdf.name:
                    registrar(
                        "PDF selecionado corretamente",
                        pagina
                    )
                else:
                    registrar(
                        "Conferir aceite do PDF na interface",
                        pagina
                    )

                registrar(
                    "Teste encerrado sem finalizar compra",
                    pagina
                )

            except Exception as erro:

                registrar(
                    "Falha no teste de upload: "
                    + type(erro).__name__,
                    pagina
                )

                raise

            contexto.close()
            navegador.close()

        dados["status"] = "Concluido"

    except Exception as erro:

        registrar(
            "Falha: " + type(erro).__name__
        )

        dados["status"] = "Erro"

    finally:
        salvar()


if __name__ == "__main__":

    email = input("E-mail Shop Mix: ").strip()
    senha = getpass("Senha Shop Mix: ")
    sku = "TESTE-UPLOAD"

    if not email or not senha or not sku:
        raise SystemExit("Preencha todos os campos")

    AUDITORIA.mkdir(mode=0o700, exist_ok=True)

    with (AUDITORIA / "robo.lock").open("a") as lock:

        try:
            fcntl.flock(
                lock,
                fcntl.LOCK_EX | fcntl.LOCK_NB
            )

        except BlockingIOError:
            raise SystemExit("Robo ja em execucao")

        executar(email, senha, sku)
