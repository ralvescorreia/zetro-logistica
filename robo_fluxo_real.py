import hashlib
from preparar_shopmix import preparar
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


def executar(email, senha, sku, pacote):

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
        from contextlib import ExitStack
        with sync_playwright() as p, ExitStack() as recursos:

            navegador = p.chromium.launch(
                headless=True
            )
            recursos.callback(navegador.close)

            contexto = navegador.new_context(
                viewport={"width": 1280, "height": 800}
            )
            recursos.callback(contexto.close)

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
                timeout=120000
            )

            registrar("Login realizado", pagina)

            modal = pagina.locator("#newsModal")

            def fechar_aviso():
                if not modal.is_visible():
                    registrar("Modal ausente. Continuando.")
                    return

                registrar(
                    "Janela de noticias identificada"
                )

                fechar = modal.get_by_role(
                    "button",
                    name="Close",
                    exact=True
                )

                try:
                    fechar.click(timeout=10000)

                except TimeoutError:
                    if modal.is_visible():
                        if not fechar.is_visible() or not fechar.is_enabled():
                            raise

                        registrar("Tentando fechamento alternativo do modal")
                        fechar.dispatch_event("click", timeout=10000)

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

                registrar(
                    "Pedido real: " + pacote["numero"]
                )

                registrar(
                    "NF: " + pacote["numero_nf"]
                )

                for produto in pacote["produtos"]:

                    registrar(
                        "SKU Tiny: "
                        + str(produto["sku"])
                        + " | Shop Mix: "
                        + str(produto["sku_shopmix"])
                        + " | Quantidade: "
                        + str(produto["quantidade"])
                    )

                pdf = Path(pacote["etiqueta"])

                registrar(
                    "Etiqueta real localizada: "
                    + pdf.name
                )

                registrar(
                    "Tamanho: "
                    + str(pacote["bytes"])
                    + " bytes"
                )

                # Testar o arquivo real no navegador
                # sem envia-lo a nenhum servidor.

                teste = navegador.new_context(
                    offline=True
                )

                try:
                    from pathlib import Path as CaminhoPDF
                    import hashlib as hash_pdf
                    
                    conteudo = CaminhoPDF(pacote["etiqueta"]).read_bytes()
                    
                    if len(conteudo) != pacote["bytes"]:
                        raise RuntimeError("Tamanho do PDF divergente")
                    
                    if hash_pdf.sha256(conteudo).hexdigest() != pacote["sha256"]:
                        raise RuntimeError("Hash do PDF divergente")
                    
                    del conteudo
                    registrar("Integridade do PDF confirmada pelo Python")

                finally:
                    teste.close()

                registrar("Acessando Prep Center diretamente")

                from urllib.parse import urlsplit as _urlsplit_prep

                resposta = pagina.goto(
                    "https://app.gruposhopmix.com.br/dashboard/prepcenter",
                    wait_until="commit",
                    timeout=90000
                )

                if resposta is None or resposta.status != 200:
                    raise RuntimeError("Falha HTTP no Prep Center")

                pagina.locator(
                    'input[name="name"][placeholder="Buscar produtos..."]'
                ).wait_for(
                    state="visible",
                    timeout=60000
                )

                atual = _urlsplit_prep(pagina.url)

                if (
                    atual.scheme != "https"
                    or atual.netloc != "app.gruposhopmix.com.br"
                    or atual.path.rstrip("/") != "/dashboard/prepcenter"
                ):
                    raise RuntimeError("Pagina Prep Center divergente")

                registrar("Prep Center acessado", pagina)

                from shopmix_formulario import preparar_formulario

                preparar_formulario(
                    pagina, pacote, registrar
                )

                registrar(
                    "Simulacao concluida com sucesso",
                    pagina
                )

            except Exception as erro:

                registrar(
                    "Falha: " + type(erro).__name__,
                    pagina
                )

                print(str(erro), flush=True)
                raise


        dados["status"] = "Concluido"

    except Exception as erro:

        registrar(
            "Falha: " + type(erro).__name__
        )

        dados["status"] = "Erro"

    finally:
        salvar()


if __name__ == "__main__":

    from credenciais_shopmix import obter_credenciais
    email, senha = obter_credenciais()
    numero = input("Numero do pedido: ").strip()
    pacote = preparar(numero)
    sku = "Pedido " + numero + " - NF " + pacote["numero_nf"]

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

        executar(email, senha, sku, pacote)
