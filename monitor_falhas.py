
import sqlite3
import subprocess
import json
from pathlib import Path
from contextlib import closing

BASE = Path(__file__).resolve().parent


def jobs_atrasados(db):
    return db.execute("""
        SELECT id, tipo, status,
               CAST((
                   julianday('now') -
                   julianday(CASE
                       WHEN status='Pendente' THEN criado_em
                       ELSE COALESCE(iniciado_em, criado_em)
                   END)
               ) * 1440 AS INTEGER) AS minutos
        FROM jobs
        WHERE status IN ('Pendente', 'Executando')
          AND (
              julianday('now') -
              julianday(CASE
                  WHEN status='Pendente' THEN criado_em
                  ELSE COALESCE(iniciado_em, criado_em)
              END)
          ) * 1440 > CASE
              WHEN status='Pendente' THEN 5
              ELSE 15
          END
        ORDER BY id
    """).fetchall()



def navegador_playwright(executavel, argumentos):
    caminho = Path(executavel)

    return (
        "ms-playwright" in caminho.parts
        and caminho.name in (
            "chrome", "chromium", "chromium-browser",
            "headless_shell", "chrome-headless-shell"
        )
        and not any(
            a.startswith(b"--type=")
            for a in argumentos
        )
    )


def coletar_playwright():
    import os

    falhas = {}
    uptime = float(
        Path("/proc/uptime").read_text().split()[0]
    )
    ticks = os.sysconf("SC_CLK_TCK")

    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue

        try:
            if proc.stat().st_uid != os.getuid():
                continue

            exe = os.readlink(proc / "exe")

            args = (
                (proc / "cmdline").read_bytes()
                .split(bytes([0]))
            )

            if not navegador_playwright(exe, args):
                continue

            campos = (
                (proc / "stat").read_text()
                .rsplit(")", 1)[1].split()
            )

            inicio = int(campos[19])
            idade = uptime - inicio / ticks

            if idade >= 1800:
                chave = (
                    f"playwright:{proc.name}:{inicio}"
                )

                falhas[chave] = (
                    f"Playwright: PID {proc.name} "
                    f"ativo ha {int(idade/60)} minutos. "
                    "Verificar possivel processo abandonado."
                )

        except (FileNotFoundError, ProcessLookupError,
                PermissionError, ValueError, IndexError):
            continue

    return falhas



def baixas_pendentes(db):
    falhas = {}

    registros = db.execute("""
        SELECT nf, estado,
               (julianday('now') -
                julianday(atualizado)) * 1440
        FROM baixas
        WHERE estado IN (
            'ENVIANDO',
            'INCERTO_NAO_REPETIR',
            'RESPOSTA_NAO_OK_REVISAR',
            'BAIXA_CONFIRMADA_RESERVA_PENDENTE'
        )
    """).fetchall()

    mensagens = {
        "ENVIANDO":
            "CRITICO: Baixa possivelmente interrompida. Nao repetir.",
        "INCERTO_NAO_REPETIR":
            "CRITICO: Resultado incerto. Nao repetir.",
        "RESPOSTA_NAO_OK_REVISAR":
            "CRITICO: Resposta inesperada do Tiny. Revisar.",
        "BAIXA_CONFIRMADA_RESERVA_PENDENTE":
            "ATENCAO: Baixa confirmada. Conferir reserva comercial."
    }

    for nf, estado, minutos in registros:
        if estado == "ENVIANDO":
            if minutos is not None and 0 <= minutos < 5:
                continue

        falhas[f"estoque:{nf}:{estado}"] = (
            f"NF ID {nf} | {mensagens[estado]}"
        )

    return falhas


def coletar_estoque():
    banco = BASE / "instance" / "baixas_shopmix_homologacao.db"

    if not banco.exists():
        return {"monitor:estoque_ausente": "Banco ainda inexistente"}

    with closing(sqlite3.connect(
        banco.as_uri() + "?mode=ro",
        uri=True, timeout=2
    )) as db:
        return baixas_pendentes(db)


