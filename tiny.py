import json
import secrets
import time
import requests

from pathlib import Path
from urllib.parse import urlencode
from flask import Blueprint, session, redirect, request, abort

tiny = Blueprint("tiny", __name__)

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "instance/tiny_config.json"
TOKENS = BASE / "instance/tiny_tokens.json"

AUTH = "https://accounts.tiny.com.br/realms/tiny/protocol/openid-connect"
API = "https://api.tiny.com.br/public-api/v3"

def config():
    return json.loads(CONFIG.read_text())

@tiny.route("/tiny/conectar")
def conectar():
    if "usuario" not in session:
        return redirect("/login")

    cfg = config()
    state = secrets.token_urlsafe(32)
    session["tiny_state"] = state

    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "scope": "openid",
        "state": state
    }

    return redirect(AUTH + "/auth?" + urlencode(params))

@tiny.route("/tiny/callback")
def callback():
    if "usuario" not in session:
        return redirect("/login")

    state = session.pop("tiny_state", "")
    recebido = request.args.get("state", "")

    if not state or not secrets.compare_digest(
        state.encode(), recebido.encode()
    ):
        abort(400, "Autorizacao invalida.")

    code = request.args.get("code")

    if not code:
        return "Autorizacao nao concedida.", 400

    cfg = config()

    try:
        resposta = requests.post(
            AUTH + "/token",
            data={
                "grant_type": "authorization_code",
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": cfg["redirect_uri"],
                "code": code
            },
            timeout=30
        )
    except requests.RequestException:
        return "Falha de comunicacao com o Tiny.", 502

    if not resposta.ok:
        return f"Erro de autenticacao Tiny: {resposta.status_code}", 502

    dados = resposta.json()

    if not dados.get("access_token"):
        return "Token nao recebido.", 502

    dados["expires_at"] = time.time() + dados.get("expires_in", 0)

    temporario = TOKENS.with_suffix(".tmp")
    temporario.touch(mode=0o600, exist_ok=True)
    temporario.chmod(0o600)
    temporario.write_text(json.dumps(dados, indent=2))
    temporario.replace(TOKENS)

    return redirect("/tiny/teste")

@tiny.route("/tiny/teste")
def teste():
    if "usuario" not in session:
        return redirect("/login")

    if not TOKENS.exists():
        return redirect("/tiny/conectar")

    token = json.loads(TOKENS.read_text())

    try:
        resposta = requests.get(
            API + "/pedidos",
            headers={
                "Authorization": "Bearer " + token["access_token"]
            },
            params={"limit": 5, "offset": 0},
            timeout=30
        )
    except requests.RequestException:
        return "Falha de comunicacao com o Tiny.", 502

    if not resposta.ok:
        return f"Erro na consulta: {resposta.status_code}", 502

    return """
    <body style="background:#0f172a;color:white;
    font-family:Arial;padding:40px">
    <h1>ZETRO | Integracao Tiny</h1>
    <h2 style="color:#4ade80">Conectado com sucesso!</h2>
    <p>Consulta de pedidos realizada com sucesso.</p>
    <p>API V3 - Comunicacao direta via Python.</p>
    <a href="/" style="color:#60a5fa">Voltar ao painel</a>
    </body>
    """
