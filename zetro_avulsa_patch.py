#!/usr/bin/env python3
"""Install locally under robo.lock. No remote writes during installation.
New direct stock outflow journal; deliberately leaves purchase uncertainty intact.
"""
import ast, os, sys, shutil, sqlite3, json, fcntl, tempfile
from pathlib import Path
from datetime import datetime
from contextlib import closing

BASE = Path(__file__).resolve().parent
if not (BASE/'operacao.py').exists():
    BASE = Path.cwd()

HELPERS = '''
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

'''

# The exact installed functions are patched by AST, never a broad string replace.
def fun(src,name):
    ns=[n for n in ast.parse(src).body if isinstance(n,ast.FunctionDef) and n.name==name]
    if len(ns)!=1: raise RuntimeError('Funcao ausente/ambigua: '+name)
    n=ns[0]; lines=src.splitlines(keepends=True); start=sum(map(len,lines[:n.lineno-1])); end=sum(map(len,lines[:n.end_lineno])); return src[start:end],start,end

def replace_once(s,a,b):
    if s.count(a)!=1: raise RuntimeError('Trecho divergente: '+a[:110])
    return s.replace(a,b,1)

def edit(src,name,fn):
    old,a,b=fun(src,name); new=fn(old); return src[:a]+new+src[b:]

def candidate(s):
    tree=ast.parse(s); matches=[]
    for n in ast.walk(tree):
        if isinstance(n,ast.Compare) and len(n.ops)==1 and isinstance(n.ops[0],ast.NotIn) and isinstance(n.left,ast.Subscript) and isinstance(n.left.slice,ast.Constant) and n.left.slice.value=='estado':
            c=n.comparators[0]
            if isinstance(c,(ast.Tuple,ast.List,ast.Set)) and {'ESTOQUE_OK','EXPEDICAO_AUTORIZADA'} <= {x.value for x in c.elts if isinstance(x,ast.Constant)}:
                matches.append(c)
    if len(matches)!=1: raise RuntimeError('Filtro de candidatos divergente; nenhuma alteracao')
    c=matches[0]; old=ast.get_source_segment(s,c)
    return replace_once(s,old,old[:-1]+", 'AVULSA_PENDENTE'"+old[-1])

def estoque(s):
    a=s.index("    if acao=='PROPOR_BAIXA_CONFIRMAR_AUSENCIA':")
    b=s.index("    elif acao=='PROPOR_CORRECAO_GERAL_SHOPMIX':",a)
    return s[:a]+'''    if acao=='PROPOR_BAIXA_CONFIRMAR_AUSENCIA':
        prod_exigir(saldo['geral']<q,'NF sem baixa e Geral suficiente; aguardar conciliacao fiscal')
        prod_avulsa_enviar(db,p,audit,logs,saldo)
        return
'''+s[b:]

def prova(s):
    anchor="    if est=='SAIDA_VINCULADA_COMPATIVEL'"
    if s.count(anchor)!=1: raise RuntimeError('Prova divergente')
    return s.replace(anchor,"""    av=prod_avulsa_registro(p['nf'])
    if av:
        prod_exigir(av['estado']=='CONFIRMADA' and av['produto']==str(p['produto']) and Decimal(av['quantidade'])==q,'Saida avulsa sem confirmacao')
        prod_avulsa_prova(av,h)
        return
"""+anchor,1)

def conflitos(s):
    s=replace_once(s,"'RECONCILIADA_MANUAL'): continue","'RECONCILIADA_MANUAL','RECUSADA_SEM_EFEITO'): continue")
    # Separate purchase ambiguity from stock ambiguity. Keep per-NF purchase guard.
    s=replace_once(s,"'ESTOQUE_ENVIANDO','COMPRA_ENVIANDO','COMPRA_INCERTA','EXPEDICAO_INCERTA'","'ESTOQUE_ENVIANDO','COMPRA_ENVIANDO','EXPEDICAO_INCERTA'")
    return s+"    prod_avulsa_conflitos(p)\n"

