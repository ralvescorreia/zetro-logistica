"""ZETRO: orquestrador de teste integrado, sem compra na Shop Mix."""
import argparse
import fcntl
import getpass
import hashlib
import json
import os
import re
import time
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
AUDITORIA = BASE / 'instance' / 'auditoria_shopmix'


class Auditoria:
    def __init__(self, numeros):
        self.id = str(uuid.uuid4())
        self.pasta = AUDITORIA / self.id
        self.pasta.mkdir(mode=0o700)
        self.dados = dict(id=self.id, sku='Lote: ' + ', '.join(numeros),
                          modo='Simulacao Shop Mix', status='Executando', etapas=[])
        self.salvar()

    def salvar(self):
        temp = self.pasta / 'log.tmp'
        temp.write_text(json.dumps(self.dados, ensure_ascii=False, indent=2))
        temp.replace(self.pasta / 'log.json')

    def log(self, msg, pagina=None):
        h = datetime.now(ZoneInfo('America/Sao_Paulo')).strftime('%d/%m/%Y %H:%M:%S')
        etapa = dict(horario=h, mensagem=msg, imagem=None)
        if pagina is not None and '/login' not in pagina.url:
            try:
                nome = f'{len(self.dados["etapas"])+1}.png'
                pagina.screenshot(path=str(self.pasta / nome), timeout=5000)
                etapa['imagem'] = nome
            except Exception:
                pass
        self.dados['etapas'].append(etapa)
        self.salvar()
        print(h, msg, flush=True)

    def encerrar(self, status):
        self.dados['status'] = status
        self.salvar()


def aguardar_job(jid, audit, limite=10800):
    from expedicao import linha
    inicio = time.monotonic()
    anterior = None
    while time.monotonic() - inicio < limite:
        j = linha('SELECT id,status,mensagem FROM jobs WHERE id=?', (jid,))
        if not j:
            raise RuntimeError('Job nao localizado')
        if j['status'] != anterior:
            audit.log(f'Job {jid}: {j["status"]}')
            anterior = j['status']
        if anterior == 'Concluido':
            return
        if anterior == 'Erro':
            raise RuntimeError(f'Job {jid} falhou; confira o painel, nao repita automaticamente')
        time.sleep(5)
    raise RuntimeError(f'Job {jid} ainda nao confirmado; nao foi cancelado')


def sincronizar(audit):
    from pedidos import conectar
    # Mesma fila e mesma chave unica usadas pelo agendador existente.
    with closing(conectar()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        c.execute("INSERT OR IGNORE INTO jobs(tipo,status) VALUES('tiny_sync','Pendente')")
        j = c.execute("SELECT id FROM jobs WHERE tipo='tiny_sync' AND status IN ('Pendente','Executando') ORDER BY id DESC LIMIT 1").fetchone()
        if not j:
            raise RuntimeError('Nao foi possivel enfileirar sincronizacao')
        jid = j['id']
    aguardar_job(jid, audit)


def localizar(numeros):
    from expedicao import linhas
    pedidos = []
    for numero in numeros:
        r = linhas('''SELECT p.*, e.pedido_id AS reservado, e.estado AS estado_exp,
                        e.lote_id AS lote_exp, l.estado AS estado_lote
                 FROM pedidos_operacionais p LEFT JOIN exp_itens e ON e.pedido_id=p.id
                 LEFT JOIN exp_lotes l ON l.id=e.lote_id WHERE p.numero=?''', (numero,))
        if len(r) != 1:
            raise RuntimeError(f'Pedido {numero} ausente ou ambiguo no escopo operacional')
        pedidos.append(r[0])
    return pedidos


def planejar(pedidos, expedir, audit):
    from expedicao import linhas, DESTINOS
    novos = []
    for p in pedidos:
        n = p['numero']
        audit.log(f'Pedido {n} | {p["marketplace"]} | destino {p["destino_efetivo"]} | ZETRO {p["status_logistico"]}')
        if p['reservado'] is not None:
            if p['estado_exp'] != 'Concluido' or p['estado_lote'] not in ('Concluido','Etiquetas pendentes','Etiquetas OK'):
                raise RuntimeError(f'Pedido {n} tem tentativa anterior sem confirmacao; confira o Tiny')
            continue
        if not expedir:
            raise RuntimeError(f'Pedido {n} ainda nao expedido pelo sistema; use --expedir somente apos conferir')
        if (p['status_logistico'] != 'Aguardando' or p['destino_efetivo'] not in DESTINOS
                or str(p['situacao']) not in ('1','4','5','7')):
            raise RuntimeError(f'Pedido {n} nao elegivel; ajuste status/destino no painel')
        itens = linhas('''SELECT i.sku, i.produto_id, i.quantidade, v.sku_shopmix
                        FROM itens_fiscais i LEFT JOIN vinculos_shopmix v ON v.sku_tiny=TRIM(i.sku)
                        WHERE i.pedido_id=?''', (p['id'],))
        if not itens or any(not i['sku'] or not i['produto_id'] or not i['quantidade'] or i['quantidade']<=0 for i in itens):
            raise RuntimeError(f'Pedido {n} sem itens fiscais validos')
        if p['destino_efetivo']=='Shop Mix' and any(not i['sku_shopmix'] for i in itens):
            raise RuntimeError(f'Pedido {n} tem SKU sem vinculo Shop Mix; cadastre antes de expedir')
        novos.append(p['id'])
    return novos


def executar_expedicoes(novos, audit):
    from expedicao import solicitar
    if not novos:
        return
    print('\nATENCAO: esta etapa cria e conclui expedicoes REAIS no Tiny.')
    if input('Conferiu pedidos, etiquetas e destino? Digite EXPEDIR: ').strip() != 'EXPEDIR':
        raise RuntimeError('Expedicao nao autorizada')
    # Limite atual do modulo: 25 por job; 10 por agrupamento.
    for pos in range(0, len(novos), 25):
        jid = solicitar(novos[pos:pos+25], 'admin')
        aguardar_job(jid, audit)
        from expedicao import linhas
        r = linhas('SELECT estado FROM exp_itens WHERE job_id=?', (jid,))
        if not r or any(i['estado'] != 'Concluido' for i in r):
            raise RuntimeError(f'Job {jid} contem itens nao concluidos; confira antes de prosseguir')


def recuperar_etiquetas(pedidos, audit, permitir):
    from expedicao import novo_job, linha
    from pedidos import conectar
    for lid in sorted({p['lote_exp'] for p in pedidos if p['lote_exp'] is not None}):
        l = linha('SELECT estado FROM exp_lotes WHERE id=?', (lid,))
        sem_individual = any(not linha('''SELECT 1 FROM etiquetas_nf n JOIN exp_itens e
                 ON n.expedicao_id=e.expedicao_id AND n.lote_id=e.lote_id
                 AND n.nota_id=e.nota_id AND n.pedido_id=e.pedido_id WHERE e.pedido_id=?''', (p['id'],))
                 for p in pedidos if p['lote_exp']==lid)
        if l and l['estado']=='Etiquetas OK' and not sem_individual:
            continue
        if not permitir:
            audit.log(f'Lote {lid}: falta etiqueta individual; use --recuperar-etiquetas')
            continue
        with closing(conectar()) as c,c:
            c.execute('BEGIN IMMEDIATE')
            r=c.execute('SELECT estado FROM exp_lotes WHERE id=?',(lid,)).fetchone()
            if not r or r['estado'] not in ('Concluido','Etiquetas pendentes','Etiquetas OK'):
                raise RuntimeError(f'Lote {lid} nao liberado para recuperar etiquetas')
            jid=novo_job(c,'etiquetas',lid)
        aguardar_job(jid,audit)


def preparar_pacotes(numeros, audit):
    from preparar_shopmix import preparar
    pacotes = []
    erros = 0
    for numero in numeros:
        try:
            p = preparar(numero)
            audit.log(f'Pedido {numero} | NF {p["numero_nf"]} | PDF {p["nome_etiqueta"]} | {p["bytes"]} bytes')
            for item in p['produtos']:
                audit.log(f'SKU fiscal {item["sku"]} | Shop Mix {item["sku_shopmix"] or "sem vinculo"} | quantidade {item["quantidade"]}')
            pacotes.append(p)
        except Exception as e:
            erros += 1
            audit.log(f'Pedido {numero}: preparacao bloqueada ({type(e).__name__}); confira etiqueta PDF individual e NF')
    return pacotes, erros


def navegador(pacotes, audit, email, senha):
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={'width':1280,'height':800})
            pagina = ctx.new_page()
            pagina.set_default_timeout(30000)
            pagina.goto('https://app.gruposhopmix.com.br/login', timeout=60000)
            pagina.get_by_role('textbox',name='E-mail').fill(email)
            pagina.get_by_role('textbox',name='Senha').fill(senha)
            pagina.get_by_role('button',name='Entrar',exact=True).click()
            prep = pagina.get_by_role('link',name=re.compile(r'Prep Center\s*$'))
            prep.wait_for(state='visible')
            audit.log('Login realizado', pagina)
            modal = pagina.locator('#newsModal')

            def fechar_aviso():
                try:
                    modal.wait_for(state='visible',timeout=12000)
                except PWTimeout:
                    return
                modal.get_by_role('button',name='Close',exact=True).click(timeout=20000)
                modal.wait_for(state='hidden',timeout=20000)
                audit.log('Janela de noticias fechada',pagina)

            fechar_aviso()
            menu=pagina.get_by_role('link',name=re.compile(r'Pedido Manual\s*$'))
            try:
                menu.click(timeout=30000)
            except PWTimeout:
                if not modal.is_visible():
                    raise
                fechar_aviso()
                menu.click(timeout=30000)
            pagina.wait_for_load_state('domcontentloaded')
            audit.log('Pedido Manual acessado', pagina)
            # Contexto isolado: nao envia os PDFs a Shop Mix nem a outro servidor.
            offline = browser.new_context(offline=True)
            try:
                teste = offline.new_page()
                teste.set_content('<h1>ZETRO - teste interno, sem upload externo</h1><input type="file" accept=".pdf">')
                campo = teste.locator('input[type=file]')
                ok = 0
                for idx,p in enumerate(pacotes,1):
                    try:
                        audit.log(f'Processando {idx}/{len(pacotes)} | pedido {p["numero"]}')
                        caminho=Path(p['etiqueta'])
                        campo.set_input_files(str(caminho))
                        meta=campo.evaluate('el => ({nome:el.files[0].name,tamanho:el.files[0].size})')
                        if meta['nome']!=p['nome_etiqueta'] or meta['tamanho']!=p['bytes']:
                            raise RuntimeError('Metadados divergentes')
                        h=hashlib.sha256()
                        # Leitura em blocos: nao duplica todos os PDFs na RAM.
                        for pos in range(0,meta['tamanho'],65536):
                            b=campo.evaluate('''async (el, pos) => Array.from(new Uint8Array(await el.files[0].slice(pos,pos+65536).arrayBuffer()))''',pos)
                            h.update(bytes(b))
                        if h.hexdigest()!=p['sha256']:
                            raise RuntimeError('Hash divergente')
                        ok+=1
                        audit.log(f'NF {p["numero_nf"]}: PDF real carregado e hash confirmado (teste local)', teste)
                    except Exception as e:
                        audit.log(f'Pedido {p["numero"]}: falha de validacao ({type(e).__name__})')
                    finally:
                        campo.set_input_files([])
                return ok
            finally:
                offline.close()
        finally:
            browser.close()


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('pedidos',nargs='+',help='Numeros dos pedidos Tiny, de 1 a 50')
    ap.add_argument('--sincronizar',action='store_true',help='Solicitar sincronizacao real pelo job existente')
    ap.add_argument('--expedir',action='store_true',help='Permitir expedicao real de pedidos novos, apos confirmacao')
    ap.add_argument('--recuperar-etiquetas',action='store_true',help='Solicitar etiquetas de lotes concluidos')
    ap.add_argument('--somente-preparar',action='store_true',help='Validar dados e PDF sem abrir navegador')
    args=ap.parse_args()
    numeros=list(dict.fromkeys(args.pedidos))
    if not 1<=len(numeros)<=50 or any(not n.isdigit() for n in numeros):
        ap.error('Informe de 1 a 50 numeros de pedido')
    os.umask(0o077)
    AUDITORIA.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (AUDITORIA/'robo.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Outro robo em execucao')
        audit=Auditoria(numeros)
        try:
            audit.log('Teste integrado ZETRO; nenhum pedido sera enviado a Shop Mix')
            if args.sincronizar:
                sincronizar(audit)
            pedidos=localizar(numeros)
            novos=planejar(pedidos,args.expedir,audit)
            executar_expedicoes(novos,audit)
            pedidos=localizar(numeros)
            recuperar_etiquetas(pedidos,audit,args.recuperar_etiquetas or args.expedir)
            pacotes,erros=preparar_pacotes(numeros,audit)
            if not pacotes:
                raise RuntimeError('Nenhum PDF pronto; confira lotes e etiquetas')
            if args.somente_preparar:
                ok=len(pacotes)
            else:
                from credenciais_shopmix import obter_credenciais
                email, senha = obter_credenciais()
                ok=navegador(pacotes,audit,email,senha)
            audit.log(f'Resultado: {ok}/{len(numeros)} preparados/validados; nenhuma compra finalizada nem PDF enviado a Shop Mix')
            audit.encerrar('Concluido' if ok==len(numeros) and not erros else 'Erro')
            return 0 if ok==len(numeros) and not erros else 1
        except KeyboardInterrupt:
            audit.log('Teste interrompido. Jobs ja enfileirados podem continuar no systemd; confira antes de repetir.')
        except Exception as e:
            # Mensagens RuntimeError criadas neste modulo nao incluem credenciais.
            audit.log('Bloqueio: '+(str(e) if type(e) is RuntimeError else type(e).__name__))
        audit.encerrar('Erro')
        return 1


# --- Piloto assistido ZETRO 20261210: extensao do orquestrador existente ---
PILOTO_ALVOS = {'20262': ('760008042','760008044','757473210'),
                '20273': ('760014512','760014513','757473273'),
                '20275': ('760015170','760015171','757473210')}
