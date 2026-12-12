import json, sqlite3, time, os, tempfile, fcntl, unicodedata
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal
from collections import Counter, defaultdict
from contextlib import closing

BASE = Path(__file__).resolve().parent
PASTA = BASE / 'instance'
SNAP = PASTA / 'separacao_painel.json'
PEDIR = PASTA / 'separacao_painel.solicitar'
ESTADO = PASTA / 'separacao_painel.estado.json'
TZ = ZoneInfo('America/Sao_Paulo')

def agora(): return datetime.now(TZ)
def ler(p): return json.loads(p.read_text())
def salvar(p, obj):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=p.parent, delete=False) as f:
        nome = f.name
        try: json.dump(obj, f, ensure_ascii=False); f.flush(); os.fsync(f.fileno())
        except BaseException: os.unlink(nome); raise
    os.replace(nome, p)

def norm(s):
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD', str(s or '').casefold()) if not unicodedata.combining(c)).split())

def dia(s):
    s = str(s)
    try:
        d = datetime.fromisoformat(s)
        return (d.astimezone(TZ) if d.tzinfo else d).date()
    except ValueError: return datetime.strptime(s[:10], '%d/%m/%Y').date()

def quantidade(v):
    n = Decimal(str(v))
    if not n.is_finite() or n <= 0 or n != n.to_integral_value(): raise ValueError('Quantidade invalida')
    return n

