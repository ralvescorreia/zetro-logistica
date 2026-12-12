"""Consulta de saldo, sem compras ou alteracoes remotas."""
import json, re, os, fcntl, tempfile
from pathlib import Path
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
BASE=Path(__file__).resolve().parent
PASTA=BASE/'instance'; SNAP=PASTA/'saldo_shopmix.json'; CFG=PASTA/'saldo_shopmix_config.json'
TZ=ZoneInfo('America/Sao_Paulo')
def agora(): return datetime.now(TZ)
def ler(p, padrao):
    try: return json.loads(p.read_text())
    except (OSError, ValueError): return padrao

def salvar(p,d):
    fd,n=tempfile.mkstemp(dir=p.parent,prefix='.saldo-')
    try:
        with os.fdopen(fd,'w') as f: json.dump(d,f,ensure_ascii=False); f.flush(); os.fsync(f.fileno())
        os.replace(n,p)
    finally: Path(n).unlink(missing_ok=True)

def dinheiro(s):
    s=re.sub(r'\s+','',s).replace('R$','').replace('$','').replace('−','-')
    if not re.fullmatch(r'-?(?:\d+|\d{1,3}(?:[.,]\d{3})+)[.,]\d{2}',s): raise ValueError('Saldo nao reconhecido')
    if s[-3]==',': s=s.replace('.','').replace(',','.')
    else: s=s.replace(',','')
    return Decimal(s)

def br(v): return 'R$ '+format(v,',.2f').translate(str.maketrans(',.','.,'))

def limite():
    v=Decimal(str(ler(CFG,{}).get('limite','100.00')))
    if not v.is_finite() or v<0: raise ValueError('Limite invalido')
    return v

# Apenas texto monetario visivel na barra superior, com sinal de moeda no proprio elemento ou no grupo imediato.
JS=r'''() => {
 const money=/^(?:R\s*\$|\$)?\s*[-−]?\s*(?:\d+|\d{1,3}(?:[.,]\d{3})+)[.,]\d{2}$/;
 const matches=[];
 for(const e of document.querySelectorAll('body *')){
   const b=e.getBoundingClientRect(); if(b.top<0||b.bottom>95||b.width===0||b.height===0||b.width>260) continue;
   const t=(e.innerText||'').trim(); if(!money.test(t)) continue;
   if([...e.children].some(c=>money.test((c.innerText||'').trim()))) continue;
   const parent=e.parentElement; const group=(parent?.innerText||'').trim();
   const icon=parent?.querySelector('[class*="dollar"],[class*="currency"],[class*="wallet"],[data-icon="dollar-sign"]');
   if(!/\$/.test(t)&&!(money.test(group)&&/\$/.test(group))&&!icon) continue;
   if(getComputedStyle(e).visibility!=='visible') continue;
   matches.push({value:t,x:Math.round(b.x),y:Math.round(b.y)});
 }
 return matches;
}'''
def ler_portal():
    from resiliencia_shopmix import Sessao
    from credenciais_shopmix import obter_credenciais
    from operacao import prod_portal
    sess=Sessao(*obter_credenciais()); sess.registrar=lambda *a: None
    try:
        prod_portal(sess)
        p=sess.pagina
        p.wait_for_function('() => ('+JS+')().length>0',timeout=15000)
        c=p.evaluate(JS)
        if len(c)!=1: raise ValueError('Saldo da barra superior ambiguo')
        return dinheiro(c[0]['value'])
    finally: sess.fechar()

def consultar():
    with (PASTA/'auditoria_shopmix'/'robo.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: print('Producao em curso; saldo sera consultado no proximo ciclo.'); return
        old=ler(SNAP,{})
        try:
            n=ler_portal(); lim=limite(); baixo=n<lim
            dados={'saldo':str(n),'atualizado':agora().isoformat(),'erro':None,'alerta_baixo':bool(old.get('alerta_baixo')) if baixo else False}
            salvar(SNAP,dados)
            if baixo and not dados['alerta_baixo']:
                from telegram_zetro import avisar
                # Persiste antes de enviar, evita alertas duplicados quando resposta incerta.
                dados['alerta_baixo']=True; salvar(SNAP,dados)
                try:
                    res=avisar(f'ZETRO | SALDO SHOP MIX BAIXO\nSaldo: {br(n)}\nLimite: {br(lim)}\nAdicione creditos na Shop Mix.')
                    if res is False: dados['alerta_baixo']=False; salvar(SNAP,dados)
                except Exception: print('Telegram: entrega incerta; conferir.')
            print('Saldo Shop Mix:',br(n),flush=True)
        except Exception as e:
            old['erro']=type(e).__name__; old['tentativa']=agora().isoformat(); salvar(SNAP,old)
            print('Consulta de saldo falhou:',type(e).__name__,flush=True)

def painel():
    d=ler(SNAP,{})
    try: lim=limite()
    except Exception: lim=Decimal('100')
    out={'saldo':'Nao consultado','kits':'—','limite':br(lim),'atualizado':'—','status':'Aguardando consulta','baixo':False}
    try:
        n=Decimal(d['saldo']); h=datetime.fromisoformat(d['atualizado']); stale=agora()-h>timedelta(minutes=30) or bool(d.get('erro'))
        out.update(saldo=br(n),kits=max(0,int(n//Decimal('5.50'))),atualizado=h.astimezone(TZ).strftime('%d/%m %H:%M'),status='Ultimo saldo conhecido (desatualizado)' if stale else 'Saldo consultado',baixo=n<lim)
    except (KeyError,ValueError,TypeError,InvalidOperation):
        if d.get('erro'): out['status']='Consulta indisponivel'
    return out

def registrar(app):
    from flask import session
    @app.context_processor
    def saldo_contexto():
        return {'financeiro_shopmix':painel()} if 'usuario' in session else {}

if __name__=='__main__': consultar()