def main(s):
    s=replace_once(s,'                candidatos=prod_candidatos(cfg,db)','                prod_avulsa_reconciliar(db,audit)\n                candidatos=prod_candidatos(cfg,db)')
    s=replace_once(s,'                        if not r:\n','                        if not r or r[\'estado\']==\'AVULSA_PENDENTE\':\n')
    s=replace_once(s,"                            sku=p['sku_shopmix']","                            sku=p['sku_shopmix']\n                            if prod_reserva_compra_incerta(db,sku):\n                                prod_sem_compra(db,p,prod_listagem(sess))")
    s=replace_once(s,'                                saldos[sku]=prod_box(sess,p)','                                saldos[sku]=prod_box(sess,p)-prod_reserva_compra_incerta(db,sku)\n                                audit.log(p[\'numero\']+\' | Saldo BOX conservador: \'+str(saldos[sku]))')
    s=replace_once(s,'                        if not r: prod_estoque(db,p,audit)','                        prod_conflitos(db,p)\n                        if not r or r[\'estado\']==\'AVULSA_PENDENTE\': prod_estoque(db,p,audit)')
    s=replace_once(s,'        except BlockingIOError: return 0','        except BlockingIOError:\n            print(\'Ciclo ignorado: robo.lock ocupado\',flush=True); return 0')
    return s

def compra(s):
    return replace_once(s,"    # Persistir ANTES do clique;", "    prod_comprovar_estoque(p)\n    # Persistir ANTES do clique;")

def patch(src):
    if 'def prod_avulsa_banco(' in src: raise RuntimeError('Patch ja instalado; nao reinstalar')
    for name,fn in [('prod_estoque',estoque),('prod_comprovar_estoque',prova),('prod_conflitos',conflitos),('prod_candidatos',candidate),('producao_main',main),('prod_compra',compra)]:
        src=edit(src,name,fn)
    _,pos,_=fun(src,'producao_main')
    src=src[:pos]+HELPERS+'\n'+src[pos:]
    compile(src,'operacao.py','exec')
    return src


def backup_db(path,stamp):
    target=path.with_name(path.name+'.'+stamp+'.bak')
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as a, closing(sqlite3.connect(target)) as b:
        a.backup(b)
    os.chmod(target,0o600)
    return target