def gerar(usar_reserva=False):
    from estoque_depositos import estoque_por_deposito
    from pedidos import STATUS
    cfg = ler(PASTA / 'piloto_shopmix.json')
    cat = ler(PASTA / 'produtos_autorizados.json')
    if cfg.get('operacao_liberada') is True and cfg.get('pedido_corte')!=20262: raise RuntimeError('Corte de producao divergente')
    habilitados = set(cfg['produtos_habilitados'])
    prods = {str(p['produto_id']):p for p in cat['produtos'] if p['sku_tiny'] in habilitados}
    if len(prods) != len(habilitados) or {p['sku_tiny'] for p in prods.values()} != habilitados: raise RuntimeError('Catalogo ambiguo')
    corte = dia(cfg['data_corte'])
    saldos = {}; estoque=[]; erros=[]
    for pid,p in prods.items():
        try:
            s = estoque_por_deposito(int(pid))
            saldos[pid] = s.copy()
            estoque.append({'sku':p['sku_tiny'], **{k:str(s[k]) for k in ('geral','shopmix','reserva')}})
        except Exception as e:
            erros.append(f"{p['sku_tiny']}: {type(e).__name__}")
            estoque.append({'sku':p['sku_tiny'],'geral':'—','shopmix':'—','reserva':'—'})
        time.sleep(3)
    with closing(sqlite3.connect(f'file:{PASTA / "zetro.db"}?mode=ro',uri=True,timeout=10)) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        pedidos=db.execute('''SELECT p.id,p.numero,p.marketplace,p.data_pedido,p.situacao,p.nota_fiscal,
          EXISTS(SELECT 1 FROM exp_itens x WHERE x.pedido_id=p.id) AS tem_expedicao,
          EXISTS(SELECT 1 FROM etiquetas_nf x WHERE x.pedido_id=p.id) AS tem_etiqueta
          FROM pedidos p WHERE p.status_logistico='Aguardando' ORDER BY p.data_pedido,p.id''').fetchall()
        itens=defaultdict(list)
        for i in db.execute('''SELECT i.pedido_id,i.produto_id,i.sku,i.descricao,i.quantidade FROM itens_fiscais i JOIN pedidos p ON p.id=i.pedido_id WHERE p.status_logistico='Aguardando' '''):
            itens[i['pedido_id']].append(dict(i))
        vinculos=dict(db.execute('SELECT sku_tiny,sku_shopmix FROM vinculos_shopmix').fetchall())
    linhas=[]; excluidos=Counter()
    # Status local do Tiny: desconhecidos ficam em pendencia, nunca como candidatos.
    permitidos={'aprovado','faturado','preparando envio','preparando para envio','pronto para envio','pronto para enviar','aguardando envio','pronto envio','preparacao de envio'}
    encerrados={'cancelado','cancelada','enviado','enviada','entregue','nao entregue','dados incompletos','postado','postada','em aberto','aberto'}
    def classificar(p,st,its):
        if st not in permitidos: return 'PENDENCIA','Situação Tiny não validada'
        if not p['nota_fiscal'] or not its: return 'PENDENCIA','Sem NF ou itens fiscais'
        qs=defaultdict(Decimal)
        for i in its:
            if not i['produto_id']: return 'PENDENCIA','Item sem ID fiscal'
            qs[str(i['produto_id'])]+=quantidade(i['quantidade'])
        data=dia(p['data_pedido'])
        if cfg.get('operacao_liberada') is True and (data < corte or (data == corte and (not str(p['numero']).isdigit() or int(p['numero']) < 20262))): return 'PROPRIA','Anterior ao marco da producao; nao automatizar'
        ids=set(qs); piloto=ids & prods.keys()
        # A Reserva é opcional e limitada aos cinco produtos consultados.
        if usar_reserva and ids and piloto == ids and all(pid in saldos for pid in qs) and all(saldos[pid]['reserva'] >= q for pid,q in qs.items()):
            for pid,q in qs.items(): saldos[pid]['reserva']-=q
            return 'RESERVA','Expedição própria opcional; saldo virtual da Reserva, conferir baixa da NF'
        if data < corte: return 'PROPRIA','Anterior à data de corte; conferir baixa e postagem'
        if not piloto: return 'PROPRIA','Fora dos produtos habilitados; saldo local não consultado'
        if piloto != ids: return 'PENDENCIA','Pedido com produtos de locais potencialmente diferentes'
        if any(pid not in saldos for pid in qs): return 'PENDENCIA','Falha na consulta de estoque por depósito'
        if any(not vinculos.get(prods[pid]['sku_tiny']) for pid in qs): return 'PENDENCIA','SKU sem vínculo Shop Mix'
        if all(saldos[pid]['shopmix'] >= q for pid,q in qs.items()):
            for pid,q in qs.items(): saldos[pid]['shopmix']-=q
            return 'SHOP MIX','Candidato; baixa da NF e disponibilidade no BOX ainda a validar'
        if all(saldos[pid]['geral'] >= q for pid,q in qs.items()):
            for pid,q in qs.items(): saldos[pid]['geral']-=q
            return 'PROPRIA','Saldo Shop Mix insuficiente; sugestão Geral, conferir baixa da NF'
        return 'PENDENCIA','Saldo insuficiente ou baixa anterior da NF a conferir'
    for p in pedidos:
        st_nome=STATUS.get(p['situacao'], STATUS.get(str(p['situacao']),STATUS.get(int(p['situacao']) if str(p['situacao']).isdigit() else -1,'Desconhecido')))
        st=norm(st_nome)
        if p['tem_expedicao'] or p['tem_etiqueta']:
            excluidos['Já registrado em expedição/etiqueta']+=1; continue
        if st in encerrados:
            excluidos[str(st_nome)]+=1; continue
        its=itens[p['id']]
        try: dest,motivo=classificar(p,st,its)
        except (ValueError,ArithmeticError,TypeError): dest,motivo='PENDENCIA','Data ou quantidade inválida'
        linhas.append({'pedido_id':str(p['id']),'nota_id':str(p['nota_fiscal']),'numero':str(p['numero']),'marketplace':p['marketplace'],'data':p['data_pedido'],'situacao':str(st_nome),'destino':dest,'motivo':motivo,'itens':[{'produto_id':str(i['produto_id']), 'sku':prods.get(str(i['produto_id']),{}).get('sku_tiny',i['sku']), 'descricao':i['descricao'], 'qtd':str(i['quantidade'])} for i in its]})
    from conferencia_painel import anotar
    conferencia=anotar(linhas, set(prods), cfg['depositos'])
    return {'conferencia':conferencia,'usar_reserva':bool(usar_reserva),'atualizado':agora().isoformat(),'corte':corte.strftime('%d/%m/%Y'),'estoque':estoque,'linhas':linhas,'contagem':dict(Counter(x['destino'] for x in linhas)),'excluidos':dict(excluidos),'erros':erros}