PILOTO_DB = BASE/'instance'/'piloto_integrado_20261210.db'
PILOTO_USUARIO = 'piloto_zetro_20261210'

def piloto_exigir(cond, msg):
    if not cond: raise RuntimeError(msg)

def piloto_banco():
    import sqlite3
    db=sqlite3.connect(PILOTO_DB, timeout=10)
    db.execute('PRAGMA synchronous=FULL')
    db.execute('''CREATE TABLE IF NOT EXISTS piloto (numero TEXT PRIMARY KEY, nf TEXT NOT NULL UNIQUE,
        estado TEXT NOT NULL, ordem_shopmix TEXT UNIQUE, atualizado TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS eventos (id INTEGER PRIMARY KEY, numero TEXT, estado TEXT, detalhe TEXT, atualizado TEXT)''')
    db.commit(); return db

def piloto_estado(db, numero, estado, detalhe='', ordem=None):
    nf=PILOTO_ALVOS[numero][1]; agora=datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat()
    with db:
        db.execute('INSERT OR IGNORE INTO piloto VALUES (?,?,?,?,?)',(numero,nf,'INICIADO',None,agora))
        if ordem is None:
            db.execute('UPDATE piloto SET estado=?,atualizado=? WHERE numero=?',(estado,agora,numero))
        else:
            db.execute('UPDATE piloto SET estado=?,ordem_shopmix=?,atualizado=? WHERE numero=?',(estado,ordem,agora,numero))
        db.execute('INSERT INTO eventos(numero,estado,detalhe,atualizado) VALUES(?,?,?,?)',(numero,estado,detalhe,agora))
    print(numero, estado, detalhe, flush=True)

def piloto_atual(db,numero):
    row=db.execute('SELECT estado FROM piloto WHERE numero=?',(numero,)).fetchone()
    return row[0] if row else 'NOVO'

