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
EXCECOES_CORTE = {'760008044'}
# Apenas homologação assistida dos três pedidos; nunca autoriza o fluxo geral.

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

def executar(db, p, enviar, verificar, rearmado=False):
    """Uma tentativa por etapa. Qualquer incerteza bloqueia novas escritas."""
    nf = p['nf']
    with db:
        db.execute('BEGIN IMMEDIATE')
        # ZETRO PILOTO 20261210: rearmamento restrito
        if rearmado:
            exigir(nf=='760008044','Rearmamento permitido somente para o Kwai autorizado')
            exigir(not db.execute("SELECT 1 FROM compensacoes WHERE nf!=? AND estado!='CONFIRMADA' LIMIT 1",(nf,)).fetchone(),'Outra compensacao pendente')
            exigir(db.execute('SELECT 1 FROM tentativas_reconciliadas WHERE nf=?',(nf,)).fetchone(),'Rearmamento sem auditoria anterior')
            cur=db.execute("UPDATE compensacoes SET estado='SAIDA_ENVIANDO',plano=?,atualizado=? WHERE nf=? AND estado='REARMADA_SEM_MOVIMENTO' AND saida IS NULL AND entrada IS NULL",(json.dumps(p),agora(),nf))
            exigir(cur.rowcount==1,'NF nao rearmada ou tentativa ja consumida')
        else:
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
        except Exception as exc:
            print('FALHA NA ETAPA', campo, type(exc).__name__, str(exc) if type(exc) is Bloqueio or type(exc) is RuntimeError else '', flush=True)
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
    # Histórico paginado sem corte: procurar também compensações anteriores.
    return movimentos(pid, consulta)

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
    exigir(len(obs)==1,'Campo de observação ausente ou ambíguo')
    campo=obs[0]
    exigir(not any(f'ZETRO-COMPENSACAO-NF-{nf}' in str(m.get(campo,'')) for m in logs),'Compensação anterior encontrada')
    precos=consulta('/produtos/'+pid).get('precos')
    exigir(isinstance(precos,dict),'Custos não reconhecidos')
    custos={k:Decimal(str(precos[k])) for k in ('precoCusto','precoCustoMedio')}
    exigir(all(v.is_finite() and v==0 for v in custos.values()),'Custo cadastrado mudou ou não é zero; revisar antes de escrever')
    return {'excecao_corte':nf in EXCECOES_CORTE,'custos_cadastrados':{k:str(v) for k,v in custos.items()},'nf':nf,'pedido':numero,'produto':pid,'sku':sku,'sku_shopmix':vinc[0][0],'quantidade':1,'saldos':{k:str(v) for k,v in s.items()},'ids_antes':sorted(str(m['id']) for m in logs),'ids_nf':sorted(ids),'datas_baixa_nf':sorted(str(m.get('data')) for m in logs if str(m['id']) in ids),'campo_observacao':campo,'campos_log':campos,'datas_pedido':{k:v for k,v in remoto.items() if isinstance(v,(str,int,float,type(None))) and ('data' in k.lower() or 'hora' in k.lower())},'corte':CORTE.isoformat()}

def enviar_real(p,tipo):
    import requests
    import time
    from tiny_client import obter_token
    body={'tipo':tipo,'quantidade':p['quantidade'],'precoUnitario':float(Decimal(p['custo'])), 'deposito':{'id':int(SHOP if tipo=='S' else GERAL)},'data':datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),'observacoes':ref(p['nf'],tipo)}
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
        return str(m['id']) not in p['ids_antes'] and str(m['idProduto'])==p['produto'] and str(m['idDeposito'])==(SHOP if t=='S' else GERAL) and str(m['tipo']).upper()==t and Decimal(str(m['quantidade']))==Decimal(1) and Decimal(str(m['preco']))==Decimal(p['custo'])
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
    exigir(x.custo is not None and Decimal(x.custo).is_finite() and Decimal(x.custo)==0,
           'Neste piloto informe --custo 0 somente se aprovar o valor zero já cadastrado')
    exigir(datetime.now(TZ)>=CORTE,'Piloto anterior ao corte')
    exigir(p['campo_observacao']=='observacao','Campo de observação diferente do histórico conferido')
    p['custo']='0'
    print('ATENÇÃO: duas escritas reais não atômicas (S Shop Mix, E Geral).')
    print('Confirme pessoalmente: não expedido/postado/comprado, sem compensação manual anterior, BOX liberado, reserva conferida, custo zero aprovado e nenhuma outra operação de estoque em curso.')
    if p['excecao_corte']:
        print('Exceção ao corte autorizada exclusivamente para este pedido Kwai.')
    else:
        print('Confirme no marketplace que a venda ocorreu a partir de 09h de 10/12/2026; a API só fornece a data.')
    frase=f"COMPENSAR {x.nf} CUSTO 0"
    exigir(input(f'Digite {frase} para autorizar: ').strip()==frase,'Confirmação não realizada')
    # Trava local entre instâncias do executor. Não bloqueia webhooks externos do ERP.
    with (PASTA/'transferencia_shopmix.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise Bloqueio('Outra compensação em curso')
        from baixa_shopmix import configuracao
        exigir(configuracao().get('operacao_liberada') is False,'Somente piloto assistido com operação geral bloqueada')
        # Não executar se o plano mudou enquanto se aguardava a autorização.
        recente=preparar(x.nf)
        recente['custo']='0'
        exigir(recente==p,'Plano mudou; nenhuma escrita realizada')
        with closing(banco(PASTA/'compensacoes_shopmix_homologacao.db')) as db:
            resultado=executar(db,p,enviar_real,verificar_real)
            print('RESULTADO:',resultado,flush=True)
            for r in db.execute('SELECT nf,estado,saida,entrada FROM compensacoes WHERE nf=?',(x.nf,)):
                print('AUDITORIA:',r,flush=True)
        exigir(resultado=='CONFIRMADA','Resultado incerto: NÃO repita. Conferir histórico e saldos no Tiny.')
    print('Compensação confirmada. Conferir reserva, custo e saldos antes de expedir. Nenhuma expedição ou compra realizada.')

if __name__=='__main__':
    try: main()
    except Exception as e:
        print('BLOQUEADO:',str(e) if isinstance(e,Bloqueio) else type(e).__name__)
        raise SystemExit(1)
