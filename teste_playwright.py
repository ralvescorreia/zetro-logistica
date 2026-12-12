from playwright.sync_api import sync_playwright
import subprocess

with sync_playwright() as p:
    navegador = p.chromium.launch(headless=True)

    try:
        pagina = navegador.new_page()

        pagina.goto("https://example.com", timeout=60000)

        print("Titulo:", pagina.title())
        print("Playwright funcionando corretamente")

        print("\n===== CONSUMO DE MEMORIA =====")
        subprocess.run(["free", "-h"])

    finally:
        navegador.close()

print("Navegador encerrado")
