import requests
import json
from pathlib import Path
from tiny_client import obter_token, API

ID_GRUPO = 742464619

pasta = Path("instance/etiquetas")
pasta.mkdir(mode=0o700, exist_ok=True)

resposta = requests.get(
    API + f"/expedicao/{ID_GRUPO}/etiquetas",
    headers={
        "Authorization": "Bearer " + obter_token()
    },
    timeout=90
)

print("HTTP:", resposta.status_code)
print("Content-Type:", resposta.headers.get("Content-Type"))

resposta.raise_for_status()

if resposta.content.startswith(b"%PDF-"):
    arquivo = pasta / f"{ID_GRUPO}.pdf"
    arquivo.write_bytes(resposta.content)
    arquivo.chmod(0o600)

    print("Etiqueta PDF recebida")
    print("Arquivo:", arquivo)

else:
    dados = resposta.json()

    arquivo = pasta / f"{ID_GRUPO}.json"

    arquivo.write_text(json.dumps(
        dados, ensure_ascii=False, indent=2
    ))

    arquivo.chmod(0o600)

    def mostrar(obj, nivel=0):
        espaco = "  " * nivel

        if isinstance(obj, dict):
            for k, v in obj.items():
                print(espaco, k, ":", type(v).__name__)
                if isinstance(v, (dict, list)):
                    mostrar(v, nivel + 1)

        elif isinstance(obj, list):
            print(espaco, "Quantidade:", len(obj))
            if obj:
                mostrar(obj[0], nivel + 1)

    mostrar(dados)

    print("Resposta salva:", arquivo)