def piloto_comp_registro(nf):
    import sqlite3
    caminho=BASE/'instance'/'compensacoes_shopmix_homologacao.db'
    if not caminho.exists(): return None
    with closing(sqlite3.connect(f'file:{caminho}?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row
        row=c.execute('SELECT * FROM compensacoes WHERE nf=?',(nf,)).fetchone()
        return dict(row) if row else None

def exigir_piloto_expedicao(pid,nf,usuario=None,job=None):
    # Chamado APENAS nas duas guardas originais de Shop Mix. Fora do piloto, continua bloqueado.
    import sqlite3
    from baixa_shopmix import configuracao
    pid,nf=str(pid),str(nf)
    ns=[n for n,(p,f,_) in PILOTO_ALVOS.items() if (pid,nf)==(p,f)]
    piloto_exigir(len(ns)==1 and (usuario==PILOTO_USUARIO or (usuario is None and job is not None)),
                  'Shop Mix bloqueada fora do piloto autorizado')
    piloto_exigir(configuracao().get('operacao_liberada') is False,'Configuracao do piloto mudou')
    with closing(sqlite3.connect(f'file:{PILOTO_DB}?mode=ro',uri=True)) as c:
        r=c.execute('SELECT estado FROM piloto WHERE numero=? AND nf=?',(ns[0],nf)).fetchone()
    piloto_exigir(r==('EXPEDICAO_AUTORIZADA',),'Expedicao do piloto nao autorizada ou ja concluida')
    r=piloto_comp_registro(nf)
    piloto_exigir(r and r['estado']=='CONFIRMADA' and r['saida'] and r['entrada'] and r['saida']!=r['entrada'],
                  'Compensacao sem comprovacao persistida')
    if job is not None:
        with closing(sqlite3.connect(f'file:{BASE/"instance"/"zetro.db"}?mode=ro',uri=True)) as c:
            r=c.execute('SELECT 1 FROM exp_itens WHERE pedido_id=? AND nota_id=? AND job_id=? AND destino=?',
                        (pid,nf,job,'Shop Mix')).fetchone()
        piloto_exigir(r is not None,'Job de expedicao nao corresponde ao piloto')
        piloto_comprovar_compensacao(nf)

def piloto_comprovar_compensacao(nf):
    from decimal import Decimal
    import transferencia_shopmix_v2 as t
    from conferencia_estoque import analisar
    r=piloto_comp_registro(nf)
    piloto_exigir(r and r['estado']=='CONFIRMADA','Compensacao nao confirmada')
    p=json.loads(r['plano']); pid=p['produto']; q=Decimal(p['quantidade'])
    alvo=[v for v in PILOTO_ALVOS.values() if v[1]==nf]
    piloto_exigir(len(alvo)==1 and pid==alvo[0][2] and q==1,'Plano persistido diverge do piloto')
    logs=t.historico(pid); st,s,e,ids=analisar(nf,q,logs)
    piloto_exigir(st=='SAIDA_VINCULADA_COMPATIVEL' and s=={t.GERAL:q} and not e and sorted(ids)==p['ids_nf'], 'Baixa fiscal mudou')
    marcados=[m for m in logs if f'ZETRO-COMPENSACAO-NF-{nf}-' in str(m.get(p['campo_observacao'],''))]
    piloto_exigir(len(marcados)==2 and {str(m['id']) for m in marcados}=={str(r['saida']),str(r['entrada'])},'Marcadores duplicados ou divergentes')
    for tipo,campo,dep in [('S','saida',t.SHOP),('E','entrada',t.GERAL)]:
        matches=[m for m in logs if str(m['id'])==str(r[campo])]
        piloto_exigir(len(matches)==1,'Movimento de compensacao nao localizado')
        m=matches[0]; obs=str(m.get(p['campo_observacao'],''))
        piloto_exigir(str(m['idProduto'])==pid and str(m['idDeposito'])==dep and str(m['tipo']).upper()==tipo and Decimal(str(m['quantidade']))==q and Decimal(str(m['preco']))==Decimal(p['custo']) and obs in (t.ref(nf,tipo),f'ZETRO-COMPENSACAO-NF-{nf}-NATIVA'), 'Movimento de compensacao divergente')
    return p

def piloto_sem_movimento(p):
    from decimal import Decimal
    import transferencia_shopmix_v2 as t
    logs=t.historico(p['produto']); s=t.saldos(p['produto'])
    piloto_exigir(sorted(str(m['id']) for m in logs)==p['ids_antes'] and s=={k:Decimal(v) for k,v in p['saldos'].items()}, 'Historico/saldos mudaram: reconciliar, nao repetir')

def piloto_arquivar(c,r,motivo):
    c.execute('''CREATE TABLE IF NOT EXISTS tentativas_reconciliadas (id INTEGER PRIMARY KEY, nf TEXT, registro TEXT, motivo TEXT, atualizado TEXT)''')
    c.execute('INSERT INTO tentativas_reconciliadas(nf,registro,motivo,atualizado) VALUES(?,?,?,?)', (r['nf'],json.dumps(r,ensure_ascii=False),motivo,datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat()))

def piloto_nativa(c,p,r):
    from decimal import Decimal
    import transferencia_shopmix_v2 as t
    nf=p['nf']; pid=p['produto']; marcador=f'ZETRO-COMPENSACAO-NF-{nf}-NATIVA'
    piloto_sem_movimento(p)
    print(f'No Tiny, transfira 1 unidade de {p["sku"]} da Shop Mix para Geral. Valor 0. Observacao EXATA: {marcador}',flush=True)
    print('Antes de realizar: confira que nao existe requisicao anterior pendente e que nao houve outra compensacao.',flush=True)
    piloto_exigir(input(f'Digite NATIVA {nf} ANTES de confirmar no Tiny: ').strip()==f'NATIVA {nf}','Transferencia nativa nao autorizada')
    piloto_sem_movimento(p)
    with c:
        if r:
            piloto_arquivar(c,r,'Operador confirmou ausencia de compensacao anterior e escolheu transferencia nativa')
            cur=c.execute('UPDATE compensacoes SET estado=?,plano=?,atualizado=? WHERE nf=? AND estado=?',('NATIVA_AGUARDANDO',json.dumps(p),t.agora(),nf,r['estado']))
            piloto_exigir(cur.rowcount==1,'Auditoria mudou')
        else:
            c.execute('INSERT INTO compensacoes VALUES(?,?,?,?,?,?)',(nf,'NATIVA_AGUARDANDO',json.dumps(p),None,None,t.agora()))
    piloto_exigir(input('Apos confirmar a transferencia UMA VEZ no Tiny, digite CONFERIR: ').strip()=='CONFERIR','Movimentacao nativa pendente; nao repetir')
    logs=t.historico(pid); novos=[m for m in logs if str(m['id']) not in p['ids_antes']]
    piloto_exigir(len(novos)==2,'Quantidade de novos movimentos divergente; nao repetir')
    ids={}
    for tipo,dep in [('S',t.SHOP),('E',t.GERAL)]:
        m=[m for m in novos if str(m['tipo']).upper()==tipo and str(m['idDeposito'])==dep and str(m['idProduto'])==pid and Decimal(str(m['quantidade']))==Decimal(1) and str(m.get(p['campo_observacao'],''))==marcador and Decimal(str(m['preco']))==Decimal(0)]
        piloto_exigir(len(m)==1,'Movimento nativo nao comprovado; nao repetir')
        ids[tipo]=str(m[0]['id'])
    antes={k:Decimal(v) for k,v in p['saldos'].items()}; antes['shopmix']-=1; antes['geral']+=1
    piloto_exigir(t.saldos(pid)==antes,'Saldo apos transferencia diverge; nao repetir')
    with c:
        c.execute('UPDATE compensacoes SET estado=?,saida=?,entrada=?,atualizado=? WHERE nf=? AND estado=?',('CONFIRMADA',ids['S'],ids['E'],t.agora(),nf,'NATIVA_AGUARDANDO'))
    return 'CONFIRMADA'

def piloto_enviar(p,tipo,rejeicoes=None):
    # Mesmo contrato V3 do executor anterior, agora com evidencia do HTTP e erro.
    import requests
    from decimal import Decimal
    from tiny_client import obter_token, API
    import transferencia_shopmix_v2 as t
    token=obter_token(); url=API.rstrip('/')+'/estoque/'+p['produto']
    piloto_exigir(url=='https://api.tiny.com.br/public-api/v3/estoque/'+p['produto'],'Base API inesperada')
    body={'tipo':tipo,'quantidade':p['quantidade'],'precoUnitario':float(Decimal(p['custo'])), 'deposito':{'id':int(t.SHOP if tipo=='S' else t.GERAL)},'data':datetime.now(ZoneInfo('America/Sao_Paulo')).date().isoformat(),'observacoes':t.ref(p['nf'],tipo)}
    def log(d):
        with (BASE/'instance'/'compensacao_api_audit.jsonl').open('a',encoding='utf-8') as f:
            f.write(json.dumps(d,ensure_ascii=False)+'\n'); f.flush(); os.fsync(f.fileno())
        print(d,flush=True)
    meta={'nf':p['nf'],'tipo':tipo,'data':datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat()}
    log({**meta,'fase':'POST_INICIADO','payload':body})
    time.sleep(3)
    try:
        with requests.post(url,json=body,headers={'Authorization':'Bearer '+token},timeout=(15,60),allow_redirects=False) as r:
            try: ret=r.json()
            except ValueError: ret={}
            # Nunca grava headers, token, URL assinada ou resposta bruta.
            info={k:ret[k] for k in ('mensagem','message','detalhes','error','idLancamento') if isinstance(ret,dict) and k in ret}
            msg=json.dumps(info,ensure_ascii=False).replace(token,'[OCULTO]')[:2000]
            log({**meta,'fase':'RESPOSTA','http':r.status_code,'detalhe':msg})
            if rejeicoes is not None and tipo=='S' and r.status_code in (400,401,403,404,422): rejeicoes.append(r.status_code)
            piloto_exigir(r.status_code==200,'HTTP '+str(r.status_code))
            return ret['idLancamento']
    except Exception as exc:
        log({**meta,'fase':'FALHA','classe':type(exc).__name__}); raise

def piloto_compensar(nf, modo_kwai):
    import transferencia_shopmix_v2 as t
    r=piloto_comp_registro(nf)
    if r and r['estado']=='CONFIRMADA': return piloto_comprovar_compensacao(nf)
    p=t.preparar(nf); p['custo']='0'
    with (BASE/'instance'/'transferencia_shopmix.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with closing(t.banco(BASE/'instance'/'compensacoes_shopmix_homologacao.db')) as c:
            # Verifica a linha novamente sob a trava, inclusive se outro executor concluiu.
            piloto_exigir(piloto_comp_registro(nf)==r,'Auditoria mudou durante a preparacao')
            recente=t.preparar(nf); recente['custo']='0'
            piloto_exigir(recente==p,'Plano mudou antes da escrita; nao executar')
            piloto_exigir(not c.execute("SELECT 1 FROM compensacoes WHERE nf!=? AND estado!='CONFIRMADA' LIMIT 1",(nf,)).fetchone(),'Outra compensacao pendente')
            rearmado=False
            if r:
                piloto_exigir(nf=='760008044' and r['estado']=='SAIDA_INCERTA_NAO_REPETIR' and not r['saida'] and not r['entrada'] and modo_kwai in ('nativa','api'), 'Tentativa anterior incerta. Nao repetir automaticamente.')
                anterior=json.loads(r['plano'])
                piloto_exigir(anterior['ids_antes']==p['ids_antes'] and anterior['saldos']==p['saldos'] and anterior['ids_nf']==p['ids_nf'],'Estado do Kwai mudou desde a tentativa anterior')
                if modo_kwai=='nativa':
                    piloto_nativa(c,p,r)
                    return piloto_comprovar_compensacao(nf)
                piloto_sem_movimento(p)
                print('Kwai: historico e saldos permanecem iguais, mas a resposta original nao foi registrada. Confira no ERP que nao existe movimento anterior ou requisicao pendente. Rearmar UMA VEZ preserva a auditoria anterior.',flush=True)
                piloto_exigir(input(f'Digite REARMAR {nf} apos essa verificacao: ').strip()==f'REARMAR {nf}','Nova tentativa nao autorizada')
                piloto_sem_movimento(p)
                with c:
                    c.execute('BEGIN IMMEDIATE')
                    piloto_exigir(not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tentativas_reconciliadas'").fetchone() or not c.execute('SELECT 1 FROM tentativas_reconciliadas WHERE nf=?',(nf,)).fetchone(),'Kwai ja teve uma recuperacao; nao repetir')
                    piloto_arquivar(c,r,'Operador reconciliou sem movimentos visiveis; rearmamento unico')
                    cur=c.execute('UPDATE compensacoes SET estado=?,atualizado=? WHERE nf=? AND estado=?',('REARMADA_SEM_MOVIMENTO',t.agora(),nf,r['estado']))
                    piloto_exigir(cur.rowcount==1,'Estado mudou')
                rearmado=True
            # Uma escrita por etapa, mesmo executor, agora com resposta HTTP registrada.
            rejeicoes=[]
            result=t.executar(c,p,lambda p,tipo:piloto_enviar(p,tipo,rejeicoes),t.verificar_real,rearmado=rearmado)
            if result!='CONFIRMADA':
                rr=piloto_comp_registro(nf)
                if rejeicoes and result=='SAIDA_INCERTA_NAO_REPETIR' and rr and not rr['saida'] and not rr['entrada']:
                    # Somente resposta HTTP de rejeicao registrada e ausencia de efeitos; nao repete API.
                    print('API rejeitou a saida (HTTP '+str(rejeicoes[-1])+'). Alternativa assistida: transferencia nativa; confira primeiro a ausencia de requisicao pendente.',flush=True)
                    piloto_nativa(c,p,rr)
                else:
                    raise RuntimeError(f'Compensacao {nf}: {result}; conferir compensacao_api_audit.jsonl. Nao repetir.')
    return piloto_comprovar_compensacao(nf)

def piloto_expedir(numero,audit,db):
    from expedicao import solicitar, linhas
    p=localizar([numero])[0]
    if p['reservado'] is None:
        planejar([p],True,audit)
        jid=solicitar([p['id']],PILOTO_USUARIO)
        aguardar_job(jid,audit)
        r=linhas('SELECT estado FROM exp_itens WHERE job_id=?',(jid,))
        piloto_exigir(len(r)==1 and r[0]['estado']=='Concluido','Job sem expedicao confirmada')
    else:
        planejar([p],False,audit) # so aceita expedicao anterior comprovadamente concluida
    p=localizar([numero])[0]
    recuperar_etiquetas([p],audit,True)
    pacotes,erros=preparar_pacotes([numero],audit)
    piloto_exigir(not erros and len(pacotes)==1,'Etiqueta ou pacote nao confirmado')
    piloto_estado(db,numero,'ETIQUETA_PRONTA')
    return pacotes[0]

def piloto_preco(page):
    from decimal import Decimal
    loc=page.get_by_text(re.compile(r'^\s*Custo Total\s*:?\s*(?:R\$\s*[\d.]+,\d{2})?\s*$',re.I))
    piloto_exigir(loc.count()==1 and loc.is_visible(),'Custo Total nao identificado de modo unico')
    for n in (0,1,2,3):
        txt=(loc if n==0 else loc.locator('xpath='+'/'.join(['..']*n))).inner_text(timeout=5000)
        valores=re.findall(r'R\$\s*([\d.]+,\d{2})(?!\d)',txt)
        if len(valores)==1: return Decimal(valores[0].replace('.','').replace(',','.'))
        if len(valores)>1: break
    raise RuntimeError('Valor total nao confirmado; compra bloqueada')

def piloto_compra(numero,pacote,sess,audit,db,teto):
    from resiliencia_shopmix import unico,sitio
    estado=piloto_atual(db,numero)
    piloto_exigir(estado=='ETIQUETA_PRONTA','Compra nao autorizada neste estado')
    nf=PILOTO_ALVOS[numero][1]; referencia=f'ZETRO-PILOTO-NF-{nf}'
    sess.processar(pacote,audit.log)
    p=sess.pagina
    piloto_exigir(sitio(p),'Site inesperado')
    nota=p.locator('textarea:visible')
    piloto_exigir(unico(nota) and nota.evaluate('e=>{for(let p=e.parentElement,n=0;p&&n<4;p=p.parentElement,n++)if(/observa[cç][oõ]es do pedido/i.test(p.innerText))return true;return false;}'),'Campo de observacao do pedido nao comprovado')
    nota.fill(referencia); piloto_exigir(nota.input_value()==referencia,'Referencia nao registrada')
    preco=piloto_preco(p); piloto_exigir(preco>0 and preco<=teto,'Custo acima do teto ou invalido')
    botao=p.get_by_role('button',name=re.compile(r'Finalizar Compra',re.I))
    piloto_exigir(unico(botao) and botao.is_enabled(),'Botao Finalizar Compra nao comprovado')
    audit.log(f'Compra {numero} | {referencia} | R$ {preco} | quantidade 1',p)
    # Persistir ANTES do primeiro clique: se o site mudar, nao repetir nem o primeiro.
    piloto_estado(db,numero,'COMPRA_ENVIANDO',f'{referencia} | R$ {preco}')
    botao.click(timeout=20000)
    aviso=p.get_by_text('Deseja realmente comprar?',exact=True)
    aviso.wait_for(state='visible',timeout=20000)
    confirmar=p.get_by_role('button',name='Sim, comprar!',exact=True)
    piloto_exigir(unico(aviso) and unico(confirmar) and confirmar.is_enabled(),'Confirmacao financeira nao comprovada')
    audit.log('Modal financeiro confirmado; clique unico',p)
    confirmar.click(timeout=20000)
    # A navegacao, sozinha, nao comprova a compra. Aguardamos evidencia operacional humana.
    p.wait_for_load_state('domcontentloaded',timeout=30000)
    audit.log('Clique financeiro realizado. Conferir pedido remoto e etiqueta antes de registrar sucesso.',p)
    print(f'Na Shop Mix, confira Todos os Pedidos. Identifique a compra por {referencia}, etiqueta/rastreio da NF, SKU, quantidade e valor; confirme pagamento. NAO compre novamente.',flush=True)
    ordem=input('ID da compra confirmado no portal (vazio interrompe sem repetir): ').strip()
    piloto_exigir(ordem.isdigit() and int(ordem)>0,'Compra incerta. Nao repetir.')
    piloto_exigir(input(f'Digite CONFERI {ordem} apos validar a identidade e pagamento: ').strip()==f'CONFERI {ordem}','Compra nao reconciliada. Nao repetir.')
    piloto_estado(db,numero,'COMPRA_CONFIRMADA_MANUAL',referencia,ordem)
    # Conferencia posterior sem repetir a compra, mesmo se o historico tiver mudado.
    import transferencia_shopmix_v2 as t
    comp=piloto_comprovar_compensacao(nf)
    audit.log(f'Conferencia final NF {nf}: compensacao persistida; saldos atuais {t.saldos(comp["produto"])}')

def piloto_main(argv):
    from decimal import Decimal
    from baixa_shopmix import configuracao
    from resiliencia_shopmix import Sessao
    from credenciais_shopmix import obter_credenciais
    import transferencia_shopmix_v2 as t
    a=argparse.ArgumentParser(description='Piloto assistido de producao, tres pedidos fixos')
    a.add_argument('pedidos',nargs='+'); a.add_argument('--executar',action='store_true'); a.add_argument('--teto',type=Decimal); g=a.add_mutually_exclusive_group(); g.add_argument('--kwai-nativa',action='store_true'); g.add_argument('--kwai-api-rearmar',action='store_true')
    args=a.parse_args(argv)
    piloto_exigir(args.pedidos==list(PILOTO_ALVOS),'Informe exatamente 20262 20273 20275, nesta ordem')
    piloto_exigir(configuracao().get('operacao_liberada') is False,'Operacao global precisa permanecer bloqueada')
    os.umask(0o077); AUDITORIA.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (AUDITORIA/'robo.lock').open('a') as lock, closing(piloto_banco()) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        audit=Auditoria(args.pedidos); audit.dados['modo']='Piloto assistido de producao'; audit.salvar()
        sess=None
        try:
            ps=localizar(args.pedidos)
            for p in ps:
                n=str(p['numero']); pid,nf,_=PILOTO_ALVOS[n]; atual=piloto_atual(db,n)
                piloto_exigir(str(p['id'])==pid and str(p['nota_fiscal'])==nf and p['destino_efetivo']=='Shop Mix',f'{n}: dados ou destino divergentes')
                piloto_exigir(atual!='COMPRA_ENVIANDO',f'{n}: compra incerta. Nao repetir')
                if atual=='COMPRA_CONFIRMADA_MANUAL':
                    piloto_comprovar_compensacao(nf)
                    continue
                planejar([p],True,audit)
                r=piloto_comp_registro(nf)
                if r and r['estado']=='CONFIRMADA': piloto_comprovar_compensacao(nf)
                else:
                    if r: piloto_exigir(n=='20262' and r['estado']=='SAIDA_INCERTA_NAO_REPETIR' and not r['saida'] and not r['entrada'],'Compensacao incerta; revisar')
                    pl=t.preparar(nf)
                    audit.log(f'{n}: SKU {pl["sku"]}, saldos {pl["saldos"]}, baixas {pl["datas_baixa_nf"]}')
            if not args.executar:
                audit.log('Preflight concluido. Nenhuma escrita remota.'); audit.encerrar('Concluido'); return 0
            piloto_exigir(args.teto is not None and args.teto.is_finite() and args.teto>0,'Informe teto unitario aprovado')
            piloto_exigir(args.kwai_nativa or args.kwai_api_rearmar or not (piloto_comp_registro('760008044') or {}).get('estado','').startswith('SAIDA_INCERTA'),'Kwai tem tentativa incerta: escolha --kwai-api-rearmar ou --kwai-nativa somente apos conferir ausencia de movimento pendente')
            print(f'Tres pedidos reais; teto R$ {args.teto} por pedido. A operacao geral permanece bloqueada.')
            print('Confirme: todos nao enviados/nem comprados; SKU/BOX e reservas conferidos; Shopee e Temu posteriores as 09h, Kwai excecao; custo de compensacao zero; nenhuma outra movimentacao em curso.')
            piloto_exigir(input('Digite PILOTO 20262 20273 20275 para autorizar: ').strip()=='PILOTO 20262 20273 20275','Piloto nao autorizado')
            email,senha=obter_credenciais(); piloto_exigir(bool(email and senha),'Credenciais Shop Mix indisponiveis'); sess=Sessao(email,senha)
            for n in args.pedidos:
                atual=piloto_atual(db,n)
                if atual=='COMPRA_CONFIRMADA_MANUAL': continue
                comp=piloto_compensar(PILOTO_ALVOS[n][1],'nativa' if args.kwai_nativa else ('api' if args.kwai_api_rearmar else ''))
                piloto_estado(db,n,'EXPEDICAO_AUTORIZADA')
                pacote=piloto_expedir(n,audit,db)
                # Confirmar que a preparacao fiscal permaneceu vinculada ao piloto.
                piloto_exigir(str(pacote['numero'])==n and len(pacote['produtos'])==1 and str(pacote['produtos'][0]['sku'])==comp['sku'] and str(pacote['produtos'][0]['sku_shopmix'])==comp['sku_shopmix'] and Decimal(str(pacote['produtos'][0]['quantidade']))==1,'Pacote divergente')
                piloto_compra(n,pacote,sess,audit,db,args.teto)
            audit.encerrar('Concluido'); print('PILOTO CONCLUIDO: tres compras confirmadas pelo operador. Automacao global continua bloqueada.'); return 0
        except BaseException as exc:
            audit.log('PILOTO INTERROMPIDO: '+(str(exc) if type(exc) is RuntimeError else type(exc).__name__))
            audit.encerrar('Erro'); return 1
        finally:
            if sess is not None: sess.fechar()



# --- ZETRO PRODUCAO AUTOMATICA 20261210 ---
# ZETRO AJUSTE FINAL 20261210
PROD_USUARIO='zetro_producao'
PROD_DB=BASE/'instance'/'producao_shopmix.db'
PROD_CORTE='2026-12-10'
PROD_NUM=20262

class ProducaoBloqueio(RuntimeError): pass

def prod_exigir(ok,msg):
    if not ok: raise ProducaoBloqueio(msg)

def prod_corte(data,numero):
    from painel_piloto import dia
    try:
        d=dia(data).isoformat(); n=int(numero)
        if d >= '2026-12-12': return n>0
        # A API informa apenas a data, nao a hora da venda.
        c=json.loads((BASE/'instance'/'piloto_shopmix.json').read_text())
        return d=='2026-12-11' and str(n) in {str(x) for x in c.get('pedidos_sexta_confirmados_pos_13h',[])}
    except (ValueError,TypeError): return False

def prod_cfg():
    from baixa_shopmix import configuracao
    c=configuracao(); prod_exigir(c.get('operacao_liberada') is True and c.get('modo')=='automatico' and c.get('pedido_corte')==PROD_NUM,'Producao desabilitada')
    return c

def prod_banco():
    import sqlite3
    db=sqlite3.connect(PROD_DB,timeout=15); db.row_factory=sqlite3.Row
    db.execute('PRAGMA synchronous=FULL')
    db.execute('''CREATE TABLE IF NOT EXISTS operacoes(nf TEXT PRIMARY KEY,pedido_id TEXT NOT NULL UNIQUE,numero TEXT NOT NULL,produto TEXT NOT NULL,sku TEXT NOT NULL,quantidade INTEGER NOT NULL,estado TEXT NOT NULL,ordem TEXT UNIQUE,detalhe TEXT,atualizado TEXT NOT NULL)''')
    db.commit(); return db

def prod_estado(db,p,estado,detalhe='',ordem=None):
    with db:
        db.execute('''INSERT INTO operacoes VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(nf) DO UPDATE SET estado=excluded.estado,ordem=COALESCE(excluded.ordem,operacoes.ordem),detalhe=excluded.detalhe,atualizado=excluded.atualizado''',(p['nf'],p['id'],p['numero'],p['produto'],p['sku_shopmix'],p['q'],estado,ordem,detalhe,datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat()))
    print(p['numero'],estado,detalhe,flush=True)

def prod_registro(db,nf):
    r=db.execute('SELECT * FROM operacoes WHERE nf=?',(str(nf),)).fetchone(); return dict(r) if r else None

def prod_antigos(nf):
    import sqlite3
    arq=BASE/'instance'/'piloto_integrado_20261210.db'
    if arq.exists():
        with closing(sqlite3.connect(f'file:{arq}?mode=ro',uri=True)) as c:
            r=c.execute('SELECT estado FROM piloto WHERE nf=?',(nf,)).fetchone()
            prod_exigir(not r,'Pedido ja registrado no piloto anterior: '+str(r[0] if r else ''))

def prod_catalogo(cfg):
    cat=json.loads((BASE/'instance'/'produtos_autorizados.json').read_text())
    hab=set(cfg['produtos_habilitados']); pares=[(str(p['produto_id']),p['sku_tiny']) for p in cat['produtos'] if p['sku_tiny'] in hab]
    prod_exigir(len(pares)==len(hab)==len(dict(pares)) and {s for _,s in pares}==hab,'Catalogo ambiguo')
    return dict(pares)


def prod_reconciliar_baixas(db, somente_nf=None):
    import sqlite3
    from decimal import Decimal

    pendentes = list(db.execute("""
        SELECT * FROM operacoes
        WHERE (
            (estado='ESTOQUE_ENVIANDO'
             AND detalhe='Baixa direta Shop Mix')
            OR
            (estado='ESTOQUE_OK'
             AND detalhe='Baixa Shop Mix reconciliada')
        )
    """))

    terminais = {
        'CONFIRMADA',
        'BAIXA_CONFIRMADA_RESERVA_PENDENTE',
        'RECONCILIADA_MANUAL'
    }

    recuperaveis = {
        'RESPOSTA_NAO_OK_REVISAR',
        'INCERTO_NAO_REPETIR'
    }

    arquivo = BASE / 'instance' / 'baixas_shopmix_homologacao.db'

    for r in pendentes:
        numero = str(r['numero'])
        nf = str(r['nf'])

        if somente_nf is not None and nf != str(somente_nf):
            continue

        try:
            with closing(sqlite3.connect(
                arquivo.resolve().as_uri() + '?mode=rw',
                uri=True, timeout=15
            )) as aux:

                anterior = aux.execute("""
                    SELECT nf, estado, plano, atualizado
                    FROM baixas WHERE nf=?
                """, (nf,)).fetchone()

                if r['estado'] == 'ESTOQUE_OK':
                    if not anterior or anterior[1] in terminais:
                        continue

                if anterior and anterior[1] not in terminais:
                    prod_exigir(
                        anterior[1] in recuperaveis,
                        'Estado auxiliar exige revisao'
                    )

                    plano = json.loads(anterior[2])
                    itens = plano['itens']

                    prod_exigir(
                        str(plano['nf']) == nf
                        and str(plano['pedido']) == numero
                        and plano['acao'] == 'CONFIRMAR_AUSENCIA'
                        and str(plano['deposito']) == '730722976'
                        and len(itens) == 1
                        and str(itens[0][0]) == str(r['produto'])
                        and Decimal(str(itens[0][1]))
                            == Decimal(str(r['quantidade'])),
                        'Plano auxiliar divergente'
                    )

                catalogo = json.loads(
                    (BASE / 'instance' /
                     'produtos_autorizados.json').read_text()
                )

                produtos = [
                    x for x in catalogo['produtos']
                    if str(x['produto_id']) == str(r['produto'])
                ]

                prod_exigir(
                    len(produtos) == 1,
                    'Produto divergente'
                )

                p = {
                    'id': str(r['pedido_id']),
                    'nf': nf,
                    'numero': numero,
                    'produto': str(r['produto']),
                    'sku_tiny': produtos[0]['sku_tiny'],
                    'sku_shopmix': r['sku'],
                    'q': Decimal(str(r['quantidade']))
                }

                logs, estado, saidas, entradas, ids, saldo = (
                    prod_historico(p)
                )

                prod_exigir(
                    estado == 'SAIDA_VINCULADA_COMPATIVEL'
                    and saidas == {'730722976': p['q']}
                    and not entradas,
                    'Baixa aguardando confirmacao no Tiny'
                )

                agora = datetime.now(
                    ZoneInfo('America/Sao_Paulo')
                ).isoformat()

                with aux:
                    aux.execute('BEGIN IMMEDIATE')

                    atual = aux.execute("""
                        SELECT nf, estado, plano, atualizado
                        FROM baixas WHERE nf=?
                    """, (nf,)).fetchone()

                    prod_exigir(
                        atual == anterior,
                        'Registro auxiliar mudou durante consulta'
                    )

                    if atual and atual[1] not in terminais:
                        aux.execute("""
                            CREATE TABLE IF NOT EXISTS
                            baixas_reconciliadas (
                                nf TEXT,
                                estado TEXT,
                                plano TEXT,
                                atualizado TEXT
                            )
                        """)

                        aux.execute("""
                            INSERT INTO baixas_reconciliadas
                            VALUES (?, ?, ?, ?)
                        """, atual)

                        aux.execute("""
                            UPDATE baixas
                            SET estado='BAIXA_CONFIRMADA_RESERVA_PENDENTE',
                                atualizado=?
                            WHERE nf=?
                        """, (agora, nf))

                with db:
                    db.execute("""
                        UPDATE operacoes
                        SET estado='ESTOQUE_OK',
                            detalhe='Baixa Shop Mix reconciliada',
                            atualizado=?
                        WHERE nf=?
                          AND estado IN (
                              'ESTOQUE_ENVIANDO',
                              'ESTOQUE_OK'
                          )
                    """, (agora, nf))

                print(
                    numero,
                    'ESTOQUE_OK | Reconciliacao completa',
                    flush=True
                )

        except Exception as e:
            print(
                numero,
                'RECONCILIACAO BLOQUEADA:',
                type(e).__name__,
                str(e) if isinstance(e, ProducaoBloqueio) else '',
                flush=True
            )


def prod_candidatos(cfg,db,selecionados=None):
    if selecionados is None:
        prod_reconciliar_baixas(db)
    from expedicao import linhas
    from baixa_shopmix import assinatura
    cat=prod_catalogo(cfg); out=[]
    for p in linhas("SELECT * FROM pedidos_operacionais WHERE status_logistico='Aguardando' AND nota_fiscal IS NOT NULL ORDER BY id"):
        if not prod_corte(p['data_pedido'],p['numero']) or str(p['situacao']) not in ('1','4','5','7'): continue
        if p.get('destino_manual') not in (None,'','Shop Mix'): continue
        nf=str(p['nota_fiscal']); pid=str(p['id'])
        if selecionados is not None and (pid,nf) not in selecionados:
            continue
        if not nf.isdigit(): continue
        its=linhas('SELECT produto_id,sku,quantidade FROM itens_fiscais WHERE pedido_id=?',(pid,))
        if not its or not all(str(i['produto_id']) in cat and str(i['sku']).strip()==cat[str(i['produto_id'])] for i in its): continue
        try: qs=assinatura(its,'produto_id')
        except Exception: continue
        if len(qs)!=1:
            print(p['numero'],'PENDENCIA_MULTIPLOS_SKUS',flush=True); continue
        produto,q=next(iter(qs.items())); sku=cat[produto]
        v=linhas('SELECT sku_shopmix FROM vinculos_shopmix WHERE sku_tiny=?',(sku,))
        if len(v)!=1 or not str(v[0]['sku_shopmix'] or '').strip(): continue
        ant=prod_registro(db,nf)
        if ant and ant['estado'] not in ('ESTOQUE_OK','EXPEDICAO_AUTORIZADA', 'AVULSA_PENDENTE'): continue
        out.append(dict(id=pid,nf=nf,numero=str(p['numero']),produto=produto,sku_tiny=sku,sku_shopmix=v[0]['sku_shopmix'],q=int(q)))
    # Retomar etiquetas/compras ainda nao iniciadas apos expedicao confirmada.
    for r in db.execute("SELECT * FROM operacoes WHERE estado IN ('EXPEDICAO_AUTORIZADA','ETIQUETA_PRONTA','ETIQUETA_BLOQUEADA') ORDER BY CAST(numero AS INTEGER)"):
        if r['estado']=='ETIQUETA_BLOQUEADA':
            pronta = linhas('''
                SELECT 1 FROM exp_itens e
                JOIN exp_lotes l ON l.id=e.lote_id
                JOIN etiquetas_nf n
                  ON n.expedicao_id=e.expedicao_id
                  AND n.nota_id=e.nota_id
                  AND n.pedido_id=e.pedido_id
                  AND n.lote_id=e.lote_id
                WHERE e.pedido_id=? AND e.nota_id=?
                  AND e.estado='Concluido'
                  AND l.estado='Etiquetas OK'
            ''',(r['pedido_id'],r['nf']))

            if not pronta:
                continue
        if selecionados is not None and (str(r['pedido_id']),str(r['nf'])) not in selecionados:
            continue
        if any(p['nf']==r['nf'] for p in out): continue
        p=linhas('SELECT * FROM pedidos_operacionais WHERE id=? AND CAST(nota_fiscal AS TEXT)=?',(r['pedido_id'],r['nf']))
        if len(p)!=1 or not prod_corte(p[0]['data_pedido'],p[0]['numero']) or r['produto'] not in cat or p[0].get('destino_manual') not in (None,'','Shop Mix'): continue
        out.append(dict(id=r['pedido_id'],nf=r['nf'],numero=r['numero'],produto=r['produto'],sku_tiny=cat[r['produto']],sku_shopmix=r['sku'],q=r['quantidade']))
    return sorted(out,key=lambda p:int(p['numero']))

def prod_portal(sess):
    from resiliencia_shopmix import Resiliencia,unico,sitio
    if sess.pagina is None or sess.pagina.is_closed(): sess.abrir()
    if not sess.autenticado():
        r=Resiliencia(sess.registrar); sess.login(r); sess.modal(r)
    prod_exigir(sess.autenticado(),'Sessao Shop Mix nao confirmada')

def prod_listagem(sess):
    # A tela observada tem ORDER ID, STATUS, PRODUTOS e o total paginado.
    from urllib.parse import urljoin,urlsplit
    from resiliencia_shopmix import HOST
    prod_portal(sess); original=sess.pagina
    from resiliencia_shopmix import BASE as SHOP_BASE,PREP,navegar
    # Menu validado pelo texto do DOM, sem depender do nome acessivel do icone.
    # Somente GET e somente links do proprio portal.
    script = r"""() => [...new Set(Array.from(document.querySelectorAll('a[href]')).filter(a => [a.textContent,a.innerText,a.getAttribute('aria-label'),a.getAttribute('title')].some(t => (t||'').replace(/\s+/g,' ').trim().toLowerCase()==='todos os pedidos')).map(a => a.href))]"""
    def descobrir(pg):
        from playwright.sync_api import TimeoutError as PWTimeout
        try: pg.wait_for_function('() => ('+script+')().length > 0',timeout=15000)
        except PWTimeout: return []
        return pg.evaluate(script)
    urls=descobrir(original)
    if not urls:
        sess.registrar('Menu ausente na tela atual; procurando no Prep Center em aba separada')
        auxiliar=sess.contexto.new_page()
        try:
            navegar(auxiliar,SHOP_BASE+PREP)
            urls=descobrir(auxiliar)
        finally: auxiliar.close()
    prod_exigir(len(urls)==1,'Menu Todos os Pedidos ausente ou ambiguo apos espera e busca no Prep Center')
    url=urls[0]
    sess.registrar('Menu Todos os Pedidos localizado')
    u=urlsplit(url); prod_exigir(u.scheme=='https' and u.netloc==HOST and u.path.startswith('/dashboard/') and not u.query and not u.fragment,'URL da listagem divergente')
    # Leitura pela tabela e total, sem exigir que o titulo seja um heading HTML.
    from playwright.sync_api import TimeoutError as PWTimeout
    page=sess.contexto.new_page()
    etapa='navegacao'
    try:
        response=page.goto(url,wait_until='domcontentloaded',timeout=60000)
        prod_exigir(response is not None and response.status==200,'Listagem HTTP nao confirmada')
        prod_exigir(urlsplit(page.url).netloc==HOST and urlsplit(page.url).path.rstrip('/')==u.path.rstrip('/'),'Redirecionamento inesperado na listagem')
        etapa='tabela de pedidos'
        tabs=page.locator('table:visible').filter(has_text=re.compile(r'ORDER\s*ID',re.I)).filter(has_text=re.compile(r'PRODUTOS',re.I))
        tabs.wait_for(state='visible',timeout=45000)
        etapa='total da listagem'
        total=page.get_by_text(re.compile(r'^\s*Mostrando\s+\d+\s*/\s*\d+\s+de\s+\d+\s+registro\(s\)\s*$',re.I))
        total.wait_for(state='visible',timeout=30000)
        def ler_total():
            mt=re.search(r'Mostrando\s+(\d+)\s*/\s*(\d+)\s+de\s+(\d+)',total.inner_text(timeout=10000),re.I)
            prod_exigir(mt is not None,'Total da listagem nao identificado')
            return tuple(map(int,mt.groups()))
        a,b,n=ler_total()
        # Nao alterar o seletor quando todos os pedidos ja estao visiveis.
        if n and (a!=1 or b!=n):
            etapa='paginacao'
            sel=page.locator('select:visible').filter(has=page.locator('option[value="10"]'))
            if sel.count()==1:
                opts=sel.locator('option').evaluate_all('(xs)=>xs.map(x=>x.value)')
                nums=[int(x) for x in opts if str(x).isdigit()]
                if nums and max(nums)>=n:
                    sel.select_option(str(max(nums)),timeout=10000)
                    from resiliencia_shopmix import aguardar
                    if not aguardar(lambda: ler_total()==(1,n,n),20):
                        raise ProducaoBloqueio('Listagem nao atualizou apos selecao de pagina')
                    a,b,n=ler_total()
        prod_exigir((n==0 and b==0) or (a==1 and b==n),'Listagem incompleta; sem compra automatica')
        etapa='leitura dos pedidos'
        prod_exigir(tabs.count()==1,'Tabela de pedidos nao identificada')
        headers=[' '.join(h.split()).upper() for h in tabs.locator('thead th').all_text_contents()]
        prod_exigir(headers.count('TOTAL')==1,'Coluna total nao identificada')
        idx_total=headers.index('TOTAL')
        rows={}
        dados=tabs.locator('tbody tr').evaluate_all(
            '''(linhas, indiceTotal) => linhas.map(tr => {
                const td = tr.querySelectorAll('td');
                return {
                    quantidade: td.length,
                    id: td[0]?.innerText.trim() || '',
                    texto: tr.innerText,
                    total: td[indiceTotal]?.innerText || ''
                };
            })''', idx_total
        )

        for item in dados:
            if not item['quantidade']: continue
            mid=item['id']
            if not mid.isdigit():
                prod_exigir(n==0,'Linha sem ID unico'); continue
            prod_exigir(mid not in rows,'ID repetido na listagem')
            prod_exigir(item['quantidade']>idx_total,'Coluna total ausente')
            rows[mid]={'texto':item['texto'],'total':item['total']}
        prod_exigir(len(rows)==n,'Quantidade de IDs diverge do total exibido')
        sess.registrar('Listagem conferida: '+str(n)+' pedidos')
        return rows
    except PWTimeout as e:
        raise ProducaoBloqueio('Timeout na listagem: '+etapa) from e
    finally: page.close()

def prod_sem_compra(db,p,rows):
    ref='ZETRO-NF-'+p['nf']
    prod_exigir(not any(ref in d['texto'] for d in rows.values()),'NF ja comprada na Shop Mix')

def prod_box(sess,p):
    from resiliencia_shopmix import BASE as HOSTBASE,PREP,unico,navegar
    from urllib.parse import urlencode
    prod_portal(sess); page=sess.pagina; sku=p['sku_shopmix']
    navegar(page,HOSTBASE+PREP+'?'+urlencode({'name':sku.lower()}))
    loc=page.get_by_text(re.compile(r'^\s*SKU\s*:\s*'+re.escape(sku)+r'\s*$',re.I)); loc.wait_for(timeout=30000)
    prod_exigir(unico(loc),'SKU BOX ambiguo')
    from resiliencia_shopmix import conferir_saldo_box
    return conferir_saldo_box(page,sku,p['q'])


def prod_reserva_zero(pid):
    # O deposito Reserva nao equivale a reserva de vendas. Exigir o indicador do ERP.
    from baixa_shopmix import consulta
    from decimal import Decimal
    d=consulta('/estoque/'+pid)
    campos=[d[k] for k in ('saldoReservado','reservado') if k in d]
    prod_exigir(bool(campos),'API nao comprovou saldo de reservas de vendas; nao alterar estoque')
    try: valores=[Decimal(str(x)) for x in campos]
    except Exception: raise ProducaoBloqueio('Saldo de reservas nao numerico')
    prod_exigir(all(x.is_finite() and x==0 for x in valores),'Reservas de vendas existentes ou divergentes')

def prod_comp_registro(nf):
    import sqlite3
    f=BASE/'instance'/'compensacoes_shopmix_homologacao.db'
    if not f.exists(): return None
    with closing(sqlite3.connect(f'file:{f}?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row
        r=c.execute('SELECT * FROM compensacoes WHERE nf=?',(nf,)).fetchone()
        return dict(r) if r else None

def prod_historico(p):
    from baixa_shopmix import consulta,assinatura
    from conferencia_estoque import analisar,movimentos
    from expedicao import v2,assinatura as assinatura_fiscal,linhas
    from transferencia_shopmix_v2 import saldos
    from decimal import Decimal
    remoto=consulta('/pedidos/'+p['id']); nf=consulta('/notas/'+p['nf'])
    vinc=remoto.get('idNotaFiscal') or (remoto.get('notaFiscal') or {}).get('id')
    prod_exigir(str(vinc)==p['nf'] and str(remoto.get('situacao')) in ('1','4','5','7') and not remoto.get('dataEnvio'),'Pedido remoto nao elegivel')
    prod_exigir(str(nf.get('id'))==p['nf'] and nf.get('tipo')=='S' and str(nf.get('situacao'))=='6','NF nao autorizada')
    local=linhas('SELECT produto_id,sku,quantidade FROM itens_fiscais WHERE pedido_id=?',(p['id'],))
    prod_exigir(assinatura(nf['itens'],'idProduto')=={p['produto']:Decimal(p['q'])} and assinatura_fiscal(nf['itens'],True)==assinatura_fiscal(local),'Itens fiscais divergentes')
    exp=v2(p['nf']); prod_exigir(str(exp.get('idAgrupamento'))=='0' and str(exp.get('situacao'))=='0','Expedicao anterior ou indisponivel')
    logs=movimentos(p['produto'],consulta); e,s,ent,ids=analisar(p['nf'],Decimal(p['q']),logs)
    return logs,e,s,ent,ids,saldos(p['produto'])

def prod_conflitos(db,p):
    import sqlite3
    for arq,tab in [('compensacoes_shopmix_homologacao.db','compensacoes'),('baixas_shopmix_homologacao.db','baixas')]:
        f=BASE/'instance'/arq
        if not f.exists(): continue
        with closing(sqlite3.connect(f'file:{f}?mode=ro',uri=True)) as c:
            for nf,st,raw in c.execute(f'SELECT nf,estado,plano FROM {tab}'):
                if st in ('CONFIRMADA','BAIXA_CONFIRMADA_RESERVA_PENDENTE','RECONCILIADA_MANUAL','RECUSADA_SEM_EFEITO'): continue
                pl=json.loads(raw); ids={str(pl['produto'])} if 'produto' in pl else {str(i[0]) for i in pl['itens']}
                prod_exigir(p['produto'] not in ids,'Escrita anterior incerta para o produto: NF '+str(nf))
    r=db.execute("SELECT nf FROM operacoes WHERE produto=? AND nf<>? AND estado IN ('ESTOQUE_ENVIANDO','COMPRA_ENVIANDO','EXPEDICAO_INCERTA')",(p['produto'],p['nf'])).fetchone()
    prod_exigir(not r,'Operacao anterior incerta do mesmo produto')
    prod_avulsa_conflitos(p)

def prod_compensar(p,logs,ids,s):
    import transferencia_shopmix_v2 as t
    from baixa_shopmix import consulta
    from decimal import Decimal
    from conferencia_estoque import analisar
    from expedicao import post
    q=Decimal(p['q']); nf=p['nf']; pid=p['produto']
    precos=consulta('/produtos/'+pid).get('precos') or {}
    prod_exigir(Decimal(str(precos.get('precoCusto')))==Decimal(str(precos.get('precoCustoMedio')))==0,'Custo diferente da convencao zero; nao alterar')
    prod_exigir(all('observacao' in m for m in logs),'Historico sem observacao')
    prod_exigir(not any('ZETRO-COMPENSACAO-NF-'+nf in str(m['observacao']) for m in logs),'Compensacao ja registrada no Tiny')
    pl=dict(nf=nf,produto=pid,quantidade=p['q'],custo='0',ids_antes=sorted(str(m['id']) for m in logs),ids_nf=sorted(ids),campo_observacao='observacao',saldos={k:str(v) for k,v in s.items()},sku=p['sku_tiny'],sku_shopmix=p['sku_shopmix'])
    def enviar(pl,tipo):
        body={'tipo':tipo,'quantidade':p['q'],'precoUnitario':0,'deposito':{'id':int(t.SHOP if tipo=='S' else t.GERAL)},'data':datetime.now(ZoneInfo('America/Sao_Paulo')).strftime("%Y-%m-%d %H:%M:%S"),'observacoes':t.ref(nf,tipo)}
        print('POST estoque',nf,tipo,flush=True)
        try:
            r=post('/estoque/'+pid,body)
            print('HTTP estoque',r.status_code,flush=True)
            return r.json()['idLancamento']
        except Exception as e:
            print('Erro estoque',type(e).__name__,str(e) if type(e).__name__=='Bloqueio' else '',flush=True); raise
    def verificar(pl,tipo,mid):
        h=t.historico(pid); est,sa,ent,fi=analisar(nf,q,h)
        if est!='SAIDA_VINCULADA_COMPATIVEL' or sa!={t.GERAL:q} or ent or sorted(fi)!=pl['ids_nf']: return False
        novos=[m for m in h if str(m['id']) not in pl['ids_antes']]
        esperado=['S'] if tipo=='S' else ['S','E']; saldo={k:Decimal(v) for k,v in pl['saldos'].items()}; saldo['shopmix']-=q
        if tipo=='E': saldo['geral']+=q
        if len(novos)!=len(esperado): return False
        for tp in esperado:
            matches=[m for m in novos if str(m['tipo']).upper()==tp and str(m['idDeposito'])==(t.SHOP if tp=='S' else t.GERAL) and str(m['idProduto'])==pid and Decimal(str(m['quantidade']))==q and Decimal(str(m['preco']))==0 and str(m['observacao'])==t.ref(nf,tp)]
            if len(matches)!=1 or (tp==tipo and str(matches[0]['id'])!=str(mid)): return False
        return t.saldos(pid)==saldo
    with (BASE/'instance'/'transferencia_shopmix.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with closing(t.banco(BASE/'instance'/'compensacoes_shopmix_homologacao.db')) as c:
            # Reutiliza o mesmo registro persistente da tentativa anterior; bloqueio por produto.
            with c:
                c.execute('BEGIN IMMEDIATE')
                prod_exigir(not c.execute('SELECT 1 FROM compensacoes WHERE nf=?',(nf,)).fetchone(),'NF ja registrada')
                for st,raw in c.execute("SELECT estado,plano FROM compensacoes WHERE estado!='CONFIRMADA'"):
                    prod_exigir(str(json.loads(raw)['produto'])!=pid,'Compensacao incerta do mesmo produto')
                c.execute('INSERT INTO compensacoes VALUES(?,?,?,?,?,?)',(nf,'SAIDA_ENVIANDO',json.dumps(pl),None,None,t.agora()))
            for tipo,campo in [('S','saida'),('E','entrada')]:
                if tipo=='E': t.estado(c,nf,'ENTRADA_ENVIANDO')
                try:
                    mid=str(enviar(pl,tipo)); prod_exigir(mid.isdigit() and int(mid)>0,'ID de estoque ausente')
                    t.estado(c,nf,campo.upper()+'_RESPONDIDA',campo,mid)
                    prod_exigir(verificar(pl,tipo,mid),'Lancamento ou saldo nao confirmado')
                    t.estado(c,nf,'SAIDA_CONFIRMADA' if tipo=='S' else 'CONFIRMADA')
                except Exception:
                    t.estado(c,nf,campo.upper()+'_INCERTA_NAO_REPETIR'); raise

def prod_estoque(db,p,audit):
    from baixa_shopmix import preparar,banco,executar_uma,enviar_real,verificar_real
    from movimentacao_estoque import planejar
    from decimal import Decimal
    c=prod_cfg(); logs,e,s,ent,ids,saldo=prod_historico(p); q=Decimal(p['q'])
    prod_exigir(not ent,'Estorno vinculado a NF exige conferencia')
    audit.log(p['numero']+' | Reserva agregada do SKU nao e reserva individual da NF; sem exclusao de reservas')
    acao,_=planejar(p['nf'],'shopmix',[(p['produto'],q,e,s,saldo)],c['depositos'])
    audit.log(f'{p["numero"]} | {acao} | saldos {saldo}')
    if acao=='MANTER_BAIXA_EXISTENTE':
        prod_estado(db,p,'ESTOQUE_OK','Baixa fiscal Shop Mix confirmada'); return
    if acao=='PROPOR_BAIXA_CONFIRMAR_AUSENCIA':
        prod_exigir(saldo['geral']<q,'NF sem baixa e Geral suficiente; aguardar conciliacao fiscal')
        prod_avulsa_enviar(db,p,audit,logs,saldo)
        return
    elif acao=='PROPOR_CORRECAO_GERAL_SHOPMIX':
        prod_estado(db,p,'ESTOQUE_ENVIANDO','Compensacao Shop Mix para Geral')
        prod_compensar(p,logs,ids,saldo)
    else: raise ProducaoBloqueio(acao)
    prod_estado(db,p,'ESTOQUE_OK',acao)

def prod_comprovar_estoque(p):
    from conferencia_estoque import analisar,movimentos
    from baixa_shopmix import consulta
    from transferencia_shopmix_v2 import GERAL,SHOP,ref
    from decimal import Decimal
    h=movimentos(p['produto'],consulta); q=Decimal(p['q']); est,s,ent,ids=analisar(p['nf'],q,h)
    av=prod_avulsa_registro(p['nf'])
    if av:
        prod_exigir(av['estado']=='CONFIRMADA' and av['produto']==str(p['produto']) and Decimal(av['quantidade'])==q,'Saida avulsa sem confirmacao')
        prod_avulsa_prova(av,h)
        return
    if est=='SAIDA_VINCULADA_COMPATIVEL' and s=={SHOP:q} and not ent: return
    r=prod_comp_registro(p['nf'])
    prod_exigir(est=='SAIDA_VINCULADA_COMPATIVEL' and s=={GERAL:q} and not ent and r and r['estado']=='CONFIRMADA','Estoque sem comprovacao persistida')
    pl=json.loads(r['plano']); prod_exigir(pl['produto']==p['produto'] and Decimal(pl['quantidade'])==q and sorted(ids)==pl['ids_nf'],'Plano fiscal mudou')
    for tp,dep,campo in [('S',SHOP,'saida'),('E',GERAL,'entrada')]:
        ms=[m for m in h if str(m.get('observacao',''))==ref(p['nf'],tp)]
        prod_exigir(len(ms)==1 and str(ms[0]['id'])==str(r[campo]) and str(ms[0]['idDeposito'])==dep and str(ms[0]['tipo']).upper()==tp and Decimal(str(ms[0]['quantidade']))==q,'Compensacao divergente')

def exigir_producao_expedicao(pid,nf,usuario=None,job=None):
    from expedicao import linha
    prod_cfg(); prod_exigir(usuario==PROD_USUARIO or (usuario is None and job is not None),'Origem de expedicao nao autorizada')
    with closing(prod_banco()) as db:
        r=prod_registro(db,nf)
        prod_exigir(r and r['pedido_id']==str(pid) and r['estado']=='EXPEDICAO_AUTORIZADA','Pedido sem autorizacao de estoque')
        prod_exigir(r['produto'] in prod_catalogo(prod_cfg()),'Produto desabilitado')
        p=linha('SELECT * FROM pedidos_operacionais WHERE id=?',(pid,)); prod_exigir(p and prod_corte(p['data_pedido'],p['numero']) and str(p['nota_fiscal'])==str(nf),'Pedido fora do corte ou alterado')
        # solicitacao roda dentro de BEGIN IMMEDIATE; nao fazer rede ali.
        if job is not None:
            x=linha('SELECT * FROM exp_itens WHERE pedido_id=? AND nota_id=? AND job_id=?',(pid,str(nf),job)); prod_exigir(x and x['destino']=='Shop Mix','Job divergente')
            prod_comprovar_estoque(dict(nf=str(nf),produto=r['produto'],q=r['quantidade']))

def prod_expedir(db,p,audit):
    from expedicao import linha,solicitar
    prod_comprovar_estoque(p)
    x=localizar([p['numero']])[0]
    if x['reservado'] is None:
        prod_exigir(x.get('destino_manual') in (None,'','Shop Mix'),'Excecao manual conflitante')
        if x['destino_efetivo']!='Shop Mix':
            from classificacao import salvar_excecao
            salvar_excecao(int(p['id']),'Shop Mix'); audit.log('Destino Shop Mix fixado apos validacao automatica')
        prod_estado(db,p,'EXPEDICAO_AUTORIZADA')
        jid=solicitar([int(p['id'])],PROD_USUARIO); aguardar_job(jid,audit,limite=900)
    x=localizar([p['numero']])[0]
    prod_exigir(x['estado_exp']=='Concluido','Expedicao pendente ou incerta; nao reagrupar')
    def conferir_etiqueta():
        lote = linha(
            'SELECT estado,mensagem FROM exp_lotes WHERE id=?',
            (x['lote_exp'],)
        )
        if lote and lote['estado']=='Etiquetas pendentes' and lote['mensagem']=='ETIQUETA_NAO_PRONTA':
            prod_estado(db,p,'ETIQUETA_BLOQUEADA','ETIQUETA_NAO_PRONTA')
            raise ProducaoBloqueio('ETIQUETA_NAO_PRONTA: aguardando Shopee')

    conferir_etiqueta()
    try:
        recuperar_etiquetas([x],audit,True)
    except RuntimeError:
        conferir_etiqueta()
        raise
    pacotes,erros=preparar_pacotes([p['numero']],audit)
    prod_exigir(len(pacotes)==1 and not erros,'Etiqueta ainda indisponivel')
    pack=pacotes[0]; its=pack['produtos']
    from decimal import Decimal
    prod_exigir(str(pack['nota_fiscal'])==p['nf'] and len(its)==1 and its[0]['sku_shopmix']==p['sku_shopmix'] and Decimal(str(its[0]['quantidade']))==p['q'],'Pacote divergente')
    prod_estado(db,p,'ETIQUETA_PRONTA'); return pack

def prod_compra(db,p,pack,sess,audit):
    from resiliencia_shopmix import unico,sitio
    from decimal import Decimal
    from baixa_shopmix import consulta
    cfg=prod_cfg(); antes=prod_listagem(sess); prod_sem_compra(db,p,antes)
    prod_exigir(prod_registro(db,p['nf'])['estado']=='ETIQUETA_PRONTA','Etiqueta nao liberada para compra')
    sess.processar(pack,audit.log); page=sess.pagina
    ref='ZETRO-NF-'+p['nf']; obs=page.locator('textarea:visible')
    prod_exigir(sitio(page) and unico(obs) and obs.evaluate('e=>{for(let p=e.parentElement,n=0;p&&n<4;p=p.parentElement,n++)if(/observa[cç][oõ]es do pedido/i.test(p.innerText))return true;return false;}'),'Observacao do pedido nao identificada')
    obs.fill(ref); prod_exigir(obs.input_value()==ref,'Referencia nao registrada')
    # A taxa observada foi R$ 5,50 por kit; nao aceitar preco acima do teto configurado.
    loc=page.get_by_text(re.compile(r'^\s*Custo Total:\s*$')); prod_exigir(unico(loc),'Total financeiro nao identificado')
    valor=None
    for n in (1,2,3):
        txt=loc.locator('xpath='+'/'.join(['..']*n)).inner_text(timeout=5000)
        vs=re.findall(r'R\$\s*([\d.]+,\d{2})',txt)
        if len(vs)==1: valor=Decimal(vs[0].replace('.','').replace(',','.')); break
        if len(vs)>1: break
    teto=Decimal(str(cfg['teto_compra_por_kit']))*p['q']; prod_exigir(valor is not None and 0<valor<=teto,'Custo total ausente ou acima do teto')
    btn=page.get_by_role('button',name=re.compile('Finalizar Compra',re.I)); prod_exigir(unico(btn) and btn.is_enabled(),'Botao de compra indisponivel')
    prod_comprovar_estoque(p)
    # Persistir ANTES do clique; uma interrupcao nunca libera nova tentativa.
    dados_compra={'referencia':ref,'valor':str(valor),'ids_antes':sorted(antes)}
    prod_estado(db,p,'COMPRA_ENVIANDO',json.dumps(dados_compra))
    audit.log('Compra real '+ref+' | R$ '+str(valor),page)
    try:
        btn.click(timeout=20000)
        aviso=page.get_by_text('Deseja realmente comprar?',exact=True); aviso.wait_for(timeout=20000)
        sim=page.get_by_role('button',name='Sim, comprar!',exact=True); prod_exigir(unico(aviso) and unico(sim) and sim.is_enabled(),'Modal financeiro divergente')
        sim.click(timeout=20000); page.wait_for_load_state('domcontentloaded',timeout=30000)
        for _ in range(3):
            time.sleep(5); depois=prod_listagem(sess); novos=set(depois)-set(antes)
            if len(novos)==1:
                mid=next(iter(novos)); d=depois[mid]; compact=' '.join(d['texto'].split()); preco=re.fullmatch(r'\s*R\$\s*([\d.]+,\d{2})\s*',' '.join(d['total'].split()))
                if preco and Decimal(preco.group(1).replace('.','').replace(',','.'))==valor and p['sku_shopmix'].casefold() in compact.casefold() and re.search(r'\b'+str(p['q'])+r'x\b',compact,re.I) and re.search(r'Pago:\s*Sim',compact,re.I) and 'Ver etiqueta' in compact:
                    # Nao confundir novo ID com prova do vinculo a NF se a referencia nao e exibida.
                    if ref in compact:
                        prod_estado(db,p,'COMPRA_CONFIRMADA',ref,mid); audit.log('Compra e vinculo confirmados: '+mid); return True
                    prod_estado(db,p,'COMPRA_INCERTA',json.dumps({**dados_compra,'motivo':'Compra paga identificada, referencia NF nao exibida'}),mid); audit.log('Compra paga identificada '+mid+'; vinculo NF nao confirmado, nao repetir'); return False
            if len(novos)>1: break
        prod_estado(db,p,'COMPRA_INCERTA',json.dumps({**dados_compra,'motivo':'Retorno remoto nao identificado; nao repetir'})); return False
    except Exception as e:
        prod_estado(db,p,'COMPRA_INCERTA',json.dumps({**dados_compra,'motivo':type(e).__name__})); raise

def prod_motivo(e):
    from expedicao import Bloqueio as ExpBloqueio
    from baixa_shopmix import Bloqueio as BaixaBloqueio
    from resiliencia_shopmix import Recuperavel,Divergencia
    from requests.exceptions import HTTPError
    if isinstance(e,(ProducaoBloqueio,ExpBloqueio,BaixaBloqueio,Recuperavel,Divergencia)):
        # Mensagens de dominio; nunca anexar corpo HTTP, traceback ou dados de cliente.
        return type(e).__name__+': '+str(e).replace('\n',' ')[:400]
    if isinstance(e,HTTPError) and e.response is not None:
        return 'HTTP '+str(e.response.status_code)
    return type(e).__name__

def prod_alerta(db,p,etapa,motivo,audit):
    # Uma tentativa por pedido/etapa/motivo, persistente entre ciclos.
    # Nao repetir envio incerto nem interferir na operacao se Telegram falhar.
    try:
        from telegram_zetro import avisar
        import hashlib
        motivo_chave = motivo
        normalizado = motivo.casefold()

        if 'estoque insuficiente na shop mix' in normalizado:
            motivo_chave = 'ESTOQUE_SHOPMIX_INSUFICIENTE'
        elif 'estoque tiny shop mix insuficiente' in normalizado:
            motivo_chave = 'ESTOQUE_TINY_INSUFICIENTE'
        elif 'etiqueta_nao_pronta' in normalizado:
            motivo_chave = 'ETIQUETA_NAO_PRONTA'

        chave=hashlib.sha256(json.dumps([p['nf'],etapa,motivo_chave],ensure_ascii=False).encode()).hexdigest()
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS alertas_producao (chave TEXT PRIMARY KEY, estado TEXT NOT NULL, criado TEXT NOT NULL)")
            cur=db.execute("INSERT OR IGNORE INTO alertas_producao VALUES (?, 'ENVIANDO', CURRENT_TIMESTAMP)",(chave,))
            if cur.rowcount!=1: return
        try:
            aviso=avisar(f"ZETRO | FALHA\nPedido: {p['numero']}\nNF (ID): {p['nf']}\nSKU: {p['sku_tiny']}\nEtapa: {etapa}\nMotivo: {motivo}\nConfira a auditoria.")
            estado='FALHA' if aviso is False else 'SOLICITADO'
        except Exception: estado='INCERTO'
        with db: db.execute('UPDATE alertas_producao SET estado=? WHERE chave=?',(estado,chave))
        audit.log(p['numero']+' | Telegram: '+estado)
    except Exception as e:
        audit.log('Telegram indisponivel: '+type(e).__name__)

# ZETRO 20261212 - FLUXO VALIDADO EM FASES
def prod_reconciliar_46(db,audit):
    # Nao reexecutar a baixa de quinta-feira. Registrar a conciliacao do resultado manual.
    import sqlite3
    from baixa_shopmix import verificar_real
    from expedicao import v2
    nf='760016960'; arquivo=BASE/'instance'/'baixas_shopmix_homologacao.db'
    if not arquivo.exists(): return
    with closing(sqlite3.connect(arquivo,timeout=15)) as c:
        r=c.execute('SELECT estado,plano FROM baixas WHERE nf=?',(nf,)).fetchone()
        if not r or r[0]=='RECONCILIADA_MANUAL': return
        if r[0]!='RESPOSTA_NAO_OK_REVISAR': return
        pl=json.loads(r[1]); old=prod_registro(db,nf)
        prod_exigir(old and old['numero']=='20282' and old['estado']=='ESTOQUE_ENVIANDO','Auditoria anterior 46 divergente')
        prod_exigir(pl['nf']==nf and str(pl['deposito'])=='730722976' and len(pl['itens'])==1 and str(pl['itens'][0][0])=='757473294' and str(pl['itens'][0][1]) in ('1','1.0','1.00'),'Plano anterior 46 divergente')
        e=v2(nf); prod_exigir(str(e['situacao'])=='1' and str(e['idAgrupamento'])!='0' and verificar_real(pl),'Baixa ou expedicao anterior 46 nao confirmada')
        # Transacao local nos dois bancos, com copia do registro anterior.
        db.execute('ATTACH DATABASE ? AS antiga',(str(arquivo),))
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS antiga.baixas_reconciliadas AS SELECT * FROM antiga.baixas WHERE 0')
                db.execute('INSERT INTO antiga.baixas_reconciliadas SELECT * FROM antiga.baixas WHERE nf=? AND estado=?',(nf,r[0]))
                cur=db.execute('UPDATE antiga.baixas SET estado=?,atualizado=CURRENT_TIMESTAMP WHERE nf=? AND estado=?',('RECONCILIADA_MANUAL',nf,r[0])); prod_exigir(cur.rowcount==1,'Auditoria alterada')
                db.execute('CREATE TABLE IF NOT EXISTS operacoes_reconciliadas AS SELECT * FROM operacoes WHERE 0')
                db.execute('INSERT INTO operacoes_reconciliadas SELECT * FROM operacoes WHERE nf=?',(nf,))
                cur=db.execute("UPDATE operacoes SET estado='RECONCILIADA_MANUAL_NAO_REPROCESSAR', atualizado=CURRENT_TIMESTAMP WHERE nf=? AND estado='ESTOQUE_ENVIANDO'",(nf,)); prod_exigir(cur.rowcount==1,'Operacao anterior alterada')
        finally: db.execute('DETACH DATABASE antiga')
        audit.log('Tamanho 46: NF antiga reconciliada; nenhuma escrita no Tiny')


def prod_marcar_confirmados(db, audit, somente_nf=None):
    import requests
    import time
    from tiny_client import obter_token, API

    def chamar(metodo, pid, dados=None):
        time.sleep(3)
        return requests.request(
            metodo,
            API.rstrip('/') + f'/pedidos/{pid}/marcadores',
            headers={'Authorization': 'Bearer ' + obter_token()},
            json=dados,
            timeout=30,
            allow_redirects=False
        )

    def consultar(pid):
        resp = chamar('GET', pid)
        prod_exigir(resp.status_code == 200,
                    'Consulta marcadores HTTP ' + str(resp.status_code))
        dados = resp.json()
        prod_exigir(isinstance(dados, list), 'Marcadores invalidos')
        return {str(t['descricao']).strip() for t in dados}

    db.execute("""
        CREATE TABLE IF NOT EXISTS marcadores_producao (
            nf TEXT PRIMARY KEY,
            estado TEXT NOT NULL
        )
    """)
    db.commit()

    pend = list(db.execute("""
        SELECT o.* FROM operacoes o
        LEFT JOIN marcadores_producao m ON m.nf=o.nf
        WHERE o.estado='COMPRA_CONFIRMADA'
          AND (m.estado IS NULL OR m.estado<>'OK')
    """))

    for r in pend:
        if somente_nf is not None and r['nf'] != somente_nf:
            continue
        nf = r['nf']
        numero = str(r['numero'])
        pid = r['pedido_id']
        p = {'nf': nf, 'numero': numero, 'sku_tiny': r['sku']}

        try:
            anteriores = consultar(pid)

            if not any(t.casefold() == 'shopmix' for t in anteriores):
                anterior = db.execute(
                    'SELECT estado FROM marcadores_producao WHERE nf=?',
                    (nf,)
                ).fetchone()

                if anterior and anterior[0] != 'ENVIANDO':
                    raise ProducaoBloqueio(
                        'Marcador V3 pendente de conferencia'
                    )

                with db:
                    db.execute("""
                        INSERT OR REPLACE INTO marcadores_producao
                        VALUES (?, 'ENVIANDO_V3')
                    """, (nf,))

                resp = chamar(
                    'POST', pid, [{'descricao': 'shopmix'}]
                )

                audit.log(numero + ' | Marcador HTTP ' +
                          str(resp.status_code))

                if resp.status_code not in (200, 201, 204):
                    audit.log('Marcador rejeitado: ' + resp.text[:500])

                depois = consultar(pid)

                prod_exigir(
                    any(t.casefold() == 'shopmix' for t in depois),
                    'Inclusao V3 nao confirmada'
                )

                prod_exigir(
                    anteriores.issubset(depois),
                    'Marcadores anteriores exigem conferencia'
                )

            with db:
                db.execute("""
                    INSERT OR REPLACE INTO marcadores_producao
                    VALUES (?, 'OK')
                """, (nf,))

            audit.log(numero + ' | Marcador shopmix confirmado')

        except Exception as e:
            motivo = prod_motivo(e)
            audit.log(numero + ' | Marcador: ' + motivo)
            prod_alerta(db, p, 'Marcador Tiny', motivo, audit)



def prod_marcar_erro_etiqueta(db,p,audit):
    import requests
    from tiny_client import obter_token, API

    nf = p['nf']
    marcador = 'erro_etiqueta'
    url = API.rstrip('/') + f"/pedidos/{p['id']}/marcadores"

    def chamar(metodo,dados=None):
        time.sleep(3)
        return requests.request(
            metodo,url,
            headers={'Authorization':'Bearer '+obter_token()},
            json=dados,timeout=30,allow_redirects=False
        )

    def consultar():
        resp = chamar('GET')
        prod_exigir(resp.status_code==200,
                    'Consulta marcadores HTTP '+str(resp.status_code))
        dados = resp.json()
        prod_exigir(isinstance(dados,list),'Marcadores invalidos')
        return {str(t['descricao']).strip() for t in dados}

    try:
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS marcadores_erro_etiqueta (nf TEXT PRIMARY KEY, estado TEXT NOT NULL)')

        registro = db.execute(
            'SELECT estado FROM marcadores_erro_etiqueta WHERE nf=?',
            (nf,)
        ).fetchone()

        anteriores = consultar()

        prod_exigir(
            not any(t.casefold()=='shopmix' for t in anteriores),
            'Marcador shopmix existente; exige conferencia'
        )

        if not any(t.casefold()==marcador for t in anteriores):
            prod_exigir(not registro,'Inclusao anterior exige conferencia')

            with db:
                db.execute(
                    "INSERT INTO marcadores_erro_etiqueta VALUES (?,'ENVIANDO')",
                    (nf,)
                )

            resp = chamar('POST',[{'descricao':marcador}])
            audit.log(p['numero']+' | Marcador erro HTTP '+str(resp.status_code))

            depois = consultar()
            prod_exigir(
                any(t.casefold()==marcador for t in depois),
                'Marcador erro_etiqueta nao confirmado'
            )
            prod_exigir(
                anteriores.issubset(depois),
                'Marcadores anteriores exigem conferencia'
            )

        with db:
            db.execute(
                "INSERT OR REPLACE INTO marcadores_erro_etiqueta VALUES (?,'OK')",
                (nf,)
            )

        audit.log(p['numero']+' | Marcador erro_etiqueta confirmado')
        return True

    except Exception as e:
        motivo = prod_motivo(e)
        audit.log(p['numero']+' | Falha marcador: '+motivo)
        prod_alerta(db,p,'Marcador erro_etiqueta',motivo,audit)
        return False


def prod_avulsa_banco():
    import sqlite3
    d = sqlite3.connect(BASE/'instance'/'saidas_avulsas_shopmix.db', timeout=15)
    d.row_factory = sqlite3.Row
    d.execute('PRAGMA synchronous=FULL')
    d.execute("""CREATE TABLE IF NOT EXISTS saidas (
        nf TEXT PRIMARY KEY, produto TEXT NOT NULL, quantidade TEXT NOT NULL,
        referencia TEXT NOT NULL UNIQUE, estado TEXT NOT NULL,
        id_mov TEXT, plano TEXT NOT NULL, atualizado TEXT NOT NULL)""")
    d.commit()
    return d


def prod_avulsa_registro(nf):
    import sqlite3
    f = BASE/'instance'/'saidas_avulsas_shopmix.db'
    if not f.exists(): return None
    with closing(sqlite3.connect(f.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as d:
        d.row_factory=sqlite3.Row
        r=d.execute('SELECT * FROM saidas WHERE nf=?',(str(nf),)).fetchone()
        return dict(r) if r else None


def prod_avulsa_agora():
    return datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat()


def prod_avulsa_prova(r,h):
    from decimal import Decimal
    from conferencia_estoque import analisar
    q=Decimal(r['quantidade']); nf=r['nf']; pid=r['produto']
    pl=json.loads(r['plano'])
    prod_exigir(r['referencia']=='ZETRO-BAIXA-NF-'+nf and pl['deposito']==str(prod_cfg()['depositos']['shopmix']), 'Plano avulso divergente')
    e,s,ent,ids=analisar(nf,q,h)
    prod_exigir(e=='SEM_SAIDA_VINCULADA_ENCONTRADA' and not s and not ent and not ids, 'Baixa fiscal posterior ou divergente; conferir duplicidade')
    ms=[m for m in h if str(m.get('observacao',''))==r['referencia']]
    prod_exigir(len(ms)==1,'Saida avulsa nao comprovada ou duplicada')
    m=ms[0]; mid=str(m.get('id',''))
    prod_exigir(mid.isdigit() and int(mid)>0 and mid not in pl['ids_antes']
        and str(m.get('idProduto'))==pid and str(m.get('idDeposito'))==pl['deposito']
        and str(m.get('tipo')).upper()=='S' and Decimal(str(m.get('quantidade')))==q
        and Decimal(str(m.get('preco')))==0 and str(m.get('origem'))=='api'
        and str(m.get('idOrigem'))=='0' and not m.get('objOrigem')
        and (not r['id_mov'] or str(r['id_mov'])==mid), 'Movimento avulso divergente')
    return mid


def prod_avulsa_confirmar(db,r):
    from conferencia_estoque import movimentos
    from baixa_shopmix import consulta
    mid=prod_avulsa_prova(r,movimentos(r['produto'],consulta))
    with closing(prod_avulsa_banco()) as a:
        with a:
            a.execute('UPDATE saidas SET estado=?, id_mov=?, atualizado=? WHERE nf=?',('CONFIRMADA',mid,prod_avulsa_agora(),r['nf']))
    with db:
        db.execute("UPDATE operacoes SET estado='ESTOQUE_OK', detalhe='Saida avulsa Shop Mix confirmada', atualizado=? WHERE nf=? AND estado IN ('ESTOQUE_ENVIANDO','AVULSA_PENDENTE')",(prod_avulsa_agora(),r['nf']))
    return mid


def prod_avulsa_enviar(db,p,audit,logs,saldo):
    from decimal import Decimal
    from baixa_shopmix import consulta
    from expedicao import post
    from conferencia_estoque import analisar,movimentos
    from transferencia_shopmix_v2 import saldos
    nf=str(p['nf']); pid=str(p['produto']); q=Decimal(str(p['q']))
    dep=str(prod_cfg()['depositos']['shopmix']); ref='ZETRO-BAIXA-NF-'+nf
    prod_exigir(dep=='730722976' and q>0 and q==q.to_integral_value(),'Deposito ou quantidade divergente')
    prod_exigir(not prod_avulsa_registro(nf),'Saida avulsa anterior; nao repetir')
    precos=consulta('/produtos/'+pid).get('precos') or {}
    prod_exigir(Decimal(str(precos.get('precoCusto')))==Decimal(str(precos.get('precoCustoMedio')))==0,'Custo diferente da convencao zero; revisar')
    estoque=consulta('/estoque/'+pid)
    ds=[d for d in estoque['depositos'] if str(d['id'])==dep]
    prod_exigir(len(ds)==1 and Decimal(str(ds[0]['saldo']))>=q and Decimal(str(ds[0]['disponivel']))>=q,'Estoque Tiny Shop Mix insuficiente')
    h=movimentos(pid,consulta); e,s,ent,ids=analisar(nf,q,h)
    prod_exigir(e=='SEM_SAIDA_VINCULADA_ENCONTRADA' and not s and not ent and not ids,'NF ja movimentada; nao repetir')
    prod_exigir(not any(str(m.get('observacao',''))==ref for m in h),'Referencia avulsa ja existente')
    antes=saldos(pid)
    prod_exigir(antes['geral']<q and antes['shopmix']>=q,'Cenario de estoque mudou; reavaliar')
    pl={'deposito':dep,'ids_antes':sorted(str(m['id']) for m in h),'saldos':{k:str(v) for k,v in antes.items()}}
    with closing(prod_avulsa_banco()) as a:
        with a:
            a.execute('INSERT INTO saidas VALUES (?,?,?,?,?,?,?,?)',(nf,pid,str(q),ref,'ENVIANDO',None,json.dumps(pl),prod_avulsa_agora()))
    # Journal duravel antes do POST. Se o processo cair, nunca reenvia.
    prod_estado(db,p,'ESTOQUE_ENVIANDO','Saida avulsa Shop Mix')
    audit.log(p['numero']+' | SAIDA AVULSA '+ref+' | '+str(q))
    try:
        r=post('/estoque/'+pid,{'tipo':'S','quantidade':int(q),'precoUnitario':0,'deposito':{'id':int(dep)},'data':datetime.now(ZoneInfo('America/Sao_Paulo')).strftime('%Y-%m-%d %H:%M:%S'),'observacoes':ref})
        mid=str(r.json()['idLancamento'])
        prod_exigir(mid.isdigit() and int(mid)>0,'ID de movimento ausente')
        with closing(prod_avulsa_banco()) as a:
            with a: a.execute('UPDATE saidas SET id_mov=?, atualizado=? WHERE nf=?',(mid,prod_avulsa_agora(),nf))
        # Conferir movimento antes de liberar. Saldo pode mudar por vendas externas;
        # o ID e a referencia fiscal sao a prova, nao apenas a diferenca de saldo.
        mid=prod_avulsa_confirmar(db,prod_avulsa_registro(nf))
        audit.log(p['numero']+' | SAIDA AVULSA CONFIRMADA | ID '+mid)
    except Exception:
        with closing(prod_avulsa_banco()) as a:
            with a: a.execute("UPDATE saidas SET estado='INCERTA', atualizado=? WHERE nf=? AND estado!='CONFIRMADA'",(prod_avulsa_agora(),nf))
        raise


def prod_avulsa_reconciliar(db,audit):
    # Reconciliacao somente leitura remota, sem retry do POST.
    with closing(prod_avulsa_banco()) as a:
        regs=[dict(r) for r in a.execute('SELECT * FROM saidas')]
    for r in regs:
        try:
            if r['estado']=='CONFIRMADA':
                from conferencia_estoque import movimentos
                from baixa_shopmix import consulta
                prod_avulsa_prova(r,movimentos(r['produto'],consulta))
                op=prod_registro(db,r['nf'])
                if op and op['estado'] in ('ESTOQUE_ENVIANDO','AVULSA_PENDENTE'):
                    prod_avulsa_confirmar(db,r)
            elif r['estado'] in ('ENVIANDO','INCERTA','DIVERGENTE'):
                mid=prod_avulsa_confirmar(db,r)
                audit.log(r['nf']+' | SAIDA AVULSA RECUPERADA '+mid)
        except Exception as exc:
            with closing(prod_avulsa_banco()) as a:
                with a: a.execute("UPDATE saidas SET estado='DIVERGENTE', atualizado=? WHERE nf=? AND estado='CONFIRMADA'",(prod_avulsa_agora(),r['nf']))
            motivo=prod_motivo(exc)
            audit.log(r['nf']+' | AVULSA PENDENTE/INCONSISTENTE | '+motivo)
            op=prod_registro(db,r['nf']) or {}
            try: prod_alerta(db,{'nf':r['nf'],'numero':op.get('numero',r['nf']),'sku_tiny':op.get('sku','--')},'Saida avulsa',motivo,audit)
            except Exception: pass


def prod_avulsa_conflitos(p):
    with closing(prod_avulsa_banco()) as a:
        r=a.execute("SELECT nf FROM saidas WHERE produto=? AND estado!='CONFIRMADA' LIMIT 1",(str(p['produto']),)).fetchone()
    prod_exigir(not r,'Saida avulsa incerta ou divergente: '+str(r['nf'] if r else ''))


def prod_reserva_compra_incerta(db,sku):
    # Reserva conservadora: nao presume que a compra anterior falhou.
    return int(db.execute("SELECT COALESCE(SUM(quantidade),0) FROM operacoes WHERE sku=? AND estado='COMPRA_INCERTA'",(sku,)).fetchone()[0])




def prod_fila_chave(p):
    return str(p['id']), str(p['nf'])


def prod_fila_estado(db,p,estado,detalhe=''):
    with db:
        db.execute("""
            UPDATE envio_manual
            SET estado=?, detalhe=?, atualizado=?
            WHERE pedido_id=? AND nf=?
              AND estado IN ('PENDENTE','PROCESSANDO')
        """,(
            estado, detalhe[:300],
            datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat(),
            str(p['id']), str(p['nf'])
        ))


def prod_fila_finalizar(db):
    agora=datetime.now(
        ZoneInfo('America/Sao_Paulo')
    ).isoformat()

    with db:
        db.execute("""
            UPDATE envio_manual
            SET estado='CONFIRMADO',
                detalhe='Compra confirmada',
                atualizado=?
            WHERE estado!='CONFIRMADO'
              AND EXISTS (
                SELECT 1 FROM operacoes o
                WHERE o.pedido_id=envio_manual.pedido_id
                  AND o.nf=envio_manual.nf
                  AND o.estado='COMPRA_CONFIRMADA'
            )
        """,(agora,))

        db.execute("""
            UPDATE envio_manual
            SET estado='REVISAR',
                detalhe='Processamento sem confirmacao; conferir',
                atualizado=?
            WHERE estado='PROCESSANDO'
        """,(agora,))


def prod_fila_prioridades(db,candidatos):
    prod_fila_finalizar(db)

    elegiveis={prod_fila_chave(p) for p in candidatos}

    pendentes=list(db.execute("""
        SELECT pedido_id,nf FROM envio_manual
        WHERE estado='PENDENTE'
    """))

    prioridades=set()

    for r in pendentes:
        chave=(str(r['pedido_id']),str(r['nf']))

        if chave in elegiveis:
            prioridades.add(chave)
        else:
            prod_fila_estado(
                db,{'id':chave[0],'nf':chave[1]},
                'REVISAR',
                'Pedido nao elegivel pelas regras atuais'
            )

    return prioridades


def producao_main(selecionados=None):
    from credenciais_shopmix import obter_credenciais
    from resiliencia_shopmix import Sessao
    from baixa_shopmix import consulta
    from expedicao import linha
    from preparar_shopmix import preparar
    from decimal import Decimal
    cfg=prod_cfg(); os.umask(0o077); AUDITORIA.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (AUDITORIA/'robo.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print('Ciclo ignorado: robo.lock ocupado',flush=True)
            return 75 if selecionados is not None else 0
        with closing(prod_banco()) as db:
            audit=Auditoria(['Automatico' if selecionados is None else 'Manual'])
            audit.dados['modo']='Producao Shop Mix em fases' if selecionados is None else 'Envio manual Shop Mix'
            audit.salvar()
            sess=None; erros=0
            manuais=set()
            def falha(p,etapa,e):
                motivo=prod_motivo(e)
                audit.log(p['numero']+' | '+etapa+' | '+motivo)
                if prod_fila_chave(p) in manuais:
                    prod_fila_estado(
                        db,p,'REVISAR',etapa+' | '+motivo
                    )

                prod_alerta(db,p,etapa,motivo,audit)
                registro = prod_registro(db,p['nf'])
                if registro and registro['estado']=='ETIQUETA_BLOQUEADA':
                    if isinstance(e,ProducaoBloqueio) and str(e).startswith('ETIQUETA_NAO_PRONTA:'):
                        prod_marcar_erro_etiqueta(db,p,audit)
            try:
                if selecionados is None:
                    from jobs import solicitar_sincronizacao_producao
                    jid=solicitar_sincronizacao_producao()
                    audit.log(f'Sincronizacao de hoje | Job {jid}')
                    aguardar_job(jid,audit,limite=900)
                    # Reconcilia somente a antiga NF 20282, se a baixa fiscal real estiver comprovada.
                    try: prod_reconciliar_46(db,audit)
                    except Exception as e: audit.log('NF antiga tamanho 46: '+prod_motivo(e))
                    prod_avulsa_reconciliar(db,audit)
                candidatos=prod_candidatos(cfg,db,selecionados)
                if selecionados is not None:
                    encontrados={(str(x['id']),str(x['nf'])) for x in candidatos}
                    faltantes=selecionados-encontrados
                    if faltantes:
                        erros+=len(faltantes)
                        audit.log('Pedidos manuais nao elegiveis: '+str(sorted(faltantes)))
                # Priorizar etiquetas prontas. Limitar o lote para nao acumular expedicoes se o portal falhar.
                if selecionados is None:
                    manuais=prod_fila_prioridades(db,candidatos)

                candidatos.sort(key=lambda p: (
                    0 if prod_fila_chave(p) in manuais else 1,
                    0 if (prod_registro(db,p['nf']) or {}).get('estado')=='ETIQUETA_PRONTA' else 1,
                    int(p['numero'])
                ))

                audit.log(f'{len(manuais)} pedidos com prioridade manual')
                audit.log(f'{len(candidatos)} candidatos | linho 40, 44, 46 | corte seguro')
                elegiveis=[]
                for p in candidatos:
                    try:
                        prod_antigos(p['nf']); prod_conflitos(db,p)
                        r=prod_registro(db,p['nf'])
                        if not r or r['estado']=='AVULSA_PENDENTE':
                            prod_exigir(not linha('SELECT 1 FROM exp_itens WHERE pedido_id=? OR nota_id=?',(p['id'],p['nf'])),'Expedicao anterior')
                            # A rotina prod_estoque ja comprova o historico fiscal antes da escrita.
                        elegiveis.append(p)
                    except Exception as e:
                        erros+=1; falha(p,'Elegibilidade Tiny',e)
                # Pre-checagem BOX agrupada, somente leitura, antes de movimentar o Tiny.
                liberados=[]; saldos={}
                listagem_previa=None
                if elegiveis:
                    sess=Sessao(*obter_credenciais()); sess.registrar=audit.log
                    for p in elegiveis:
                        if len(liberados)>=10: break

                        if prod_fila_chave(p) in manuais:
                            prod_fila_estado(
                                db,p,'PROCESSANDO',
                                'Processamento Shop Mix'
                            )
                        try:
                            sku=p['sku_shopmix']
                            if prod_reserva_compra_incerta(db,sku):
                                if listagem_previa is None:
                                    listagem_previa=prod_listagem(sess)
                                prod_sem_compra(db,p,listagem_previa)
                            if sku not in saldos:
                                saldos[sku]=prod_box(sess,p)-prod_reserva_compra_incerta(db,sku)
                                audit.log(p['numero']+' | Saldo BOX conservador: '+str(saldos[sku]))
                            prod_exigir(saldos[sku]>=p['q'],f'Estoque insuficiente na Shop Mix | disponivel: {saldos[sku]} | necessario: {p["q"]}')
                            saldos[sku]-=p['q']; liberados.append(p)
                        except Exception as e:
                            erros+=1; falha(p,'Estoque real Shop Mix',e)
                # Fase Tiny: nao usa navegador.
                fila=[]
                for p in liberados:
                    try:
                        audit.log(p['numero']+' | TINY: estoque, expedicao e etiqueta')
                        r=prod_registro(db,p['nf'])
                        prod_conflitos(db,p)
                        if not r or r['estado']=='AVULSA_PENDENTE': prod_estoque(db,p,audit)
                        r=prod_registro(db,p['nf'])
                        if r['estado']=='ETIQUETA_PRONTA':
                            prod_comprovar_estoque(p)
                            pack=preparar(p['numero'])
                        else:
                            prod_exigir(r['estado'] in ('ESTOQUE_OK','EXPEDICAO_AUTORIZADA','ETIQUETA_BLOQUEADA'),'Etapa anterior nao confirmada')
                            pack=prod_expedir(db,p,audit)
                        # Revalidar vinculo fiscal e comercial na fase API, inclusive se etiqueta ja pronta.
                        remoto=consulta('/pedidos/'+p['id']); vinc=remoto.get('idNotaFiscal') or (remoto.get('notaFiscal') or {}).get('id')
                        prod_exigir(str(vinc)==p['nf'] and str(remoto.get('situacao')) in ('1','4','5','7'),'Pedido alterado/cancelado')
                        its=pack['produtos']
                        prod_exigir(str(pack['nota_fiscal'])==p['nf'] and len(its)==1 and its[0]['sku_shopmix']==p['sku_shopmix'] and Decimal(str(its[0]['quantidade']))==p['q'],'Pacote divergente')
                        fila.append((p,pack))
                    except Exception as e:
                        erros+=1; falha(p,'Tiny: estoque, expedicao e etiqueta',e)
                # Fase Chrome: reutiliza exatamente a compra comprovada no pedido 20356.
                for p,pack in fila:
                    try:
                        audit.log(p['numero']+' | SHOP MIX: compra da etiqueta pronta')
                        if not prod_compra(db,p,pack,sess,audit):
                            raise ProducaoBloqueio('Compra incerta; nao repetir')
                    except Exception as e:
                        erros+=1; falha(p,'Compra Shop Mix',e)
                if sess is not None: sess.fechar(); sess=None
                # Marcacao no Tiny depois de compra confirmada. Falha nao repete compra.
                try:
                    if selecionados is None:
                        prod_marcar_confirmados(db,audit)
                    else:
                        for pedido,pack in fila:
                            prod_marcar_confirmados(db,audit,somente_nf=pedido['nf'])
                except Exception as e: audit.log('Marcador Shop Mix: '+prod_motivo(e))
                if selecionados is None:
                    prod_fila_finalizar(db)

                audit.encerrar('Concluido' if not erros else 'Erro')
                return 1 if selecionados is not None and erros else 0
            except Exception as e:
                motivo=prod_motivo(e); audit.log('Ciclo interrompido: '+motivo)
                prod_alerta(db,{'nf':'CICLO','numero':'CICLO','sku_tiny':'--'},'Ciclo producao',motivo,audit)
                audit.encerrar('Erro'); return 1
            finally:
                if sess is not None: sess.fechar()


def conciliar_compras_main():
    from decimal import Decimal
    from resiliencia_shopmix import Sessao
    from credenciais_shopmix import obter_credenciais

    AUDITORIA.mkdir(parents=True, exist_ok=True, mode=0o700)

    with (AUDITORIA/'robo.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print('Producao ocupada; conciliacao adiada')
            return 75

        with closing(prod_banco()) as db:
            pendentes = [
                dict(r) for r in db.execute(
                    "SELECT * FROM operacoes WHERE estado IN "
                    "('COMPRA_INCERTA','COMPRA_ENVIANDO')"
                )
            ]

            if not pendentes:
                print('Nenhuma compra pendente de conciliacao')
                return 0

            audit = Auditoria(['Conciliacao diaria'])
            audit.dados['modo'] = 'Conciliacao de compras'
            audit.salvar()

            def pedido(r):
                return {
                    'id':r['pedido_id'],
                    'nf':r['nf'],
                    'numero':r['numero'],
                    'produto':r['produto'],
                    'sku_tiny':r['sku'],
                    'sku_shopmix':r['sku'],
                    'q':r['quantidade']
                }

            def avisar(r,motivo):
                dia = datetime.now(
                    ZoneInfo('America/Sao_Paulo')
                ).date().isoformat()
                audit.log(r['numero']+' | '+motivo)
                prod_alerta(
                    db,pedido(r),'Conciliacao diaria',
                    dia+' | '+motivo,audit
                )

            sess = Sessao(*obter_credenciais())
            sess.registrar = audit.log

            try:
                rows = prod_listagem(sess)
            except Exception as e:
                for r in pendentes:
                    avisar(r,'Falha na listagem: '+prod_motivo(e))
                audit.encerrar('Erro')
                return 1
            finally:
                sess.fechar()

            for r in pendentes:
                try:
                    dados = json.loads(r['detalhe'])
                    ref = 'ZETRO-NF-'+r['nf']

                    prod_exigir(
                        dados['referencia']==ref,
                        'Referencia original divergente'
                    )

                    valor = Decimal(dados['valor'])

                    encontrados = [
                        (mid,d) for mid,d in rows.items()
                        if re.search(re.escape(ref)+r'(?!\d)',d['texto'])
                    ]

                    prod_exigir(
                        len(encontrados)==1,
                        'Compra nao localizada de forma unica'
                    )

                    mid,d = encontrados[0]
                    texto = ' '.join(d['texto'].split())

                    prod_exigir(
                        mid not in dados['ids_antes'],
                        'Compra anterior a tentativa'
                    )

                    prod_exigir(
                        not r['ordem'] or str(r['ordem'])==mid,
                        'Ordem divergente'
                    )

                    preco = re.fullmatch(
                        r'\s*R\$\s*([\d.]+,\d{2})\s*',
                        d['total']
                    )

                    prod_exigir(
                        preco and Decimal(
                            preco.group(1).replace('.','').replace(',','.')
                        )==valor and valor.is_finite() and valor>0,
                        'Valor divergente'
                    )

                    prod_exigir(
                        re.search(
                            r'(?<![\w-])'+re.escape(r['sku'])+r'(?![\w-])',
                            texto,re.I
                        )
                        and re.search(r'\b'+str(r['quantidade'])+r'x\b',texto,re.I)
                        and re.search(r'Pago:\s*Sim',texto,re.I)
                        and 'Ver etiqueta' in texto,
                        'SKU, quantidade, pagamento ou etiqueta divergente'
                    )

                    prod_estado(
                        db,pedido(r),'COMPRA_CONFIRMADA',ref,mid
                    )

                    prod_marcar_confirmados(
                        db,audit,somente_nf=r['nf']
                    )

                    audit.log(r['numero']+' | Compra conciliada: '+mid)

                except Exception as e:
                    avisar(r,prod_motivo(e))

            restantes = db.execute(
                "SELECT COUNT(*) FROM operacoes WHERE estado IN "
                "('COMPRA_INCERTA','COMPRA_ENVIANDO')"
            ).fetchone()[0]

            audit.encerrar('Concluido' if not restantes else 'Erro')
            print('Compras ainda pendentes:',restantes)
            return 0


if __name__=='__main__':
    import sys
    if '--conciliar-compras' in sys.argv[1:]:
        raise SystemExit(conciliar_compras_main())
    if '--producao' in sys.argv[1:]:
        raise SystemExit(producao_main())
    import sys
    if '--piloto' in sys.argv[1:]:
        try:
            raise SystemExit(piloto_main([x for x in sys.argv[1:] if x!='--piloto']))
        except Exception as e:
            print('PILOTO BLOQUEADO:', str(e) if type(e) is RuntimeError else type(e).__name__)
            raise SystemExit(1)
    raise SystemExit(main())
