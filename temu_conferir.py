import sqlite3, fcntl, time
from pathlib import Path
from contextlib import closing
from datetime import datetime, timezone
from expedicao import v2
BASE=Path(__file__).resolve().parent/'instance'
def classificar(e):
    a=str(e.get('idAgrupamento','')).strip(); s=str(e.get('situacao','')).strip()
    if a.isdigit() and int(a)>0 and s=='1': return 'expedidos'
    if a=='0' and s=='0': return 'pendentes'
    return 'conferir'
def main():
    with closing(sqlite3.connect(BASE/'zetro.db',timeout=15)) as c:
        c.row_factory=sqlite3.Row
        rows=c.execute("""SELECT p.id,p.numero,p.nota_fiscal FROM pedidos_operacionais p
          LEFT JOIN temu_expedicao_cache t ON t.pedido_id=CAST(p.id AS TEXT) AND t.nf=CAST(p.nota_fiscal AS TEXT)
          WHERE LOWER(TRIM(p.marketplace))='temu' AND CAST(p.situacao AS TEXT)='5'
            AND CAST(COALESCE(p.nota_fiscal,'') AS TEXT) NOT IN ('','0')
            AND (t.grupo IS NULL OR t.grupo!='expedidos')
            AND (t.consultado IS NULL OR t.consultado < datetime('now','-15 minutes'))
          ORDER BY COALESCE(t.consultado,''), p.data_pedido DESC,p.id DESC LIMIT 100""").fetchall()
        total={}; erros=0
        for p in rows:
            with (BASE/'auditoria_shopmix'/'robo.lock').open('a') as lock:
                try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    print('Producao ocupada; consultas restantes no proximo ciclo.',flush=True); break
                try:
                    e=v2(str(p['nota_fiscal'])); g=classificar(e)
                    a=str(e.get('idAgrupamento','')); s=str(e.get('situacao','')); erros=0
                except Exception as exc:
                    # Falha de consulta nunca significa expedido ou pendente.
                    print(f"{p['numero']} | consulta falhou: {type(exc).__name__}",flush=True)
                    g='conferir'; a=s=''; erros+=1
                c.execute("""INSERT INTO temu_expedicao_cache(pedido_id,nf,grupo,agrupamento,situacao,consultado)
                    VALUES(?,?,?,?,?,datetime('now')) ON CONFLICT(pedido_id,nf) DO UPDATE SET
                    grupo=excluded.grupo,agrupamento=excluded.agrupamento,situacao=excluded.situacao,consultado=excluded.consultado""",
                    (str(p['id']),str(p['nota_fiscal']),g,a,s)); c.commit()
                total[g]=total.get(g,0)+1
                print(f"{p['numero']} | {g} | agrupamento {a or '—'} | situacao {s or '—'}",flush=True)
            if erros>=3:
                print('Tres falhas consecutivas; interrompendo consultas.',flush=True); break
            time.sleep(0.25)
        print('Temu | resumo:',total,flush=True)
if __name__=='__main__': main()
