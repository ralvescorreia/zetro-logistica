import json
import os
import time
import sqlite3
import tempfile
import zipfile
import requests
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urljoin
import socket
import ipaddress
from flask import Blueprint, session, request, redirect, url_for, abort, render_template, flash, send_file, send_from_directory
from pedidos import conectar
from tiny_client import consultar, obter_token, API

BASE = Path(__file__).resolve().parent
PASTA = BASE / 'instance' / 'etiquetas_lotes'
TOKEN = BASE / 'instance' / 'tiny_v2.token'
FORMAS = {'TikTok Shipping','Shein Envios','Shoppe correios','Kwai Envios','Temu Envios'}
DESTINOS = ('Shop Mix','Propria')
LIMITE = 10  # limite conservador por agrupamento, nao limite oficial
bp = Blueprint('expedicao', __name__)

class Bloqueio(Exception):
    pass

def inicializar():
    PASTA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(conectar()) as c, c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS exp_lotes(
          id INTEGER PRIMARY KEY, forma TEXT NOT NULL, forma_id TEXT,
          destino TEXT NOT NULL, grupo_id INTEGER UNIQUE, estado TEXT NOT NULL,
          mensagem TEXT, criado_em TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS exp_itens(
          pedido_id INTEGER PRIMARY KEY, nota_id TEXT NOT NULL UNIQUE,
          numero TEXT, destino TEXT NOT NULL, job_id INTEGER,
          lote_id INTEGER REFERENCES exp_lotes(id), expedicao_id INTEGER UNIQUE,
          estado TEXT NOT NULL, mensagem TEXT);
        CREATE TABLE IF NOT EXISTS exp_tarefas(
          job_id INTEGER PRIMARY KEY, acao TEXT NOT NULL, lote_id INTEGER);
        CREATE TABLE IF NOT EXISTS exp_arquivos(
          lote_id INTEGER NOT NULL REFERENCES exp_lotes(id), nome TEXT NOT NULL,
          PRIMARY KEY(lote_id,nome));
        ''')

def linha(sql, args=()):
    with closing(conectar()) as c:
        r = c.execute(sql,args).fetchone()
        return dict(r) if r else None

def linhas(sql, args=()):
    with closing(conectar()) as c:
        return [dict(r) for r in c.execute(sql,args).fetchall()]

def gravar(sql,args=()):
    with closing(conectar()) as c,c:
        return c.execute(sql,args).lastrowid

def status(c, pid, novo, usuario='Sistema', origem='Expedicao'):
    anterior = c.execute('SELECT status_logistico FROM pedidos WHERE id=?',(pid,)).fetchone()[0]
    if anterior == novo:
        return
    c.execute('UPDATE pedidos SET status_logistico=? WHERE id=?',(novo,pid))
    c.execute('''INSERT INTO historico_logistico(pedido_id,status_anterior,status_novo,usuario,origem)
                 VALUES(?,?,?,?,?)''',(pid,anterior,novo,usuario,origem))

def novo_job(c, acao, lote=None):
    if c.execute("SELECT 1 FROM jobs WHERE tipo='expedicao' AND status IN ('Pendente','Executando')").fetchone():
        raise Bloqueio('Ja existe uma tarefa de expedicao em andamento.')
    j=c.execute("INSERT INTO jobs(tipo,status) VALUES('expedicao','Pendente')").lastrowid
    c.execute('INSERT INTO exp_tarefas VALUES(?,?,?)',(j,acao,lote))
    return j

# ZETRO PILOTO 20261210: guarda restrita
def _exigir_shopmix_piloto(pid,nf,usuario=None,job=None):
    try:
        from baixa_shopmix import configuracao
        if configuracao().get('operacao_liberada') is True:
            from operacao import exigir_producao_expedicao
            exigir_producao_expedicao(pid,nf,usuario=usuario,job=job)
        else:
            from operacao import exigir_piloto_expedicao
            exigir_piloto_expedicao(pid,nf,usuario=usuario,job=job)
    except Exception as e:
        raise Bloqueio('Shop Mix bloqueada: '+(str(e) if type(e) is RuntimeError else type(e).__name__)) from e

def solicitar(ids, usuario):
    try:
        ids=list(dict.fromkeys(int(i) for i in ids))
    except (TypeError,ValueError):
        raise Bloqueio('Selecao invalida.')
    if not ids or len(ids)>25:
        raise Bloqueio('Selecione de 1 a 25 pedidos por vez.')
    if not TOKEN.is_file():
        raise Bloqueio('Token V2 ainda nao configurado.')
    with closing(conectar()) as c,c:
        c.execute('BEGIN IMMEDIATE')
        j=novo_job(c,'expedir')
        for pid in ids:
            p=c.execute('SELECT * FROM pedidos_operacionais WHERE id=?',(pid,)).fetchone()
            if (not p or p['status_logistico']!='Aguardando' or p['destino_efetivo'] not in DESTINOS
                or str(p['situacao']) not in ('1','4','5','7')
                or not c.execute('SELECT 1 FROM itens_fiscais WHERE pedido_id=?',(pid,)).fetchone()):
                raise Bloqueio(f'Pedido {pid} nao elegivel. Confira status, destino e NF.')
            if c.execute('SELECT 1 FROM exp_itens WHERE pedido_id=? OR nota_id=?',(pid,str(p['nota_fiscal']))).fetchone():
                raise Bloqueio('Pedido ou NF ja reservado em uma tentativa anterior.')
            if p['destino_efetivo'] == 'Shop Mix':
                _exigir_shopmix_piloto(pid,p['nota_fiscal'],usuario=usuario)
            c.execute('''INSERT INTO exp_itens(pedido_id,nota_id,numero,destino,job_id,estado)
                         VALUES(?,?,?,?,?,'Fila')''',(pid,str(p['nota_fiscal']),p['numero'],p['destino_efetivo'],j))
            status(c,pid,'Processando',usuario,'Fila expedicao')
    return j

def v3(path, params=None):
    time.sleep(3)
    return consultar(path,params)

def post(path, corpo=None):
    time.sleep(3)
    r=requests.post(API+path,headers={'Authorization':'Bearer '+obter_token()},json=corpo,
                    timeout=90,allow_redirects=False)
    if not 200<=r.status_code<300:
        if path.startswith('/estoque/'):
            try:
                erro = r.json()
                print("ERRO ESTOQUE V3:", r.status_code,
                      erro, flush=True)
            except ValueError:
                print("ERRO ESTOQUE V3:", r.status_code,
                      "Resposta nao JSON", flush=True)
        raise Bloqueio(f'Tiny retornou HTTP {r.status_code}; conferir antes de repetir.')
    return r

def v2(nf):
    time.sleep(3)
    r=requests.post('https://api.tiny.com.br/api2/expedicao.obter.php',data={
        'token':TOKEN.read_text().strip(),'formato':'json','idObjeto':nf,'tipoObjeto':'notafiscal'},timeout=30)
    r.raise_for_status()
    ret=r.json()['retorno']
    if ret.get('status')!='OK':
        raise Bloqueio('API V2 nao localizou a expedicao (codigo '+str(ret.get('codigo_erro','?'))+').')
    e=ret['expedicao']
    if str(e.get('idObjeto'))!=str(nf) or e.get('tipoObjeto')!='notafiscal':
        raise Bloqueio('Objeto da expedicao nao corresponde a NF.')
    return e

def assinatura(itens, fiscal=False):
    total=defaultdict(Decimal)
    for i in itens:
        sku=str(i.get('codigo' if fiscal else 'sku') or '').strip()
        pid=str(i.get('idProduto' if fiscal else 'produto_id') or '')
        q=Decimal(str(i.get('quantidade')))
        if not sku or not pid or not q.is_finite() or q<=0:
            raise Bloqueio('Item fiscal sem SKU, ID ou quantidade valida.')
        total[pid,sku]+=q
    if not total:
        raise Bloqueio('NF sem itens.')
    return dict(total)

def validar(i):
    if i['destino'] == 'Shop Mix':
        _exigir_shopmix_piloto(i['pedido_id'],i['nota_id'],job=i['job_id'])
    p=linha('SELECT * FROM pedidos_operacionais WHERE id=?',(i['pedido_id'],))
    if not p or p['status_logistico']!='Processando' or p['destino_efetivo']!=i['destino'] or str(p['nota_fiscal'])!=i['nota_id']:
        raise Bloqueio('Dados locais ou destino alterados.')
    remoto=v3('/pedidos/'+str(i['pedido_id']))
    nf_id=remoto.get('idNotaFiscal') or (remoto.get('notaFiscal') or {}).get('id')
    if str(nf_id)!=i['nota_id'] or str(remoto.get('situacao')) not in ('1','4','5','7'):
        raise Bloqueio('NF vinculada ou situacao comercial mudou.')
    forma=(remoto.get('transportador') or {}).get('formaEnvio') or {}
    if not isinstance(forma,dict) or forma.get('nome') not in FORMAS or not forma.get('id'):
        raise Bloqueio('Forma de envio nao reconhecida.')
    nf=v3('/notas/'+i['nota_id'])
    if str(nf.get('situacao'))!='6' or nf.get('tipo')!='S':
        raise Bloqueio('NF nao autorizada ou nao e de saida.')
    cache=linhas('SELECT produto_id,sku,quantidade FROM itens_fiscais WHERE pedido_id=?',(i['pedido_id'],))
    if assinatura(nf.get('itens') or [],True)!=assinatura(cache):
        raise Bloqueio('Itens fiscais mudaram; atualizar NF antes de expedir.')
    e=v2(i['nota_id'])
    if str(e.get('idAgrupamento'))!='0' or str(e.get('situacao'))!='0':
        raise Bloqueio('Objeto ja agrupado ou indisponivel. Conferir no Tiny.')
    return (str(forma['id']),forma['nome'],i['destino']),int(e['id'])

def motivo(exc):
    # Nao grava resposta bruta, URLs assinadas, tokens ou dados de clientes.
    if isinstance(exc,Bloqueio): return str(exc)
    if isinstance(exc,requests.HTTPError) and exc.response is not None:
        resposta = exc.response
        if resposta.status_code == 400:
            try:
                msg = str(resposta.json().get('mensagem','')).casefold()
                if 'a etiqueta ainda não está pronta para impressão' in msg:
                    return 'ETIQUETA_NAO_PRONTA'
            except (ValueError, AttributeError):
                pass
        return 'HTTP '+str(resposta.status_code)
    return type(exc).__name__

def falha_item(i,msg):
    with closing(conectar()) as c,c:
        c.execute("UPDATE exp_itens SET estado='Bloqueado',mensagem=? WHERE pedido_id=?",(msg,i['pedido_id']))
        status(c,i['pedido_id'],'Erro')

def conferir_grupo(lote, itens):
    g=v3('/expedicao/'+str(lote['grupo_id']))
    reais=sorted((str(e.get('id')),str(e.get('idObjeto'))) for e in g.get('expedicoes') or [])
    esperado=sorted((str(i['expedicao_id']),str(i['nota_id'])) for i in itens)
    if reais!=esperado or str((g.get('formaEnvio') or {}).get('id'))!=str(lote['forma_id']):
        raise Bloqueio('Agrupamento nao corresponde aos objetos e forma esperados.')
    return g

def estado(lid, valor, msg=None):
    gravar('UPDATE exp_lotes SET estado=?,mensagem=? WHERE id=?',(valor,msg,lid))

def baixar_resposta(url):
    # URLs fornecidas pelo Tiny; nunca encaminha token para servidores de etiquetas.
    for _ in range(5):
        u=urlsplit(url)
        if u.scheme not in ('https','http') or not u.hostname or u.username or u.password:
            raise Bloqueio('URL de etiqueta invalida.')
        if u.scheme!='https':
            raise Bloqueio('URL sem HTTPS; confira a etiqueta pelo Tiny.')
        if any(not ipaddress.ip_address(x[4][0]).is_global for x in socket.getaddrinfo(u.hostname,u.port or 443,type=socket.SOCK_STREAM)):
            raise Bloqueio('URL de etiqueta nao publica.')
        r=requests.get(url,stream=True,timeout=(15,60),allow_redirects=False)
        if r.is_redirect:
            url=urljoin(url,r.headers['Location']); r.close(); continue
        return r
    raise Bloqueio('Muitos redirecionamentos da etiqueta.')

def salvar_arquivo(r, pasta, n):
    r.raise_for_status()
    temp=pasta/f'arquivo_{n}.tmp'
    try:
        total=0
        with temp.open('wb') as f:
            for b in r.iter_content(65536):
                total+=len(b)
                if total>40*1024*1024: raise Bloqueio('Etiqueta acima de 40 MB.')
                f.write(b)
        with temp.open('rb') as f: inicio=f.read(4096)
        if inicio.startswith(b'%PDF-'): ext='pdf'
        elif zipfile.is_zipfile(temp): ext='zip'
        elif b'^XA' in inicio: ext='zpl'
        else: raise Bloqueio('Formato nao reconhecido; configure PDF/ZPL no Tiny.')
        nome=f'etiqueta_{n:02d}.{ext}'
        temp.chmod(0o600); temp.replace(pasta/nome)
        return nome
    finally:
        temp.unlink(missing_ok=True)

def etiquetas(lid):
    from etiquetas_individuais import baixar_lote
    return baixar_lote(lid)


def processar_grupo(chave, itens):
    fid,forma,destino=chave
    with closing(conectar()) as c,c:
        lid=c.execute("INSERT INTO exp_lotes(forma,forma_id,destino,estado) VALUES(?,?,?,'Preparando')",(forma,fid,destino)).lastrowid
        c.executemany("UPDATE exp_itens SET lote_id=?,estado='Reservado' WHERE pedido_id=?",[(lid,i['pedido_id']) for i in itens])
    try:
        # Reconfere a reserva imediatamente antes do POST. Nao reusa agrupamento alheio.
        for i in itens:
            p=linha('SELECT * FROM pedidos_operacionais WHERE id=?',(i['pedido_id'],))
            if not p or p['status_logistico']!='Processando' or p['destino_efetivo']!=destino or str(p['nota_fiscal'])!=i['nota_id']:
                raise Bloqueio('Destino ou dados locais alterados antes de agrupar.')
        estado(lid,'Criando')
        r=post('/expedicao',{'idsExpedicoes':[i['expedicao_id'] for i in itens]})
        gid=int(r.json()['id'])
        if gid<=0: raise Bloqueio('ID do agrupamento invalido.')
        gravar("UPDATE exp_lotes SET grupo_id=?,estado='Agrupado' WHERE id=?",(gid,lid))
        lote=linha('SELECT * FROM exp_lotes WHERE id=?',(lid,))
        g=conferir_grupo(lote,itens)
        if any(str(x.get('situacao'))!='1' for x in g['expedicoes']):
            raise Bloqueio('Situacao do objeto diferente do teste validado.')
        estado(lid,'Concluindo')
        post(f'/expedicao/{gid}/concluir')
        conferir_grupo(lote,itens)
        # O POST aceito e a conferencia dos objetos registram a conclusao no ERP,
        # nao a postagem fisica nem o encaminhamento ao fulfillment.
        with closing(conectar()) as c,c:
            c.execute("UPDATE exp_lotes SET estado='Concluido' WHERE id=?",(lid,))
            c.execute("UPDATE exp_itens SET estado='Concluido' WHERE lote_id=?",(lid,))
            for i in itens: status(c,i['pedido_id'],'Expedido')
    except Exception as e:
        anterior=linha('SELECT estado FROM exp_lotes WHERE id=?',(lid,))['estado']
        msg=anterior+': '+motivo(e)
        with closing(conectar()) as c,c:
            c.execute("UPDATE exp_lotes SET estado='Conferencia',mensagem=? WHERE id=?",(msg,lid))
            c.execute("UPDATE exp_itens SET estado='Bloqueado',mensagem=? WHERE lote_id=?",(msg,lid))
            for i in itens: status(c,i['pedido_id'],'Erro')
        return False
    try:
        etiquetas(lid)
    except Exception as e:
        estado(lid,'Etiquetas pendentes',motivo(e))
        return False
    return True

def executar_job(jid):
    tarefa=linha('SELECT * FROM exp_tarefas WHERE job_id=?',(jid,))
    if not tarefa: raise Bloqueio('Tarefa inexistente.')
    if tarefa['acao']=='etiquetas':
        lid=tarefa['lote_id']
        try: etiquetas(lid)
        except Exception as e:
            estado(lid,'Etiquetas pendentes',motivo(e)); raise
        return 'Etiquetas recuperadas'
    itens=linhas("SELECT * FROM exp_itens WHERE job_id=? AND estado='Fila'",(jid,))
    grupos=defaultdict(list); falhas=0; ok=0
    for i in itens:
        try:
            chave,eid=validar(i)
            gravar("UPDATE exp_itens SET expedicao_id=?,estado='Validado' WHERE pedido_id=?",(eid,i['pedido_id']))
            i['expedicao_id']=eid; grupos[chave].append(i)
        except Exception as e:
            falha_item(i,motivo(e)); falhas+=1
    for chave, grupo in grupos.items():
        for a in range(0,len(grupo),LIMITE):
            parte=grupo[a:a+LIMITE]
            if processar_grupo(chave,parte): ok+=len(parte)
            else: falhas+=len(parte)
    return f'{ok} pedidos com etiquetas; {falhas} exigem conferencia/etiquetas'

def registrar_teste():
    # Pedido ja concluido pelo usuario, sem novo POST ao Tiny.
    with closing(conectar()) as c,c:
        c.execute('BEGIN IMMEDIATE')
        p=c.execute('SELECT * FROM pedidos WHERE id=759927097 AND CAST(nota_fiscal AS TEXT)=\'759927102\'').fetchone()
        if not p: return False
        if c.execute('SELECT 1 FROM exp_itens WHERE pedido_id=? OR nota_id=?',(p['id'],'759927102')).fetchone(): return False
        lid=c.execute("INSERT INTO exp_lotes(forma,forma_id,destino,grupo_id,estado) VALUES('TikTok Shipping','755064186','Teste',742464619,'Concluido')").lastrowid
        c.execute("INSERT INTO exp_itens(pedido_id,nota_id,numero,destino,lote_id,expedicao_id,estado) VALUES(?,?,?,?,?,743209737,'Concluido')",(p['id'],'759927102',p['numero'],'Teste',lid))
        if p['status_logistico'] in ('A conferir','Aguardando','Nao validado'):
            status(c,p['id'],'Expedido','admin','Teste Tiny confirmado')
    return True

@bp.before_request
def autenticacao():
    if 'usuario' not in session: return redirect('/login')
    if request.method=='POST':
        from app import validar_csrf
        validar_csrf()

@bp.route('/expedicoes')
def pagina():
    from app import csrf_token
    destino=request.args.get('destino','')
    busca=request.args.get('busca','').strip()[:100]
    filtro=""" FROM pedidos_operacionais p WHERE p.status_logistico='Aguardando'
      AND p.destino_efetivo IN ('Shop Mix','Propria') AND p.situacao IN (1,4,5,7)
      AND EXISTS(SELECT 1 FROM itens_fiscais i WHERE i.pedido_id=p.id)
      AND NOT EXISTS(SELECT 1 FROM exp_itens e WHERE e.pedido_id=p.id OR e.nota_id=p.nota_fiscal)"""
    args=[]
    if destino in DESTINOS: filtro+=' AND p.destino_efetivo=?'; args.append(destino)
    if busca: filtro+=' AND (instr(CAST(p.numero AS TEXT),?)>0 OR instr(lower(p.marketplace),lower(?))>0)'; args.extend([busca,busca])
    total=linha('SELECT COUNT(*) AS n'+filtro,args)['n']; paginas=max(1,(total+24)//25)
    pg=max(1,min(request.args.get('pagina',1,type=int),paginas))
    pedidos=linhas('SELECT p.*'+filtro+' ORDER BY date(p.data_pedido),p.id LIMIT 25 OFFSET ?',args+[(pg-1)*25])
    lotes=linhas('SELECT l.*, (SELECT COUNT(*) FROM exp_itens e WHERE e.lote_id=l.id) AS total FROM exp_lotes l ORDER BY id DESC LIMIT 50')
    for l in lotes:
        l['arquivos']=linhas('SELECT nome FROM exp_arquivos WHERE lote_id=? ORDER BY nome',(l['id'],))
        l['pedidos']=linhas('SELECT numero FROM exp_itens WHERE lote_id=? ORDER BY numero',(l['id'],))
    falhas=linhas("SELECT e.*, j.status AS job_status FROM exp_itens e LEFT JOIN jobs j ON j.id=e.job_id WHERE e.lote_id IS NULL ORDER BY e.job_id DESC LIMIT 100")
    ativo=linha("SELECT id,status FROM jobs WHERE tipo='expedicao' AND status IN ('Pendente','Executando')")
    return render_template('expedicoes.html',csrf=csrf_token(),pedidos=pedidos,lotes=lotes,falhas=falhas,ativo=ativo,pg=pg,paginas=paginas,total=total,destino=destino,busca=busca)

@bp.post('/expedicoes/executar')
def executar_page():
    try:
        if request.form.get('confirmar')!='sim': raise Bloqueio('Confirme a verificacao das etiquetas e pedidos.')
        j=solicitar(request.form.getlist('ids'),session['usuario']); flash(f'Job {j} enfileirado.','success')
    except (Bloqueio,sqlite3.IntegrityError) as e: flash(motivo(e),'error')
    return redirect(url_for('expedicao.pagina'))

@bp.post('/expedicoes/<int:lid>/etiquetas')
def etiquetas_page(lid):
    try:
        with closing(conectar()) as c,c:
            c.execute('BEGIN IMMEDIATE')
            l=c.execute('SELECT * FROM exp_lotes WHERE id=?',(lid,)).fetchone()
            if not l or l['estado'] not in ('Concluido','Etiquetas pendentes','Etiquetas OK'): raise Bloqueio('Lote nao concluido.')
            novo_job(c,'etiquetas',lid)
        flash('Recuperacao de etiquetas enfileirada.','success')
    except (Bloqueio,sqlite3.IntegrityError) as e: flash(motivo(e),'error')
    return redirect(url_for('expedicao.pagina'))

@bp.post('/expedicoes/<int:pid>/reavaliar')
def reavaliar(pid):
    # Apenas falhas anteriores a qualquer tentativa de criar agrupamento.
    with closing(conectar()) as c,c:
        c.execute('BEGIN IMMEDIATE')
        e=c.execute('''SELECT e.*,j.status AS job_status FROM exp_itens e JOIN jobs j ON j.id=e.job_id WHERE pedido_id=?''',(pid,)).fetchone()
        if not e or e['lote_id'] is not None or e['job_status'] not in ('Erro','Concluido'):
            abort(409)
        p=c.execute('SELECT status_logistico FROM pedidos WHERE id=?',(pid,)).fetchone()
        if not p or p[0] not in ('Erro','Processando','A conferir'): abort(409)
        c.execute('DELETE FROM exp_itens WHERE pedido_id=?',(pid,))
        status(c,pid,'A conferir',session['usuario'],'Reavaliacao antes do envio')
    flash('Pedido devolvido para conferência.','success')
    return redirect(url_for('expedicao.pagina'))

@bp.get('/expedicoes/<int:lid>/arquivo/<nome>')
def arquivo(lid,nome):
    if not linha("SELECT 1 FROM exp_arquivos a JOIN exp_lotes l ON l.id=a.lote_id WHERE a.lote_id=? AND a.nome=? AND l.estado='Etiquetas OK'",(lid,nome)): abort(404)
    r=send_from_directory(PASTA/str(lid),nome,as_attachment=request.args.get('ver')!='1' or not nome.endswith('.pdf'),max_age=0)
    r.headers['Cache-Control']='private, no-store'; r.headers['X-Content-Type-Options']='nosniff'
    return r

@bp.post('/expedicoes/baixar')
def baixar():
    ids=request.form.getlist('lotes',type=int)
    if not ids or len(ids)>50: abort(400)
    f=tempfile.TemporaryFile(dir=PASTA)
    try:
        with zipfile.ZipFile(f,'w',compression=zipfile.ZIP_STORED) as z:
            for lid in set(ids):
                lote=linha("SELECT * FROM exp_lotes WHERE id=? AND estado='Etiquetas OK'",(lid,))
                if not lote: raise Bloqueio('Lote sem etiquetas prontas.')
                for a in linhas('SELECT nome FROM exp_arquivos WHERE lote_id=?',(lid,)):
                    z.write(PASTA/str(lid)/a['nome'],f"lote_{lid}/{a['nome']}")
        f.seek(0)
        r=send_file(f,mimetype='application/zip',as_attachment=True,download_name='zetro_etiquetas.zip',max_age=0)
        r.headers['Cache-Control']='private, no-store'; return r
    except Exception:
        f.close(); raise
