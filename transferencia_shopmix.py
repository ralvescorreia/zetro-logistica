#!/usr/bin/env python3
"""Compensação isolada do piloto. Consulta por padrão; nunca expede ou compra."""
import argparse
import json
import sqlite3
import fcntl
import os
import unittest
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

PASTA = Path(__file__).resolve().parent / 'instance'
TZ = ZoneInfo('America/Sao_Paulo')
CORTE = datetime(2026, 12, 10, 9, tzinfo=TZ)
ALVOS = {'760008044': ('760008042', '20262', '757473210'),
         '760014513': ('760014512', '20273', '757473273'),
         '760015171': ('760015170', '20275', '757473210')}
GERAL, SHOP = '550360893', '730722976'

class Bloqueio(Exception): pass

def exigir(cond, msg):
    if not cond: raise Bloqueio(msg)

def agora(): return datetime.now(TZ).isoformat()
def ref(nf, tipo): return f'ZETRO-COMPENSACAO-NF-{nf}-{tipo}'

def banco(path):
    db = sqlite3.connect(path, timeout=10)
    db.execute('PRAGMA synchronous=FULL')
    db.execute('''CREATE TABLE IF NOT EXISTS compensacoes (
        nf TEXT PRIMARY KEY, estado TEXT NOT NULL, plano TEXT NOT NULL,
        saida TEXT, entrada TEXT, atualizado TEXT NOT NULL)''')
    db.commit()
    return db

def estado(db, nf, st, campo=None, mid=None):
    exigir(campo in (None, 'saida', 'entrada'), 'Campo inválido')
    with db:
        if campo:
            db.execute(f'UPDATE compensacoes SET estado=?, {campo}=?, atualizado=? WHERE nf=?', (st, mid, agora(), nf))
        else:
            db.execute('UPDATE compensacoes SET estado=?, atualizado=? WHERE nf=?', (st, agora(), nf))

def executar(db, p, enviar, verificar):
    """Uma tentativa por etapa. Qualquer incerteza bloqueia novas escritas."""
    nf = p['nf']
    with db:
        db.execute('BEGIN IMMEDIATE')
        exigir(not db.execute("SELECT 1 FROM compensacoes WHERE estado!='CONFIRMADA' LIMIT 1").fetchone(), 'Há compensação pendente/incerta; reconciliar antes de qualquer nova operação')
        try:
            db.execute('INSERT INTO compensacoes VALUES (?,?,?,?,?,?)', (nf,'SAIDA_ENVIANDO',json.dumps(p),None,None,agora()))
        except sqlite3.IntegrityError:
            raise Bloqueio('NF já registrada; não repetir')
    for tipo,campo in [('S','saida'),('E','entrada')]:
        if tipo == 'E': estado(db,nf,'ENTRADA_ENVIANDO')
        try:
            mid = str(enviar(p,tipo))
            exigir(mid.isdigit() and int(mid)>0,'ID do lançamento não confirmado')
            estado(db,nf,campo.upper()+'_RESPONDIDA',campo,mid)
            exigir(verificar(p,tipo,mid), 'Histórico ou saldos não confirmados')
        except Exception:
            estado(db,nf,campo.upper()+'_INCERTA_NAO_REPETIR')
            return campo.upper()+'_INCERTA_NAO_REPETIR'
        estado(db,nf,'SAIDA_CONFIRMADA' if tipo=='S' else 'CONFIRMADA')
    return 'CONFIRMADA'

def saldos(pid):
    from estoque_depositos import estoque_por_deposito
    s = estoque_por_deposito(pid)
    r = {k:Decimal(str(s[k])) for k in ('geral','shopmix','reserva')}
    exigir(all(x.is_finite() and x>=0 for x in r.values()),'Saldo inválido')
    return r

def historico(pid):
    from conferencia_estoque import movimentos
    from baixa_shopmix import consulta
    # Período explícito, a partir do dia do piloto, em vez de últimas movimentações.
    def consultar(path, params):
        return consulta(path, {**params,'dataInicio':CORTE.date().isoformat(),'dataFim':datetime.now(TZ).date().isoformat()})
    return movimentos(pid, consultar)

