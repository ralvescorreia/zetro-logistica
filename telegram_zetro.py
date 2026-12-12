import json
import os
import secrets
import requests

from pathlib import Path
from getpass import getpass

CONFIG = Path(__file__).resolve().parent / "instance/telegram_config.json"


def api(token, metodo, dados=None):
    try:
        resposta = requests.post(
            f"https://api.telegram.org/bot{token}/{metodo}",
            json=dados or {},
            timeout=20
        )

        resultado = resposta.json()

        if not resultado.get("ok"):
            raise RuntimeError(
                f"Telegram recusou a operacao: HTTP {resposta.status_code}"
            )

        return resultado["result"]

    except requests.RequestException:
        raise RuntimeError("Falha de conexao com Telegram") from None



def _filtrar_alerta(texto):
    import re
    import time
    import sqlite3
    import unicodedata
    from pathlib import Path
    from contextlib import closing

    def norm(v):
        return ''.join(
            c for c in unicodedata.normalize('NFKD',v)
            if not unicodedata.combining(c)
        ).casefold()

    texto = str(texto)
    msg = norm(texto)
    linhas = texto.splitlines()

    # 1. Falhas de qualquer etapa da producao Shop Mix.
    if msg.startswith('zetro | falha\npedido:'):
        return (
            'ZETRO | FALHA SHOP MIX\n'
            + '\n'.join(linhas[1:])
        )


    # ALERTA FINANCEIRO REATIVADO
    if msg.startswith('zetro | saldo shop mix baixo'):
        return texto

    # 2. Somente sobrecarga real de recursos da VPS.
    if not msg.startswith('zetro | monitoramento vps'):
        return None

    corpo = '\n'.join(linhas[1:])
    motivo = norm(corpo).strip()

    if not motivo.startswith('alerta:'):
        return None

    if any(x in motivo for x in (
        'indisponivel',
        'fora do criterio',
        'normalizado'
    )):
        return None

    recursos = {
        'RAM': r'\bram\b|\bmemoria\b',
        'CPU': r'\bcpu\b|\bprocessador\b|load average',
        'SWAP': r'\bswap\b',
        'DISCO': r'\bdisco\b|filesystem|armazenamento'
    }

    encontrados = [
        nome for nome, padrao in recursos.items()
        if re.search(padrao, motivo)
    ]

    if not encontrados:
        return None

    # Evitar repeticoes do mesmo recurso durante uma hora.
    arquivo = (
        Path(__file__).resolve().parent
        / 'instance' / 'telegram_alertas.db'
    )

    permitidos = []

    try:
        with closing(sqlite3.connect(
            arquivo, timeout=5
        )) as db, db:

            db.execute("""
                CREATE TABLE IF NOT EXISTS limites (
                    recurso TEXT PRIMARY KEY,
                    ultimo INTEGER NOT NULL
                )
            """)

            agora = int(time.time())

            for recurso in encontrados:
                r = db.execute("""
                    INSERT INTO limites VALUES (?,?)
                    ON CONFLICT(recurso) DO UPDATE SET
                        ultimo=excluded.ultimo
                    WHERE limites.ultimo <= ?
                """, (recurso, agora, agora-3600))

                if r.rowcount:
                    permitidos.append(recurso)

    except sqlite3.Error:
        # Falha no controle local nao oculta alerta critico.
        permitidos = encontrados

    if not permitidos:
        return None

    return (
        'ZETRO | SERVIDOR NO LIMITE\n'
        + 'Recurso: ' + ', '.join(permitidos)
        + '\n' + corpo
    )


def avisar(texto):
    texto = _filtrar_alerta(texto)

    if texto is None:
        print('Telegram: notificacao filtrada', flush=True)
        return True


    config = json.loads(CONFIG.read_text())

    return api(
        config["token"],
        "sendMessage",
        {
            "chat_id": config["chat_id"],
            "text": texto
        }
    )


def configurar():
    token = getpass("Cole o NOVO token do Telegram: ").strip()

    bot = api(token, "getMe")

    codigo = "ZETRO-" + secrets.token_hex(4)

    print("Seu bot: @" + bot["username"])
    print("Abra a conversa privada com o bot.")
    print("Pressione Iniciar e envie este codigo:")
    print(codigo)

    input("Depois de enviar, pressione Enter aqui: ")

    updates = api(token, "getUpdates")

    chats = set()

    for update in updates:
        msg = update.get("message", {})
        chat = msg.get("chat", {})

        if (
            chat.get("type") == "private"
            and msg.get("text") == codigo
        ):
            chats.add(chat["id"])

    if len(chats) != 1:
        raise RuntimeError(
            "Chat privado nao confirmado. Repita a configuracao."
        )

    chat_id = chats.pop()

    api(token, "sendMessage", {
        "chat_id": chat_id,
        "text": "✅ ZETRO: Telegram conectado com sucesso!\n"
                "Modo de operacao: SIMULACAO.\n"
                "Nenhuma compra automatica habilitada."
    })

    CONFIG.parent.mkdir(exist_ok=True)

    temporario = CONFIG.with_suffix(".tmp")

    fd = os.open(
        temporario,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600
    )

    with os.fdopen(fd, "w") as arquivo:
        os.fchmod(arquivo.fileno(), 0o600)
        json.dump({
            "token": token,
            "chat_id": chat_id
        }, arquivo)

    os.replace(temporario, CONFIG)

    print("Telegram configurado com sucesso!")


if __name__ == "__main__":
    configurar()
