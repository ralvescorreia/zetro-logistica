import json, sqlite3, hashlib, fcntl
from pathlib import Path
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PASTA=Path(__file__).resolve().parent/'instance'
TZ=ZoneInfo('America/Sao_Paulo')

def chave(dados):
    return hashlib.sha256(json.dumps(dados,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def conectar():
    db=sqlite3.connect(PASTA/'fila_piloto_teste.db',timeout=10)
    db.row_factory=sqlite3.Row
    esquema="""CREATE TABLE fila_teste(
        pedido_id TEXT PRIMARY KEY, numero TEXT NOT NULL, nota_id TEXT NOT NULL,
        destino TEXT NOT NULL CHECK(destino IN ('SHOP MIX','PROPRIA','RESERVA')),
        snapshot TEXT NOT NULL, usuario TEXT NOT NULL, registrado TEXT NOT NULL)"""
    try:
        db.execute('BEGIN IMMEDIATE')
        atual=db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='fila_teste'").fetchone()
        if not atual:
            db.execute(esquema)
        elif "'RESERVA'" not in atual['sql']:
            db.execute('ALTER TABLE fila_teste RENAME TO fila_teste_anterior')
            db.execute(esquema)
            db.execute('INSERT INTO fila_teste SELECT pedido_id,numero,nota_id,destino,snapshot,usuario,registrado FROM fila_teste_anterior')
            db.execute('DROP TABLE fila_teste_anterior')
        db.commit()
        return db
    except BaseException:
        db.rollback(); db.close(); raise

def resumo_fila(dados):
    pronto=bool(dados) and not dados.get('erros') and all(r.get('pedido_id') and r.get('nota_id') for r in dados.get('linhas',[]) if r['destino'] in ('SHOP MIX','PROPRIA','RESERVA'))
    k=chave(dados) if dados else ''
    with closing(conectar()) as db:
        totais=dict(db.execute('SELECT destino,count(*) FROM fila_teste WHERE snapshot=? GROUP BY destino',(k,)).fetchall())
    return {'pronta':pronto,'chave':k,'shopmix':totais.get('SHOP MIX',0),'propria':totais.get('PROPRIA',0),'reserva':totais.get('RESERVA',0)}

def registrar_fila(app, csrf_token, validar_csrf):
    from flask import request, session, redirect, url_for, abort, render_template_string
    from painel_piloto import ler, SNAP, ESTADO, PEDIR, norm
    @app.post('/separacao/fila-teste')
    def fila_piloto_acao():
        if 'usuario' not in session: return redirect(url_for('login'))
        validar_csrf()
        def voltar(msg): return redirect(url_for('separacao_painel',fila=msg))
        try:
            with (PASTA/'separacao_painel.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                cfg=ler(PASTA/'piloto_shopmix.json')
                if cfg.get('operacao_liberada') is not False: return voltar('Fila exclusiva de simulação. Operação bloqueada aqui.')
                if not SNAP.exists() or PEDIR.exists() or not ESTADO.exists(): return voltar('Atualize a classificação.')
                dados=ler(SNAP); estado=ler(ESTADO)
                k=chave(dados)
                if k!=request.form.get('snapshot') or estado.get('estado')!='Concluído' or dados.get('erros') or datetime.now(TZ)-datetime.fromisoformat(dados['atualizado'])>timedelta(minutes=15): return voltar('Consulta antiga ou incompleta. Atualize a classificação.')
                acao=request.form.get('acao')
                if acao=='limpar':
                    with closing(conectar()) as db, db: db.execute('DELETE FROM fila_teste WHERE snapshot=?',(k,))
                    return voltar('Seleção de teste desta consulta removida.')
                dest=request.form.get('destino')
                if acao!='registrar' or dest not in ('SHOP MIX','PROPRIA','RESERVA'): abort(400)
                if dest=='RESERVA' and dados.get('usar_reserva') is not True: return voltar('Selecione Utilizar Reserva antes.')
                linhas=[r for r in dados['linhas'] if r['destino']==dest]
                if not linhas or not all(r.get('pedido_id') and r.get('nota_id') for r in linhas): return voltar('Sem candidatos ou consulta de versão anterior. Atualize.')
                if len({r['pedido_id'] for r in linhas})!=len(linhas): return voltar('Pedidos ambíguos. Nada registrado.')
                from pedidos import STATUS
                permitidos={'aprovado','faturado','preparando envio','preparando para envio','pronto para envio','pronto para enviar','aguardando envio','pronto envio','preparacao de envio'}
                # Conferência local; não substitui a situação atual do marketplace ou a NF.
                with closing(sqlite3.connect(f'file:{PASTA / "zetro.db"}?mode=ro',uri=True,timeout=10)) as origem:
                    origem.row_factory=sqlite3.Row
                    origem.execute('BEGIN')
                    for r in linhas:
                        p=origem.execute('''SELECT id,numero,nota_fiscal,situacao,status_logistico,
                        EXISTS(SELECT 1 FROM exp_itens x WHERE x.pedido_id=p.id) AS expedido,
                        EXISTS(SELECT 1 FROM etiquetas_nf x WHERE x.pedido_id=p.id) AS etiqueta
                        FROM pedidos p WHERE id=?''',(r['pedido_id'],)).fetchone()
                        if not p or str(p['nota_fiscal'])!=r['nota_id'] or str(p['numero'])!=r['numero'] or p['status_logistico']!='Aguardando' or p['expedido'] or p['etiqueta']: return voltar('Pedido mudou desde a consulta. Atualize; nada registrado.')
                        s=p['situacao']; nome=STATUS.get(s,STATUS.get(str(s),STATUS.get(int(s) if str(s).isdigit() else -1,'Desconhecido')))
                        if norm(nome) not in permitidos: return voltar('Situação do pedido mudou. Atualize.')
                with closing(conectar()) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    total=0
                    for r in linhas:
                        cur=db.execute('''INSERT INTO fila_teste(pedido_id,numero,nota_id,destino,snapshot,usuario,registrado) VALUES(?,?,?,?,?,?,?)
                         ON CONFLICT(pedido_id) DO UPDATE SET numero=excluded.numero,nota_id=excluded.nota_id,destino=excluded.destino,snapshot=excluded.snapshot,usuario=excluded.usuario,registrado=excluded.registrado WHERE fila_teste.snapshot<>excluded.snapshot OR fila_teste.destino<>excluded.destino''',(r['pedido_id'],r['numero'],r['nota_id'],dest,k,str(session['usuario']),datetime.now(TZ).isoformat()))
                        total+=cur.rowcount
                return voltar(f'{total} registros novos ou atualizados; {len(linhas)-total} já registrados. Somente teste, nenhum envio.')
        except BlockingIOError: return voltar('Classificação em andamento. Recarregue após terminar.')
    @app.get('/separacao/fila-teste')
    def fila_piloto_pagina():
        if 'usuario' not in session: return redirect(url_for('login'))
        with closing(conectar()) as db:
            rows=db.execute('SELECT * FROM fila_teste ORDER BY registrado DESC,numero LIMIT 500').fetchall()
        return render_template_string("""<!doctype html><html lang=pt-BR><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>ZETRO - Fila de teste</title><style>body{background:#0f172a;color:#e2e8f0;font:15px Arial;padding:20px}a{color:#93c5fd}table{border-collapse:collapse;width:100%}td,th{padding:10px;border-bottom:1px solid #334155;text-align:left}.scroll{overflow:auto}</style><a href='/separacao'>Voltar à separação</a><h1>Fila de teste</h1><p>Últimos registros por pedido (até 500). Não autoriza envio e não será usada para compras reais. Uma atualização pode substituir a seleção anterior do mesmo pedido.</p><div class=scroll><table><tr><th>Pedido</th><th>Destino</th><th>Registro</th><th>Usuário</th></tr>{% for r in rows %}<tr><td>{{r.numero}}</td><td>{{r.destino}}</td><td>{{r.registrado[:19]}}</td><td>{{r.usuario}}</td></tr>{% else %}<tr><td colspan=4>Nenhum registro</td></tr>{% endfor %}</table></div></html>""",rows=rows)