def liberar_legado(op):
    # Explicit migration of the known rejected NF, no external write.
    from decimal import Decimal
    from baixa_shopmix import consulta
    from conferencia_estoque import analisar,movimentos
    from expedicao import linha
    nf='760042634'; pid='757473294'; q=Decimal('1'); num='20393'
    with closing(op.prod_banco()) as db:
        r=op.prod_registro(db,nf)
        if r and r['estado']=='AVULSA_PENDENTE':
            print('20393 ja migrado'); return
        op.prod_exigir(r and r['estado']=='ESTOQUE_ENVIANDO' and r['detalhe']=='Baixa direta Shop Mix' and not r['ordem'] and str(r['produto'])==pid and r['numero']==num and Decimal(str(r['quantidade']))==q,'20393 mudou; nao migrar')
        op.prod_exigir(not op.prod_avulsa_registro(nf),'Saida avulsa anterior')
        op.prod_exigir(not linha('SELECT 1 FROM exp_itens WHERE pedido_id=? OR nota_id=?',(r['pedido_id'],nf)),'Expedicao existente')
        cat=op.prod_catalogo(op.prod_cfg()); op.prod_exigir(pid in cat,'SKU nao habilitado')
        p={'id':r['pedido_id'],'nf':nf,'numero':num,'produto':pid,'sku_tiny':cat[pid],'sku_shopmix':r['sku'],'q':q}
        h,e,s,ent,ids,saldo=op.prod_historico(p)
        op.prod_exigir(e=='SEM_SAIDA_VINCULADA_ENCONTRADA' and not s and not ent and not ids and not any(str(m.get('observacao',''))=='ZETRO-BAIXA-NF-'+nf for m in h),'Movimentacao existente; nao migrar')
        aux=BASE/'instance'/'baixas_shopmix_homologacao.db'
        with closing(sqlite3.connect(aux.resolve().as_uri()+'?mode=rw',uri=True,timeout=15)) as a:
            anterior=a.execute('SELECT nf,estado,plano,atualizado FROM baixas WHERE nf=?',(nf,)).fetchone()
            op.prod_exigir(anterior and anterior[1] in ('RESPOSTA_NAO_OK_REVISAR','RECUSADA_SEM_EFEITO'),'Estado legado nao comprovado')
            pl=json.loads(anterior[2]); op.prod_exigir(str(pl['nf'])==nf and str(pl['pedido'])==num and str(pl['deposito'])=='730722976' and len(pl['itens'])==1 and str(pl['itens'][0][0])==pid and Decimal(str(pl['itens'][0][1]))==q,'Plano legado divergente')
            with a:
                a.execute('BEGIN IMMEDIATE')
                if anterior[1]=='RESPOSTA_NAO_OK_REVISAR':
                    a.execute('CREATE TABLE IF NOT EXISTS baixas_reconciliadas(nf TEXT,estado TEXT,plano TEXT,atualizado TEXT)')
                    a.execute('INSERT INTO baixas_reconciliadas VALUES (?,?,?,?)',anterior)
                    a.execute("UPDATE baixas SET estado='RECUSADA_SEM_EFEITO',atualizado=? WHERE nf=?",(op.prod_avulsa_agora(),nf))
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS migracoes_avulsa(nf TEXT PRIMARY KEY, registro TEXT NOT NULL, atualizado TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO migracoes_avulsa VALUES(?,?,?)',(nf,json.dumps(r),op.prod_avulsa_agora()))
            db.execute("UPDATE operacoes SET estado='AVULSA_PENDENTE',detalhe='API fiscal recusada sem efeito; nova rota avulsa',atualizado=? WHERE nf=? AND estado='ESTOQUE_ENVIANDO'",(op.prod_avulsa_agora(),nf))
        print('20393 AVULSA_PENDENTE | liberado para reavaliacao automatica, sem baixa no instalador')


def run():
    if sys.argv[1:] not in (['verificar'],['instalar'],['liberar-20393']): raise SystemExit('Uso: python zetro_avulsa_patch.py verificar|instalar|liberar-20393')
    modo=sys.argv[1]; path=BASE/'operacao.py'; sys.path.insert(0,str(BASE)); os.chdir(BASE)
    if modo=='verificar':
        patch(path.read_text()); print('COMPATIBILIDADE E SINTAXE OK; nenhum arquivo alterado'); return
    with (BASE/'instance'/'auditoria_shopmix'/'robo.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise SystemExit('Robo ocupado: nenhuma alteracao. Execute entre ciclos.')
        stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        if modo=='instalar':
            src=path.read_text(); result=patch(src)
            backup=path.with_name('operacao_backup_avulsa_'+stamp+'.py'); shutil.copy2(path,backup)
            print('BACKUP:',backup)
            fd,tmp=tempfile.mkstemp(dir=BASE)
            try:
                with os.fdopen(fd,'w') as f: f.write(result); f.flush(); os.fsync(f.fileno())
                shutil.copymode(path,tmp); os.replace(tmp,path)
            finally:
                if os.path.exists(tmp): os.unlink(tmp)
            print('PATCH INSTALADO | nenhuma chamada de escrita Tiny/Shop Mix')
        import operacao as op
        for name in ('prod_avulsa_enviar','prod_avulsa_reconciliar','prod_avulsa_registro'):
            if not hasattr(op,name): raise RuntimeError('Patch nao carregado')
        for name in ('producao_shopmix.db','baixas_shopmix_homologacao.db'):
            print('BACKUP DB:',backup_db(BASE/'instance'/name,stamp))
        liberar_legado(op)
        print('20384 permanece COMPRA_INCERTA; sem repetir compra. Outros pedidos passam pelas validacoes normais.')

if __name__=='__main__': run()
