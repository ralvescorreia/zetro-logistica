#!/usr/bin/env python3
"""Homologação isolada de baixa de NF na Shop Mix; sem expedição.
Por padrão somente consulta. Escrita exige autorização específica em configuração,
confirmação interativa e verificações recentes. Nunca repete uma escrita incerta.
"""
import argparse
import json
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
from conferencia_estoque import consultar_api, movimentos, analisar, quantidade

BASE = Path(__file__).resolve().parent
PASTA = BASE / 'instance'
URL = 'https://api.tiny.com.br/api2/nota.fiscal.lancar.estoque.php'
TZ = ZoneInfo('America/Sao_Paulo')

class Bloqueio(Exception): pass

def agora(): return datetime.now(TZ).isoformat()

def consulta(endpoint, params=None):
    # GET somente: repetir timeout/conexão, não repetir POST de estoque.
    from requests.exceptions import Timeout, ConnectionError
    for i in range(3):
        try:
            return consultar_api(endpoint, params)
        except (Timeout, ConnectionError):
            if i == 2: raise
            time.sleep(5 * (i + 1))

def configuracao():
    c = json.loads((PASTA/'piloto_shopmix.json').read_text())
    if {k: str(v) for k,v in c['depositos'].items()} != {'geral':'550360893','shopmix':'730722976','reserva':'759990385'}:
        raise Bloqueio('IDs dos depósitos divergentes da configuração homologada')
    return c

def assinatura(itens, idcampo):
    qs = defaultdict(Decimal)
    for item in itens:
        pid = str(item[idcampo])
        if not pid.isdigit() or int(pid)<=0: raise Bloqueio('Produto inválido')
        q = quantidade(item['quantidade'])
        if q != q.to_integral_value(): raise Bloqueio('Quantidade de kits fracionária')
        qs[pid] += q
    if not qs: raise Bloqueio('Sem itens fiscais')
    return dict(qs)

