"""Novo teste de homologacao. Nao altera arquivos ou banco operacional."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from resiliencia_shopmix import Sessao, SessaoIndisponivel, Divergencia, Recuperavel

BASE=Path(__file__).resolve().parent
AUDITORIA=BASE/'instance'/'auditoria_shopmix'
MANIFESTO=Path('/tmp/zetro_carga_4d5demm0/manifesto.json')

def salvar_json(p,dados):
    tmp=p.with_suffix('.tmp')
    with tmp.open('w',encoding='utf-8') as f:
        json.dump(dados,f,ensure_ascii=False,indent=2,default=str)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(p)
    # Persistencia do rename, inclusive em caso de reinicio.
    fd=os.open(p.parent,os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)

class Auditoria:
    def __init__(self,numero,nf):
        codigo=str(uuid.uuid4())
        self.pasta=AUDITORIA/codigo
        self.pasta.mkdir(mode=0o700)
        self.dados={'id':codigo,'sku':f'Homologacao {numero} - NF {nf}','modo':'Simulacao','status':'Executando','etapas':[]}
        self.salvar()
    def salvar(self): salvar_json(self.pasta/'log.json',self.dados)
    def registrar(self,mensagem,pagina=None):
        horario=datetime.now(ZoneInfo('America/Sao_Paulo')).strftime('%d/%m/%Y %H:%M:%S')
        etapa={'horario':horario,'mensagem':mensagem,'imagem':None}
        self.dados['etapas'].append(etapa)
        self.salvar()
        print(horario,mensagem,flush=True)
        if pagina is not None and not pagina.is_closed() and '/login' not in pagina.url:
            nome=f'{len(self.dados["etapas"])}.png'
            try:
                pagina.screenshot(path=str(self.pasta/nome),timeout=5000)
                etapa['imagem']=nome
            except Exception as erro:
                etapa['erro_imagem']=type(erro).__name__
            self.salvar()
    def concluir(self,status):
        self.dados['status']=status
        self.salvar()

# Funcao de leitura do Tiny, reaproveitada do teste fornecido.
# Nenhum endpoint de expedicao nova, baixa ou cancelamento e chamado.
def recuperar(c,destino):
    from tiny_client import obter_token, API
    from expedicao import v3, baixar_resposta, salvar_arquivo
    nf=v3('/notas/'+str(c['nf']))
    if str(nf.get('situacao'))!='6': raise Divergencia('NF nao autorizada (situacao diferente de 6)')
    if nf.get('tipo')!='S': raise Divergencia('NF nao e de saida')
    time.sleep(3)
    endpoint=f"/expedicao/{c['grupo']}/expedicao/{c['expedicao']}/etiquetas"
    nomes=[]
    with requests.get(API+endpoint,headers={'Authorization':'Bearer '+obter_token()},stream=True,timeout=90,allow_redirects=False) as r:
        r.raise_for_status()
        if r.status_code!=200: raise Divergencia('HTTP inesperado')
        if 'json' in r.headers.get('Content-Type','').lower():
            urls=r.json().get('urls') or []
            if len(urls)!=1: raise Divergencia('Quantidade de URLs inesperada')
            with baixar_resposta(urls[0]) as arquivo:
                nomes.append(salvar_arquivo(arquivo,destino,1))
        else: nomes.append(salvar_arquivo(r,destino,1))
    pdf=destino/nomes[0]
    conteudo=pdf.read_bytes()
    if not conteudo.startswith(b'%PDF-'): raise Divergencia('PDF invalido')
    return {'numero':str(c['pedido']),'numero_nf':c['numero_nf'],'marketplace':c['marketplace'],
            'etiqueta':str(pdf),'bytes':len(conteudo),'sha256':hashlib.sha256(conteudo).hexdigest(),
            'produtos':[{'sku':c['sku'],'sku_shopmix':c['sku_shopmix'],'quantidade':1}]}

def recuperar_tiny(c,destino,reg):
    for n in range(1,4):
        pasta=destino/f'tiny_{n}'
        pasta.mkdir(mode=0o700)
        try: return recuperar(c,pasta)
        except (requests.exceptions.Timeout,requests.exceptions.ConnectionError,requests.exceptions.HTTPError) as e:
            if isinstance(e,requests.exceptions.HTTPError) and (e.response is None or e.response.status_code not in (429,500,502,503,504)):
                raise
            reg(f'Leitura Tiny: tentativa {n}/3: {type(e).__name__}')
            if n==3: raise
            time.sleep(3*n)

def carregar(manifesto):
    dados=json.loads(manifesto.read_text())
    if len(dados)!=5: raise ValueError('Manifesto deve conter cinco casos de homologacao')
    with sqlite3.connect(f'file:{BASE / "instance/zetro.db"}?mode=ro',uri=True) as db:
        for c in dados:
            if str(c['pedido'])=='19954': raise ValueError('Pedido excluido da homologacao')
            linhas=db.execute('SELECT sku_shopmix FROM vinculos_shopmix WHERE sku_tiny=?',(c['sku'],)).fetchall()
            if len(linhas)!=1 or not linhas[0][0]: raise ValueError('Vinculo invalido')
            c['sku_shopmix']=linhas[0][0]
            print('SKU atualizado:',c['sku_shopmix'])
    return dados

def main():
    parser=argparse.ArgumentParser(description='Simulacao Shop Mix sem compra')
    parser.add_argument('--total',type=int,choices=range(1,21),default=int(os.environ.get('TOTAL_TESTES','1')))
    parser.add_argument('--manifesto',type=Path,default=MANIFESTO)
    args=parser.parse_args()
    if not 1<=args.total<=20: parser.error('total deve ser 1 a 20')
    os.umask(0o077)
    AUDITORIA.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (AUDITORIA/'robo.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise SystemExit('Robo ja em execucao: nenhuma segunda instancia iniciada')
        return executar_lote(args)

def executar_lote(args):
    from credenciais_shopmix import obter_credenciais
    from monitor_vps import coletar
    dados=carregar(args.manifesto)
    email,senha=obter_credenciais()
    if not email or not senha: raise SystemExit('Credenciais ausentes')
    pasta=BASE/'instance'/'homologacao_resiliente'/str(uuid.uuid4())
    pasta.mkdir(mode=0o700,parents=True)
    arquivo=pasta/'relatorio.json'
    resultados=[{'teste':i+1,'nf':dados[i%len(dados)]['numero_nf'],'status':'PENDENTE'} for i in range(args.total)]
    recursos=[]
    parar=threading.Event()
    sessao=Sessao(email,senha)
    inicio=time.monotonic()
    def monitorar():
        while not parar.is_set():
            try: recursos.append(coletar())
            except Exception as e: print('Monitor:',type(e).__name__,flush=True)
            parar.wait(1)
    def relatorio():
        salvar_json(arquivo,{'modo':'SIMULACAO SEM COMPRA','tempo_total':round(time.monotonic()-inicio,2),'aberturas_navegador':sessao.aberturas,'resultados':resultados,'recursos':list(recursos)})
    relatorio()
    print('Relatorio persistente:',arquivo,flush=True)
    monitor=threading.Thread(target=monitorar,daemon=True)
    monitor.start()
    try:
        for i,item in enumerate(resultados):
            c=dados[i%len(dados)]
            print(f'\n===== TESTE {i+1}/{args.total} =====',flush=True)
            item['status']='EM_EXECUCAO'
            relatorio()
            t=time.monotonic()
            destino=pasta/str(i+1)
            destino.mkdir(mode=0o700)
            audit=Auditoria(c['pedido'],c['numero_nf'])
            item['auditoria']=str(audit.pasta)
            relatorio()
            try:
                pacote=recuperar_tiny(c,destino,audit.registrar)
                item['tiny']=round(time.monotonic()-t,2)
                t2=time.monotonic()
                sessao.processar(pacote,audit.registrar)
                item['playwright']=round(time.monotonic()-t2,2)
                item['status']='OK'
                audit.concluir('Concluido')
            except Exception as e:
                item['status']='ERRO'
                item['erro']=type(e).__name__
                # Mensagens nossas nao incluem credenciais ou dados de cliente.
                if isinstance(e,(Recuperavel,Divergencia)): item['motivo']=str(e)
                audit.registrar('Falha final: '+type(e).__name__)
                audit.concluir('Erro')
                sessao.fechar()
            finally:
                item['total']=round(time.monotonic()-t,2)
                relatorio()
                print(item,flush=True)
            # Se a sessao ficou indisponivel durante todas as tentativas, evitar
            # uma tempestade de novos logins. Outros erros ficam isolados.
            if item.get('erro')=='SessaoIndisponivel' or (item.get('erro')=='EtapaEsgotada' and 'autenticacao' in item.get('motivo','')):
                print('Autenticacao indisponivel; demais casos preservados como PENDENTE')
                break
    finally:
        parar.set()
        sessao.fechar()
        monitor.join(timeout=15)
        relatorio()
        print('\n===== RESULTADO FINAL =====')
        for item in resultados: print(item)
        print('Navegadores abertos:',sessao.aberturas)
        print('Relatorio:',arquivo)
    return all(i['status']=='OK' for i in resultados)

if __name__=='__main__': raise SystemExit(0 if main() else 1)
