import json
import time
import requests
import fcntl
import tempfile

from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "instance/tiny_config.json"
TOKENS = BASE / "instance/tiny_tokens.json"
LOCK = BASE / "instance/tiny.lock"

AUTH = "https://accounts.tiny.com.br/realms/tiny/protocol/openid-connect"
API = "https://api.tiny.com.br/public-api/v3"


def salvar_tokens(dados):
    dados["expires_at"] = time.time() + int(dados["expires_in"])

    with tempfile.NamedTemporaryFile(
        mode="w", dir=TOKENS.parent, delete=False
    ) as arquivo:
        json.dump(dados, arquivo, indent=2)
        temporario = Path(arquivo.name)

    temporario.replace(TOKENS)


def obter_token(forcar=False):
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        cfg = json.loads(CONFIG.read_text())
        tokens = json.loads(TOKENS.read_text())

        if not forcar and tokens.get("expires_at", 0) > time.time() + 120:
            return tokens["access_token"]

        resposta = requests.post(
            AUTH + "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "refresh_token": tokens["refresh_token"]
            },
            timeout=30
        )

        if not resposta.ok:
            raise RuntimeError(
                f"Erro ao renovar token: HTTP {resposta.status_code}"
            )

        novos = resposta.json()
        novos.setdefault("refresh_token", tokens["refresh_token"])

        salvar_tokens(novos)

        return novos["access_token"]


def consultar(endpoint, params=None):
    token = obter_token()

    resposta = requests.get(
        API + endpoint,
        headers={"Authorization": "Bearer " + token},
        params=params,
        timeout=30
    )

    if resposta.status_code == 401:
        token = obter_token(forcar=True)

        resposta = requests.get(
            API + endpoint,
            headers={"Authorization": "Bearer " + token},
            params=params,
            timeout=30
        )

    resposta.raise_for_status()

    return resposta.json()