def preparar(nid):
    from estoque_depositos import estoque_por_deposito
    c = configuracao()
    cat = json.loads((PASTA/'produtos_autorizados.json').read_text())
    skus = set(c['produtos_habilitados'])
    pares = [(str(p['produto_id']),p['sku_tiny']) for p in cat['produtos'] if p['sku_tiny'] in skus]
    if len(pares)!=len(skus) or len({p[0] for p in pares})!=len(skus) or {p[1] for p in pares}!=skus:
        raise Bloqueio('Catálogo piloto inconsistente')
    catalogo = dict(pares)
    with closing(sqlite3.connect(f'file:{PASTA / "zetro.db"}?mode=ro',uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        ps = db.execute('SELECT id,numero,nota_fiscal,status_logistico,data_pedido FROM pedidos WHERE CAST(nota_fiscal AS TEXT)=?',(str(nid),)).fetchall()
        if len(ps)!=1 or ps[0]['status_logistico']!='Aguardando':
            raise Bloqueio('NF não corresponde a um único pedido Aguardando')
        p = dict(ps[0])
        if db.execute('SELECT 1 FROM exp_itens WHERE pedido_id=? LIMIT 1',(p['id'],)).fetchone():
            raise Bloqueio('Pedido já registrado na expedição; revisar')
        local = assinatura(db.execute('SELECT produto_id,quantidade FROM itens_fiscais WHERE pedido_id=?',(p['id'],)).fetchall(),'produto_id')
        vinculos = dict(db.execute('SELECT sku_tiny,sku_shopmix FROM vinculos_shopmix').fetchall())
    corte = datetime.fromisoformat(c['data_corte'])
    dp = str(p['data_pedido'])
    try: dia = datetime.fromisoformat(dp).date()
    except ValueError: dia = datetime.strptime(dp[:10],'%d/%m/%Y').date()
    if dia < corte.date() or datetime.now(TZ) < corte:
        raise Bloqueio('Pedido anterior à data de corte ou piloto ainda fora da data de início')
    if not set(local).issubset(catalogo): raise Bloqueio('NF contém produto fora do piloto')
    if any(not str(vinculos.get(catalogo[pid]) or '').strip() for pid in local):
        raise Bloqueio('Vínculo Shop Mix ausente')
    # Conferência remota de vínculo e status, conforme a validação existente em expedicao.py.
    remoto = consulta(f"/pedidos/{p['id']}")
    idnf = remoto.get('idNotaFiscal') or (remoto.get('notaFiscal') or {}).get('id')
    if str(idnf)!=str(nid) or str(remoto.get('situacao')) not in {'1','4','5','7'}:
        raise Bloqueio('NF vinculada ou situação comercial divergente')
    nf = consulta(f'/notas/{nid}')
    if str(nf.get('id'))!=str(nid) or nf.get('tipo')!='S' or str(nf.get('situacao')) not in {'6','7'}:
        raise Bloqueio('NF não confirmada como saída autorizada/DANFE')
    qs = assinatura(nf['itens'],'idProduto')
    if qs!=local: raise Bloqueio('Itens fiscais locais e remotos divergentes')
    alvo = str(c['depositos']['shopmix'])
    situacoes = []
    detalhes = []
    for pid,q in qs.items():
        e,s,ent,ids = analisar(nid,q,movimentos(pid,consulta))
        if e=='SAIDA_VINCULADA_COMPATIVEL' and s=={alvo:q} and not ent:
            situacoes.append('JA_BAIXADO')
        elif e=='SEM_SAIDA_VINCULADA_ENCONTRADA' and not s and not ent and not ids:
            situacoes.append('SEM_SAIDA')
        else: raise Bloqueio(f'Produto {pid}: {e}; exige revisão/correção separada')
        detalhes.append((pid,str(q),e))
    if set(situacoes)=={'JA_BAIXADO'}:
        return {'acao':'JA_BAIXADO','nf':str(nid),'numero':str(nf.get('numero')),'pedido':str(p['numero']),'itens':detalhes,'deposito':alvo}
    if set(situacoes)!={'SEM_SAIDA'}: raise Bloqueio('NF com baixas mistas')
    for pid,q in qs.items():
        s = Decimal(str(estoque_por_deposito(pid)['shopmix']))
        if not s.is_finite() or s<q: raise Bloqueio(f'Saldo Shop Mix insuficiente: {pid}')
    return {'acao':'CONFIRMAR_AUSENCIA','nf':str(nid),'numero':str(nf.get('numero')),'pedido':str(p['numero']),'itens':detalhes,'deposito':alvo}

def banco(caminho):
    db=sqlite3.connect(caminho,timeout=10)
    db.execute('PRAGMA synchronous=FULL')
    db.execute('CREATE TABLE IF NOT EXISTS baixas (nf TEXT PRIMARY KEY, estado TEXT NOT NULL, plano TEXT NOT NULL, atualizado TEXT NOT NULL)')
    db.commit()
    return db

def registrar_tentativa(db,plano):
    # Registro persistido ANTES do POST; até interrupção abrupta impede repetir.
    try:
        with db:
            db.execute('INSERT INTO baixas VALUES (?,?,?,?)',(plano['nf'],'ENVIANDO',json.dumps(plano,ensure_ascii=False),agora()))
    except sqlite3.IntegrityError: raise Bloqueio('Já existe tentativa desta NF. Conferência manual obrigatória; não repetir.')

def atualizar(db,nf,estado):
    with db: db.execute('UPDATE baixas SET estado=?, atualizado=? WHERE nf=?',(estado,agora(),nf))

def executar_uma(db,plano,enviar,verificar):
    if plano['acao']!='CONFIRMAR_AUSENCIA': raise Bloqueio('Plano não permite lançamento')
    registrar_tentativa(db,plano)
    try:
        ret=enviar(plano)
        if ret!='OK':
            atualizar(db,plano['nf'],'RESPOSTA_NAO_OK_REVISAR')
            return 'RESPOSTA_NAO_OK_REVISAR'
    except Exception:
        atualizar(db,plano['nf'],'INCERTO_NAO_REPETIR')
        return 'INCERTO_NAO_REPETIR'
    try:
        if verificar(plano):
            atualizar(db,plano['nf'],'BAIXA_CONFIRMADA_RESERVA_PENDENTE')
            return 'BAIXA_CONFIRMADA_RESERVA_PENDENTE'
    except Exception: pass
    atualizar(db,plano['nf'],'INCERTO_NAO_REPETIR')
    return 'INCERTO_NAO_REPETIR'

def enviar_real(p):
    import requests
    from expedicao import TOKEN
    # Uma única chamada; sem redirecionamento e sem retry de escrita.
    r=requests.post(URL,data={'token':TOKEN.read_text().strip(),'formato':'json','id':p['nf'],'id_deposito':p['deposito']},timeout=30,allow_redirects=False)
    if r.status_code!=200: raise Bloqueio('HTTP não confirmado')
    retorno = r.json()['retorno']
    if retorno.get('status') != 'OK':
        print("ERRO BAIXA V2:",
              retorno.get('codigo_erro'),
              retorno.get('erros'), flush=True)
    return retorno.get('status')

def verificar_real(p):
    # Não depende do status local pós-operação; confirma apenas as saídas da NF.
    for pid,q,_ in p['itens']:
        e,s,ent,_=analisar(p['nf'],Decimal(q),movimentos(pid,consulta))
        if e!='SAIDA_VINCULADA_COMPATIVEL' or s!={p['deposito']:Decimal(q)} or ent: return False
    return True

def teste():
    p={'acao':'CONFIRMAR_AUSENCIA','nf':'123','deposito':'730722976','itens':[]}
    for esperado,env,ver in [('BAIXA_CONFIRMADA_RESERVA_PENDENTE',lambda _: 'OK',lambda _: True),('RESPOSTA_NAO_OK_REVISAR',lambda _: 'Erro',lambda _: True),('INCERTO_NAO_REPETIR',lambda _: 'OK',lambda _: False)]:
        with closing(banco(':memory:')) as db:
            assert executar_uma(db,p,env,ver)==esperado
            try: executar_uma(db,p,lambda _: (_ for _ in ()).throw(AssertionError('POST repetido')),ver)
            except Bloqueio: pass
            else: raise AssertionError('Duplicidade permitida')
            print('OK |',esperado,'| repetição bloqueada')
    def timeout(_): raise TimeoutError()
    with closing(banco(':memory:')) as db:
        assert executar_uma(db,p,timeout,lambda _: True)=='INCERTO_NAO_REPETIR'
        assert db.execute('SELECT estado FROM baixas').fetchone()[0]=='INCERTO_NAO_REPETIR'
        print('OK | timeout de escrita bloqueado')
    with closing(banco(':memory:')) as db:
        registrar_tentativa(db,p)
        try: executar_uma(db,p,lambda _: 'OK',lambda _: True)
        except Bloqueio: print('OK | interrupção após registro bloqueia repetição')
        else: raise AssertionError('Tentativa incerta repetida')
    print('5/5 cenários simulados; nenhuma chamada ao Tiny.')

def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('--teste',action='store_true')
    a.add_argument('--nf',type=int)
    a.add_argument('--executar',action='store_true')
    x=a.parse_args()
    if x.teste and not x.nf and not x.executar: teste(); return
    if x.teste or not x.nf or x.nf<=0: a.error('Use --teste ou --nf ID')
    if x.executar:
        c=configuracao()
        if c.get('homologacao_baixa_shopmix') is not True:
            raise Bloqueio('Homologação de escrita ainda bloqueada na configuração')
    plano=preparar(x.nf)
    print(json.dumps(plano,ensure_ascii=False,indent=2))
    if not x.executar:
        print('CONSULTA APENAS. Nenhuma alteração.')
        return
    if plano['acao']=='JA_BAIXADO': print('Nada a lançar.'); return
    print('Confirme pessoalmente: BOX liberado, pedido não enviado, NF com opção Lançar estoque, reserva individual conferida e quantidade física suficiente. Não execute em paralelo com outra movimentação.')
    if input(f"Digite BAIXAR {x.nf} para confirmar: ").strip()!=f'BAIXAR {x.nf}': raise Bloqueio('Confirmação não realizada')
    # Reconsulta completa após a confirmação. Qualquer mudança bloqueia.
    if preparar(x.nf)!=plano or configuracao().get('homologacao_baixa_shopmix') is not True:
        raise Bloqueio('Plano mudou; não executar')
    with closing(banco(PASTA/'baixas_shopmix_homologacao.db')) as db:
        print('RESULTADO:',executar_uma(db,plano,enviar_real,verificar_real))
    print('DESPACHO BLOQUEADO: conferir manualmente reserva e saldos; não repetir tentativa incerta.')

if __name__=='__main__':
    try: main()
    except Exception as e:
        print('BLOQUEADO:',str(e) if isinstance(e,Bloqueio) else type(e).__name__)
        raise SystemExit(1)
