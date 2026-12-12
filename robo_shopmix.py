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

                registrar("Clicando no Prep Center")

                try:
                    prep.click(timeout=15000)

                except TimeoutError:
                    if not modal.is_visible():
                        raise

                    fechar_aviso()
                    prep.click(timeout=15000)

                registrar("Clique realizado", pagina)

                campo = pagina.get_by_role(
                    "textbox",
                    name="Buscar produtos..."
                )

                campo.wait_for(
                    state="visible",
                    timeout=30000
                )

                registrar("Prep Center acessado", pagina)

            except Exception as erro:
                registrar(
                    "Falha na navegacao",
                    pagina
                )
                print(str(erro), flush=True)
                raise

            campo.fill(sku)

            registrar("SKU informado: " + sku, pagina)

            pagina.get_by_role(
                "button",
                name=re.compile(r"Buscar\s*$")
            ).click()

            try:
                pagina.wait_for_load_state(
                    "networkidle", timeout=8000
                )
            except TimeoutError:
                pass

            registrar(
                "Pesquisa executada - conferir resultado",
                pagina
            )

            registrar(
                "Simulacao encerrada sem realizar compra"
            )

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
    sku = input("SKU para teste: ").strip()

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
