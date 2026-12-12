#!/usr/bin/env python3
"""Ajuste pontual: leitura da listagem e reserva agregada. Nenhuma escrita remota na instalacao."""
import ast
import fcntl
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

MARK = '# ZETRO AJUSTE FINAL 20261210'
BASE = Path(__file__).resolve().parent

def trocar(s, a, b):
    if s.count(a) != 1:
        raise RuntimeError('Versao divergente: '+a[:95])
    return s.replace(a,b,1)

def funcao(s,nome):
    nodes=[n for n in ast.parse(s).body if isinstance(n,ast.FunctionDef) and n.name==nome]
    if len(nodes)!=1: raise RuntimeError('Funcao ausente ou duplicada: '+nome)
    n=nodes[0]; return ''.join(s.splitlines(keepends=True)[n.lineno-1:n.end_lineno])

def patch(s):
    if MARK in s: raise RuntimeError('Ajuste ja instalado')
    if '# --- ZETRO PRODUCAO AUTOMATICA 20261210 ---' not in s or 'Menu Todos os Pedidos localizado' not in s or 'solicitar_sincronizacao_producao' not in s:
        raise RuntimeError('Versao anterior nao reconhecida')
    # O historico da NF e o saldo fisico continuam obrigatorios; saldoReservado e agregado do produto.
    if s.count("    prod_reserva_zero(p['produto'])\n") != 3:
        raise RuntimeError('Chamadas de reserva diferentes da versao esperada')
    s=s.replace("    prod_reserva_zero(p['produto'])\n",'')
    s=trocar(s,"    prod_exigir(not ent and saldo['reserva']==0,'Reserva ou estorno exige conferencia')\n", "    prod_exigir(not ent and saldo['reserva']==0,'Deposito Reserva ou estorno exige conferencia')\n    audit.log(p['numero']+' | Reserva agregada do SKU nao e reserva individual da NF; sem exclusao de reservas')\n")
    # Login e modal permanecem no fluxo homologado de formulario; nao repetir modal a cada GET de leitura.
    s=trocar(s,"    r=Resiliencia(sess.registrar); sess.login(r); sess.modal(r)\n    prod_exigir(sess.autenticado(),'Sessao Shop Mix nao confirmada')", "    if not sess.autenticado():\n        r=Resiliencia(sess.registrar); sess.login(r); sess.modal(r)\n    prod_exigir(sess.autenticado(),'Sessao Shop Mix nao confirmada')")
    old=funcao(s,'prod_listagem')
    start=old.index('    page=sess.contexto.new_page()')
    new=old[:start]+'''    # Leitura pela tabela e total, sem exigir que o titulo seja um heading HTML.
    from playwright.sync_api import TimeoutError as PWTimeout
    page=sess.contexto.new_page()
    etapa='navegacao'
    try:
        response=page.goto(url,wait_until='domcontentloaded',timeout=60000)
        prod_exigir(response is not None and response.status==200,'Listagem HTTP nao confirmada')
        prod_exigir(urlsplit(page.url).netloc==HOST and urlsplit(page.url).path.rstrip('/')==u.path.rstrip('/'),'Redirecionamento inesperado na listagem')
        etapa='tabela de pedidos'
        tabs=page.locator('table:visible').filter(has_text=re.compile(r'ORDER\\s*ID',re.I)).filter(has_text=re.compile(r'PRODUTOS',re.I))
        tabs.wait_for(state='visible',timeout=45000)
        etapa='total da listagem'
        total=page.get_by_text(re.compile(r'^\\s*Mostrando\\s+\\d+\\s*/\\s*\\d+\\s+de\\s+\\d+\\s+registro\\(s\\)\\s*$',re.I))
        total.wait_for(state='visible',timeout=30000)
        def ler_total():
            mt=re.search(r'Mostrando\\s+(\\d+)\\s*/\\s*(\\d+)\\s+de\\s+(\\d+)',total.inner_text(timeout=10000),re.I)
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
        for tr in tabs.locator('tbody tr').all():
            td=tr.locator('td')
            if not td.count(): continue
            mid=td.first.inner_text(timeout=10000).strip()
            if not mid.isdigit():
                prod_exigir(n==0,'Linha sem ID unico'); continue
            prod_exigir(mid not in rows,'ID repetido na listagem')
            prod_exigir(td.count()>idx_total,'Coluna total ausente')
            rows[mid]={'texto':tr.inner_text(timeout=10000),'total':td.nth(idx_total).inner_text(timeout=10000)}
        prod_exigir(len(rows)==n,'Quantidade de IDs diverge do total exibido')
        sess.registrar('Listagem conferida: '+str(n)+' pedidos')
        return rows
    except PWTimeout as e:
        raise ProducaoBloqueio('Timeout na listagem: '+etapa) from e
    finally: page.close()
'''
    s=trocar(s,old,new)
    # Nao reabrir o navegador por uma falha de elegibilidade/estoque sem clique de compra.
    s=trocar(s,"try: reutilizar=etapa=='Conferencia de compras anteriores' and sess.autenticado()", "try: reutilizar=etapa!='Compra Shop Mix' and sess.autenticado()")
    # A guarda contra duplicidade e a persistencia antes de escrever permanecem exatamente as mesmas.
    s=s.replace('# --- ZETRO PRODUCAO AUTOMATICA 20261210 ---','# --- ZETRO PRODUCAO AUTOMATICA 20261210 ---\n'+MARK,1)
    compile(s,'operacao.py','exec')
    return s

def main():
    p=BASE/'operacao.py'
    for u in ('zetro-producao.timer','zetro-producao.service'):
        st=subprocess.check_output(['systemctl','show',u,'-p','ActiveState','--value'],text=True).strip()
        if st not in ('inactive','failed'):
            raise SystemExit(f'{u}: {st}. Pare o timer e aguarde o ciclo atual encerrar.')
    with (BASE/'instance'/'auditoria_shopmix'/'robo.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        s=patch(p.read_text(encoding='utf-8'))
        backup=BASE/'instance'/('backup_operacao_ajuste_final_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'.py')
        shutil.copy2(p,backup)
        fd,n=tempfile.mkstemp(dir=BASE,prefix='.operacao-')
        try:
            with os.fdopen(fd,'w',encoding='utf-8') as f: f.write(s); f.flush(); os.fsync(f.fileno())
            os.chmod(n,p.stat().st_mode & 0o777); os.replace(n,p)
        finally: Path(n).unlink(missing_ok=True)
    print('ATUALIZACAO CONCLUIDA | Backup:',backup.name)
    print('Corte, estoque fisico, NF, auditoria, teto e bloqueio de compras incertas preservados.')
    print('Sem alteracao de reservas ou dados remotos durante a instalacao.')

if __name__=='__main__': main()