def coletar_falhas():
    falhas = {}
    falhas.update(coletar_estoque())

    banco = BASE / "instance" / "zetro.db"

    with closing(sqlite3.connect(
        banco.as_uri() + "?mode=ro",
        uri=True, timeout=2
    )) as db:
        for jid, tipo, status, minutos in jobs_atrasados(db):
            falhas[f"job:{jid}:{status}"] = (
                f"Job {jid} | {tipo} | {status} "
                f"ha {minutos} minutos"
            )


    try:
        resultado = subprocess.run(
            ["journalctl", "-u", "zetro.service",
             "--since", "10 minutes ago",
             "--grep=WORKER TIMEOUT",
             "-n", "3",
             "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            timeout=15
        )

        sem_registros = (
            resultado.returncode == 1
            and resultado.stdout.strip() in (
                "", "-- No entries --"
            )
            and not resultado.stderr.strip()
        )

        if resultado.returncode == 0 or sem_registros:
            total = resultado.stdout.count("WORKER TIMEOUT")

            if total >= 3:
                falhas["gunicorn"] = (
                    "Gunicorn: pelo menos 3 timeouts em 10 minutos"
                )
        else:
            falhas["monitor:gunicorn"] = (
                "Consulta dos logs do Gunicorn indisponivel"
            )

    except (subprocess.TimeoutExpired, OSError):
        falhas["monitor:gunicorn"] = (
            "Monitoramento do Gunicorn indisponivel"
        )

    for servico in (
        "zetro-jobs.service",
        "zetro-sync.service",
        "zetro-separacao.service"
    ):
        r = subprocess.run(
            ["systemctl", "show", servico,
             "-p", "ActiveState", "--value"],
            capture_output=True, text=True,
            timeout=3, check=True
        )

        if r.stdout.strip() == "failed":
            falhas[servico] = f"Servico com falha: {servico}"

    falhas.update(coletar_playwright())
    return falhas


def avaliar_falhas(falhas, estado):
    anteriores = estado.get("falhas_operacionais", {})

    if falhas.pop("monitor:estoque_ausente", None):
        pendentes = {
            k: v for k, v in anteriores.items()
            if k.startswith("estoque:")
        }
        falhas.update(pendentes)

        if pendentes:
            falhas["monitor:estoque"] = (
                "Banco de auditoria de baixas indisponivel"
            )

    alertas = []

    if "monitor:gunicorn" in falhas:
        if "gunicorn" in anteriores:
            falhas["gunicorn"] = anteriores["gunicorn"]


    for chave, mensagem in falhas.items():
        if chave not in anteriores:
            alertas.append("ALERTA: " + mensagem)

    for chave, mensagem in anteriores.items():
        if chave not in falhas:
            alertas.append(
                "FORA DO CRITERIO DE ALERTA: " + mensagem
            )

    estado["falhas_operacionais"] = falhas

    return alertas


def teste():
    estado = {}

    falha = {"job:1:Pendente": "Job pendente"}

    assert len(avaliar_falhas(falha, estado)) == 1
    print("OK: Nova falha identificada")

    assert avaliar_falhas(falha, estado) == []
    print("OK: Alerta duplicado bloqueado")

    assert len(avaliar_falhas({}, estado)) == 1
    print("OK: Saida da condicao de alerta")

    assert len(avaliar_falhas(falha, estado)) == 1
    print("OK: Nova ocorrencia notificada")

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE jobs (
                id INTEGER, tipo TEXT, status TEXT,
                criado_em TEXT, iniciado_em TEXT
            );

            INSERT INTO jobs VALUES
                (1,'sync','Pendente',
                 datetime('now','-6 minutes'),NULL),
                (2,'expedicao','Executando',
                 datetime('now','-20 minutes'),
                 datetime('now','-16 minutes')),
                (3,'sync','Pendente',
                 datetime('now','-1 minute'),NULL);
        """)

        assert {r[0] for r in jobs_atrasados(db)} == {1,2}

    print("OK: Identificacao de jobs atrasados")
    print("5/5 testes aprovados.")


if __name__ == "__main__":
    import sys

    if "--teste" in sys.argv:
        teste()
    else:
        print(json.dumps(
            coletar_falhas(),
            indent=2,
            ensure_ascii=False
        ))
