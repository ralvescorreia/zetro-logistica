import sqlite3
import fcntl
from pathlib import Path
from contextlib import closing

DB = Path(__file__).resolve().parent / "instance/zetro.db"

def conectar():
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn

def inicializar():
    with closing(conectar()) as conn, conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo TEXT NOT NULL,
            status TEXT NOT NULL,
            criado_em TEXT DEFAULT CURRENT_TIMESTAMP,
            iniciado_em TEXT,
            finalizado_em TEXT,
            mensagem TEXT
        );

        CREATE UNIQUE INDEX IF NOT EXISTS job_ativo
        ON jobs(tipo)
        WHERE status IN ('Pendente', 'Executando');
        """)

def solicitar_sincronizacao():
    inicializar()

    with closing(conectar()) as conn, conn:
        conn.execute("""
            INSERT OR IGNORE INTO jobs (tipo, status)
            VALUES ('tiny_sync', 'Pendente')
        """)

def solicitar_sincronizacao_producao():
    inicializar()
    with closing(conectar()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            INSERT OR IGNORE INTO jobs(tipo,status)
            VALUES ('tiny_sync_producao','Pendente')
        """)
        return conn.execute("""
            SELECT id FROM jobs
            WHERE tipo='tiny_sync_producao'
            AND status IN ('Pendente','Executando')
            ORDER BY id DESC LIMIT 1
        """).fetchone()[0]


def ultimo_job():
    inicializar()

    with closing(conectar()) as conn:
        linha = conn.execute("""
            SELECT * FROM jobs
            WHERE tipo = 'tiny_sync'
            ORDER BY id DESC LIMIT 1
        """).fetchone()

        return dict(linha) if linha else None


def notificar_resultado(job, status, mensagem):
    import re

    falhas = re.search(
        r"(\d+) exigem conferencia/etiquetas",
        str(mensagem)
    )

    parcial = (
        job["tipo"] == "expedicao"
        and falhas is not None
        and int(falhas.group(1)) > 0
    )

    if status != "Erro" and not parcial:
        return

    try:
        from telegram_zetro import avisar

        with closing(conectar()) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS job_alertas (
                    job_id INTEGER PRIMARY KEY,
                    tentativa_em TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur = conn.execute("""
                INSERT OR IGNORE INTO job_alertas (job_id)
                VALUES (?)
            """, (job["id"],))

            if cur.rowcount != 1:
                return

        titulo = (
            "FALHA PARCIAL" if parcial else "ERRO"
        )

        detalhe = (
            mensagem if parcial
            else str(mensagem)[:100]
        )

        texto = (
            f"ZETRO | {titulo}\n"
            f"Job: {job['id']}\n"
            f"Tarefa: {job['tipo']}\n"
            f"Resultado: {detalhe}\n"
            "Verifique a Central Logistica."
        )

        avisar(texto)

    except Exception as erro:
        print("Falha no alerta Telegram:",
              type(erro).__name__)


def _recuperar_interrompidos():
    inicializar()

    with closing(conectar()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")

        conn.execute("""
            UPDATE jobs
            SET status='Erro',
                mensagem='Execucao anterior interrompida',
                finalizado_em=CURRENT_TIMESTAMP
            WHERE status='Executando'
        """)

def _executar_um():
    with closing(conectar()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")

        job = conn.execute("""
            SELECT * FROM jobs
            WHERE status='Pendente'
            ORDER BY
                CASE WHEN tipo='expedicao' THEN 0 ELSE 1 END,
                id
            LIMIT 1
        """).fetchone()

        if not job:
            return False

        conn.execute("""
            UPDATE jobs SET status='Executando',
            iniciado_em=CURRENT_TIMESTAMP
            WHERE id=?
        """, (job["id"],))

    try:
        if job["tipo"] == "expedicao":
            from expedicao import executar_job
            mensagem = executar_job(job["id"])
        elif job["tipo"] in ("tiny_sync", "tiny_sync_producao"):
            from sincronizacao import sincronizar_recentes
            total = sincronizar_recentes(dias=1, incremental=True) if job["tipo"] == "tiny_sync_producao" else sincronizar_recentes()
            mensagem = f"{total} pedidos sincronizados"
        else:
            raise RuntimeError("Tipo de job desconhecido")

        status = "Concluido"

    except Exception as erro:
        status = "Erro"
        mensagem = type(erro).__name__
        print("Falha no job:", mensagem)

    with closing(conectar()) as conn, conn:
        conn.execute("""
            UPDATE jobs
            SET status=?, mensagem=?,
                finalizado_em=CURRENT_TIMESTAMP
            WHERE id=?
        """, (status, mensagem, job["id"]))

    notificar_resultado(job, status, mensagem)
    return True


def executar():
    with (DB.parent / 'jobs_executor.lock').open('a') as trava:
        try:
            fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Executor de jobs ocupado', flush=True)
            return

        _recuperar_interrompidos()

        for _ in range(10):
            if not _executar_um():
                break

if __name__ == "__main__":
    executar()