def preparar(nf):
    from baixa_shopmix import configuracao, assinatura, consulta
    from conferencia_estoque import analisar
    from movimentacao_estoque import planejar
    from expedicao import v2
    exigir(nf in ALVOS,'NF fora dos três pedidos do piloto')
    pid_pedido, numero, pid = ALVOS[nf]
    cfg = configuracao()
    cat = json.loads((PASTA/'produtos_autorizados.json').read_text())
    skus=set(cfg['produtos_habilitados'])
    pares=[(str(x['produto_id']),x['sku_tiny']) for x in cat['produtos'] if x['sku_tiny'] in skus]
    exigir(len(pares)==len(skus)==len(dict(pares)) and {s for _,s in pares}==skus and pid in dict(pares),'Catálogo divergente')
    sku=dict(pares)[pid]
    with closing(sqlite3.connect(f'file:{PASTA / "zetro.db"}?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        rows=db.execute('SELECT id,numero,nota_fiscal,status_logistico,data_pedido FROM pedidos WHERE CAST(nota_fiscal AS TEXT)=?',(nf,)).fetchall()
        exigir(len(rows)==1,'NF não identifica pedido único')
        p=rows[0]
        exigir(str(p['id'])==pid_pedido and str(p['numero'])==numero and p['status_logistico']=='Aguardando' and str(p['data_pedido'])[:10]==CORTE.date().isoformat(),'Pedido local divergente')
        for tabela in ('exp_itens','etiquetas_nf'):
            exigir(not db.execute(f'SELECT 1 FROM {tabela} WHERE pedido_id=?',(pid_pedido,)).fetchone(),'Expedição ou etiqueta local já registrada')
        local=assinatura(db.execute('SELECT produto_id,quantidade FROM itens_fiscais WHERE pedido_id=?',(pid_pedido,)).fetchall(),'produto_id')
        vinc=db.execute('SELECT sku_shopmix FROM vinculos_shopmix WHERE sku_tiny=?',(sku,)).fetchall()
        exigir(len(vinc)==1 and str(vinc[0][0] or '').strip(),'Vínculo ausente/ambíguo')
    remoto=consulta('/pedidos/'+pid_pedido)
    idnf=remoto.get('idNotaFiscal') or (remoto.get('notaFiscal') or {}).get('id')
    exigir(str(idnf)==nf and str(remoto.get('situacao')) in {'1','4','5','7'},'Situação comercial ou vínculo divergente')
    nota=consulta('/notas/'+nf)
    exigir(str(nota.get('id'))==nf and nota.get('tipo')=='S' and str(nota.get('situacao'))=='6','NF não autorizada')
    q=assinatura(nota['itens'],'idProduto')
    exigir(q==local=={pid:Decimal(1)},'Itens fiscais divergentes ou fora do piloto de 1 kit')
    e=v2(nf)
    exigir(str(e.get('idAgrupamento'))=='0' and str(e.get('situacao'))=='0','Expedição não está livre para agrupamento')
    logs=historico(pid)
    st,saidas,entradas,ids=analisar(nf,Decimal(1),logs)
    s=saldos(pid)
    acao,_=planejar(nf,'shopmix',[(pid,Decimal(1),st,saidas,s)],cfg['depositos'])
    exigir(acao=='PROPOR_CORRECAO_GERAL_SHOPMIX' and not entradas,'Plano existente não autoriza compensação')
    # As observações precisam estar visíveis para detectar compensações anteriores.
    campos=sorted(set().union(*(m.keys() for m in logs)))
    obs=[k for k in ('observacoes','observacao') if k in campos]
    exigir(len(obs)<=1,'Campos de observação ambíguos')
    campo=obs[0] if obs else None
    exigir(not any(f'ZETRO-COMPENSACAO-NF-{nf}' in str(m.get(campo,'')) for m in logs),'Compensação anterior encontrada')
    return {'nf':nf,'pedido':numero,'produto':pid,'sku':sku,'sku_shopmix':vinc[0][0],'quantidade':1,'saldos':{k:str(v) for k,v in s.items()},'ids_antes':sorted(str(m['id']) for m in logs),'ids_nf':sorted(ids),'campo_observacao':campo,'campos_log':campos,'datas_pedido':{k:v for k,v in remoto.items() if isinstance(v,(str,int,float,type(None))) and ('data' in k.lower() or 'hora' in k.lower())},'corte':CORTE.isoformat()}

def enviar_real(p,tipo):
    import requests
    import time
    from tiny_client import obter_token
    body={'tipo':tipo,'quantidade':p['quantidade'],'precoUnitario':float(Decimal(p['custo'])), 'deposito':{'id':int(SHOP if tipo=='S' else GERAL)},'data':datetime.now(TZ).date().isoformat(),'observacoes':ref(p['nf'],tipo)}
    time.sleep(3)
    with requests.post('https://api.tiny.com.br/public-api/v3/estoque/'+p['produto'],json=body,headers={'Authorization':'Bearer '+obter_token()},timeout=(15,60),allow_redirects=False) as r:
        exigir(r.status_code==200,'Resposta de escrita não confirmada')
        return r.json()['idLancamento']

def verificar_real(p,tipo,mid):
    from conferencia_estoque import analisar
    logs=historico(p['produto'])
    st,saidas,entradas,ids=analisar(p['nf'],Decimal(1),logs)
    if st!='SAIDA_VINCULADA_COMPATIVEL' or saidas!={GERAL:Decimal(1)} or entradas or sorted(ids)!=p['ids_nf']: return False
    campo=p['campo_observacao']
    def achar(t):
        return [m for m in logs if str(m.get(campo,''))==ref(p['nf'],t)]
    def valido(m,t):
        return str(m['id']) not in p['ids_antes'] and str(m['idProduto'])==p['produto'] and str(m['idDeposito'])==(SHOP if t=='S' else GERAL) and str(m['tipo']).upper()==t and Decimal(str(m['quantidade']))==Decimal(1)
    a=achar('S'); b=achar('E')
    if len(a)!=1 or not valido(a[0],'S'): return False
    if tipo=='S':
        if b or str(a[0]['id'])!=mid: return False
    elif len(b)!=1 or not valido(b[0],'E') or str(b[0]['id'])!=mid: return False
    novos={str(m['id']) for m in logs}-set(p['ids_antes'])
    if novos!={str(m['id']) for m in a+b}: return False
    esperado={k:Decimal(v) for k,v in p['saldos'].items()}
    esperado['shopmix']-=1
    if tipo=='E': esperado['geral']+=1
    return saldos(p['produto'])==esperado

class Testes(unittest.TestCase):
    def setUp(self): self.db=banco(':memory:'); self.p={'nf':'123'}; self.chamadas=[]
    def tearDown(self): self.db.close()
    def enviar(self,p,t): self.chamadas.append(t); return 1 if t=='S' else 2
    def test_ok(self):
        self.assertEqual(executar(self.db,self.p,self.enviar,lambda *a:True),'CONFIRMADA')
        self.assertEqual(self.chamadas,['S','E'])
        self.assertEqual(self.db.execute('SELECT saida,entrada FROM compensacoes').fetchone(),('1','2'))
        with self.assertRaises(Bloqueio): executar(self.db,self.p,self.enviar,lambda *a:True)
        self.assertEqual(self.chamadas,['S','E'])
    def test_saida_sem_confirmacao(self):
        self.assertEqual(executar(self.db,self.p,self.enviar,lambda *a:False),'SAIDA_INCERTA_NAO_REPETIR')
        self.assertEqual(self.chamadas,['S'])
    def test_entrada_sem_confirmacao(self):
        self.assertEqual(executar(self.db,self.p,self.enviar,lambda p,t,i:t=='S'),'ENTRADA_INCERTA_NAO_REPETIR')
        with self.assertRaises(Bloqueio): executar(self.db,{'nf':'124'},self.enviar,lambda *a:True)
        self.assertEqual(self.chamadas,['S','E'])
    def test_timeout_saida(self):
        def timeout(p,t): self.chamadas.append(t); raise TimeoutError()
        self.assertEqual(executar(self.db,self.p,timeout,lambda *a:True),'SAIDA_INCERTA_NAO_REPETIR')
        self.assertEqual(self.chamadas,['S'])
    def test_timeout_entrada(self):
        def timeout(p,t):
            self.chamadas.append(t)
            if t=='E': raise TimeoutError()
            return 1
        self.assertEqual(executar(self.db,self.p,timeout,lambda *a:True),'ENTRADA_INCERTA_NAO_REPETIR')
        self.assertEqual(self.chamadas,['S','E'])
    def test_interrupcao(self):
        def parar(p,t): raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt): executar(self.db,self.p,parar,lambda *a:True)
        with self.assertRaises(Bloqueio): executar(self.db,self.p,self.enviar,lambda *a:True)
        self.assertEqual(self.chamadas,[])

def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('--nf',choices=ALVOS)
    a.add_argument('--teste',action='store_true')
    a.add_argument('--executar',action='store_true')
    a.add_argument('--custo')
    x=a.parse_args()
    if x.teste and not x.nf and not x.executar and x.custo is None:
        unittest.main(argv=['transferencia_shopmix'],verbosity=2); return
    exigir(x.nf and not x.teste,'Informe --nf ou --teste')
    os.umask(0o077)
    p=preparar(x.nf)
    print(json.dumps(p,ensure_ascii=False,indent=2),flush=True)
    if not x.executar: print('SOMENTE CONSULTA; nenhuma movimentação.'); return
    # Bloqueio deliberado desta entrega: os campos do log e custo ainda não homologados.
    # Nenhum comando de terminal do usuário pode liberar escrita nesta versão.
    raise Bloqueio('Escrita ainda desabilitada nesta versão de homologação. Validar log, custo e conciliação primeiro.')

if __name__=='__main__':
    try: main()
    except Exception as e:
        print('BLOQUEADO:',str(e) if isinstance(e,Bloqueio) else type(e).__name__)
        raise SystemExit(1)
