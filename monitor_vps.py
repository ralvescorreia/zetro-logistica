
import json
import time
import shutil
import argparse
import subprocess
import fcntl
from pathlib import Path

BASE = Path(__file__).resolve().parent
ESTADO = BASE / "instance" / "monitor_vps.json"

REGRAS = {
    "CPU": (85, 5),
    "RAM": (85, 5),
    "SWAP": (80, 5),
    "DISCO": (85, 5),
    "ZETRO": (0, 2)
}


def cpu():
    def leitura():
        campos = Path("/proc/stat").read_text()
        v = list(map(int, campos.splitlines()[0].split()[1:9]))
        return sum(v), v[3] + v[4]

    t1, i1 = leitura()
    time.sleep(1)
    t2, i2 = leitura()

    return round(100 * (1 - (i2-i1)/(t2-t1)), 1)


def coletar():
    mem = {}

    for linha in Path("/proc/meminfo").read_text().splitlines():
        chave, valor = linha.split(":", 1)
        mem[chave] = int(valor.split()[0])

    ram = 100 * (
        1 - mem["MemAvailable"] / mem["MemTotal"]
    )

    swap = 100 * (
        1 - mem["SwapFree"] / mem["SwapTotal"]
    ) if mem["SwapTotal"] else 0

    disco = shutil.disk_usage("/")

    servico = subprocess.run(
        ["systemctl", "is-active", "zetro.service"],
        capture_output=True,
        text=True,
        timeout=5
    ).stdout.strip()

    if not servico:
        raise RuntimeError("Estado do servico indisponivel")

    return {
        "CPU": cpu(),
        "RAM": round(ram, 1),
        "SWAP": round(swap, 1),
        "DISCO": round(100*disco.used/disco.total, 1),
        "ZETRO": 0 if servico == "active" else 1
    }


def avaliar(dados, estado):
    alertas = []

    for nome, valor in dados.items():
        limite, persistencia = REGRAS[nome]

        s = estado.setdefault(nome, {
            "falhas": 0,
            "normais": 0,
            "alertado": False
        })

        if valor > limite:
            s["falhas"] += 1
            s["normais"] = 0

            if (s["falhas"] >= persistencia
                    and not s["alertado"]):

                s["alertado"] = True

                detalhe = (
                    "Servico inativo" if nome == "ZETRO"
                    else f"{valor}%"
                )

                alertas.append(
                    f"ALERTA: {nome} - {detalhe}"
                )

        else:
            s["falhas"] = 0
            s["normais"] += 1

            if s["alertado"] and s["normais"] >= 2:
                s["alertado"] = False
                alertas.append(f"NORMALIZADO: {nome}")

    return alertas



def salvar_historico(dados, caminho=None, instante=None):
    import sqlite3
    from contextlib import closing

    banco = caminho or (
        BASE / "instance" / "monitor_historico.db"
    )

    agora = time.time() if instante is None else instante
    minuto = int(agora // 60) * 60
    corte = minuto - 7 * 86400

    with closing(sqlite3.connect(banco, timeout=2)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS medicoes (
                horario INTEGER PRIMARY KEY,
                cpu REAL,
                ram REAL,
                swap REAL,
                disco REAL,
                zetro INTEGER
            )
        """)

        db.execute("""
            INSERT OR REPLACE INTO medicoes
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            minuto,
            dados["CPU"],
            dados["RAM"],
            dados["SWAP"],
            dados["DISCO"],
            dados["ZETRO"]
        ))

        db.execute(
            "DELETE FROM medicoes WHERE horario <= ?",
            (corte,)
        )


def monitorar():
    trava = ESTADO.with_suffix(".lock")

    with trava.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        dados = coletar()

        estado = json.loads(
            ESTADO.read_text()
        ) if ESTADO.exists() else {}

        alertas = avaliar(dados, estado)

        try:
            from monitor_falhas import (
                coletar_falhas, avaliar_falhas
            )

            falhas = coletar_falhas()
            alertas.extend(avaliar_falhas(falhas, estado))

            if estado.pop("monitor_falhas_indisponivel", False):
                alertas.append(
                    "NORMALIZADO: Consulta de falhas operacionais"
                )

        except Exception as erro:
            print("Falha na consulta operacional:",
                  type(erro).__name__)

            if not estado.get("monitor_falhas_indisponivel"):
                alertas.append(
                    "ALERTA: Consulta de falhas operacionais indisponivel"
                )

            estado["monitor_falhas_indisponivel"] = True


        temporario = ESTADO.with_suffix(".tmp")
        temporario.write_text(
            json.dumps(estado, indent=2)
        )
        temporario.replace(ESTADO)


        snapshot = BASE / "instance" / "monitor_snapshot.json"
        tmp = snapshot.with_suffix(".tmp")

        tmp.write_text(json.dumps({
            "atualizado": time.time(),
            "indicadores": dados
        }, indent=2))

        tmp.replace(snapshot)


        try:
            salvar_historico(dados)
        except Exception as erro:
            print("Falha no historico:",
                  type(erro).__name__)

        print(dados)

        if alertas:
            from telegram_zetro import avisar

            try:
                avisar(
                    "ZETRO | Monitoramento VPS\n\n"
                    + "\n".join(alertas)
                )
            except Exception as erro:
                print("Falha no Telegram:",
                      type(erro).__name__)


def teste():
    estado = {}

    for _ in range(4):
        assert avaliar({"CPU": 95}, estado) == []

    assert len(avaliar({"CPU": 95}, estado)) == 1
    print("OK: Alerta persistente")

    assert avaliar({"CPU": 95}, estado) == []
    print("OK: Alerta duplicado bloqueado")

    assert avaliar({"CPU": 20}, estado) == []
    assert avaliar({"CPU": 20}, estado) == [
        "NORMALIZADO: CPU"
    ]
    print("OK: Alerta de normalizacao")

    assert avaliar({"ZETRO": 1}, estado) == []
    assert len(avaliar({"ZETRO": 1}, estado)) == 1
    print("OK: Servico inativo")

    print("4/4 testes aprovados.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    grupo = parser.add_mutually_exclusive_group(required=True)
    grupo.add_argument("--teste", action="store_true")
    grupo.add_argument("--consulta", action="store_true")
    grupo.add_argument("--monitorar", action="store_true")

    args = parser.parse_args()

    if args.teste:
        teste()
    elif args.consulta:
        print(json.dumps(coletar(), indent=2))
    elif args.monitorar:
        monitorar()