def worker():
    with (PASTA/'separacao_painel.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: return
        if not PEDIR.exists(): return
        salvar(ESTADO,{'estado':'Executando','hora':agora().isoformat()})
        try:
            modo=PEDIR.read_text().strip()
            PEDIR.unlink(missing_ok=True)
            if modo not in ('','normal','reserva'): raise ValueError('Modo invalido')
            dados=gerar(usar_reserva=modo=='reserva'); salvar(SNAP,dados)
            salvar(ESTADO,{'estado':'Concluído com alertas' if dados['erros'] else 'Concluído','hora':agora().isoformat()})
            print('Classificação salva:',len(dados['linhas']),flush=True)
        except Exception as e:
            salvar(ESTADO,{'estado':'Erro','hora':agora().isoformat(),'erro':type(e).__name__})
            print('Falha:',type(e).__name__,flush=True)
            raise SystemExit(1)

def registrar(app, csrf_token, validar_csrf):
    from flask import render_template,request,session,redirect,url_for,abort
    from fila_piloto import registrar_fila, resumo_fila
    registrar_fila(app, csrf_token, validar_csrf)
    @app.route('/separacao',methods=['GET','POST'])
    def separacao_painel():
        if 'usuario' not in session: return redirect(url_for('login'))
        if request.method=='POST':
            validar_csrf()
            # Pedido de atualização apenas; não executa API no Gunicorn.
            try:
                with (PASTA/'separacao_painel.lock').open('a') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    if not PEDIR.exists():
                        modo=request.form.get('modo','normal')
                        if modo not in ('normal','reserva'): abort(400)
                        fd=os.open(PEDIR,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                        with os.fdopen(fd,'w') as f: f.write(modo)
            except BlockingIOError: pass
            return redirect(url_for('separacao_painel'))
        dados=ler(SNAP) if SNAP.exists() else None
        estado=ler(ESTADO) if ESTADO.exists() else {'estado':'Ainda não atualizado'}
        if PEDIR.exists(): estado={'estado':'Na fila'}
        elif estado.get('estado')=='Executando':
            try:
                with (PASTA/'separacao_painel.lock').open('a') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    estado=ler(ESTADO) if ESTADO.exists() else estado
                    if estado.get('estado')=='Executando': estado={'estado':'Erro','erro':'Execução interrompida; atualize novamente'}
            except BlockingIOError: pass
        filtro=request.args.get('destino',''); busca=request.args.get('busca','').strip().casefold()
        if filtro not in ('','SHOP MIX','PROPRIA','RESERVA','PENDENCIA'): abort(400)
        linhas=[r for r in (dados or {}).get('linhas',[]) if (not filtro or r['destino']==filtro) and (not busca or busca in json.dumps(r,ensure_ascii=False).casefold())]
        total=len(linhas); paginas=max(1,(total+24)//25); pg=max(1,min(paginas,request.args.get('pagina',1,type=int)))
        antigo=not dados or agora()-datetime.fromisoformat(dados['atualizado'])>timedelta(minutes=15)
        return render_template('separacao_piloto.html',dados=dados,estado=estado,linhas=linhas[(pg-1)*25:pg*25],filtro=filtro,busca=busca,pg=pg,paginas=paginas,total=total,antigo=antigo,csrf=csrf_token(),fila=resumo_fila(dados),mensagem=request.args.get('fila',''))

if __name__=='__main__': worker()
