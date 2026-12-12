"""Testes locais: sem Tiny, sem credenciais, sem acesso a Shop Mix."""
import unittest
from unittest.mock import patch
from pathlib import Path
import tempfile
import hashlib
import os
from pypdf import PdfWriter
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
import resiliencia_shopmix as r

class TestPolitica(unittest.TestCase):
    def test_timeout_antes_reexecuta(self):
        chamadas=[]
        def acao():
            chamadas.append(1)
            if len(chamadas)==1: raise PWTimeout('simulado')
        r.Resiliencia(lambda *a:None).executar('acao',acao,lambda:len(chamadas)==2,r.Politica(2,0,0))
        self.assertEqual(len(chamadas),2)
    def test_timeout_depois_nao_reexecuta(self):
        chamadas=[]
        def acao():
            chamadas.append(1)
            raise PWTimeout('simulado apos efeito')
        r.Resiliencia(lambda *a:None).executar('acao',acao,lambda:bool(chamadas),r.Politica(2,0,0))
        self.assertEqual(len(chamadas),1)
    def test_estado_pronto_nao_executa(self):
        r.Resiliencia(lambda *a:None).executar('acao',lambda:self.fail('Nao deveria executar'),lambda:True,r.Politica(2,0,0))
    def test_divergencia_nao_reexecuta(self):
        chamadas=[]
        def acao():
            chamadas.append(1); raise r.Divergencia('SKU incorreto')
        with self.assertRaises(r.Divergencia):
            r.Resiliencia(lambda *a:None).executar('acao',acao,lambda:False,r.Politica(3,0,0))
        self.assertEqual(len(chamadas),1)
    def test_esgotamento_limitado(self):
        chamadas=[]
        with self.assertRaises(r.EtapaEsgotada):
            r.Resiliencia(lambda *a:None).executar('acao',lambda:chamadas.append(1),lambda:False,r.Politica(3,0,0))
        self.assertEqual(len(chamadas),3)
    def test_pdf_multipagina_e_quantidade(self):
        with tempfile.TemporaryDirectory() as d:
            pdf=Path(d)/'teste.pdf'; w=PdfWriter()
            for _ in range(2): w.add_blank_page(width=294,height=425)
            w.write(pdf); b=pdf.read_bytes()
            pacote={'produtos':[{'sku_shopmix':'TESTE','quantidade':3}], 'etiqueta':str(pdf),'bytes':len(b),'sha256':hashlib.sha256(b).hexdigest(),'marketplace':'kwai'}
            sku,q,upload,_=r.validar_pacote(pacote,lambda *a:None)
            self.assertEqual(q,3)
            from pypdf import PdfReader
            from io import BytesIO
            self.assertEqual(len(PdfReader(BytesIO(upload['buffer'])).pages),1)
            pacote['marketplace']='tiktok'
            with self.assertRaises(r.Divergencia):r.validar_pacote(pacote,lambda *a:None)
            pacote['marketplace']='kwai';pacote['sha256']='x'
            with self.assertRaises(r.Divergencia):r.validar_pacote(pacote,lambda *a:None)

class TestSessao(unittest.TestCase):
    def test_reutilizar_e_reiniciar(self):
        from unittest.mock import MagicMock
        s=r.Sessao('falso','falso')
        p=MagicMock();p.is_closed.return_value=False
        def abrir(): s.pagina=p;s.aberturas+=1
        def fechar(): s.pagina=None
        s.abrir=MagicMock(side_effect=abrir)
        s.fechar=MagicMock(side_effect=fechar)
        s.login=MagicMock();s.modal=MagicMock();s.autenticado=MagicMock(return_value=True)
        s.formulario=MagicMock(side_effect=[None,None,r.EtapaEsgotada('local'),r.EtapaEsgotada('form'),None])
        with patch.object(r,'validar_pacote',return_value=('SKU',1,{},0.69)):
            s.processar({},lambda *a:None);s.processar({},lambda *a:None)
            self.assertEqual(s.aberturas,1)
            s.processar({},lambda *a:None)
            self.assertEqual(s.aberturas,2)
            self.assertEqual(s.formulario.call_count,5)
    def test_trava_exclusiva(self):
        import fcntl
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'robo.lock'
            with path.open('a') as a,path.open('a') as b:
                fcntl.flock(a,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):fcntl.flock(b,fcntl.LOCK_EX|fcntl.LOCK_NB)
                fcntl.flock(a,fcntl.LOCK_UN)
                fcntl.flock(b,fcntl.LOCK_EX|fcntl.LOCK_NB)

# DOM artificial, com as interfaces observadas. Nao e replica da Shop Mix.
HTML_PREP='''<a href="/dashboard/prepcenter">Prep Center</a>
<form method="GET" action="/dashboard/prepcenter"><input name="name" placeholder="Buscar produtos..."></form>'''
HTML_BUY='''<a href="/dashboard/prepcenter">Prep Center</a>
<input type="number" class="qtd_comprar" data-idsku="8400" name="qtd_comprar[8400]" min="1" value="1">
<label><input type="radio" checked name="tipo_envio">Anexar PDF da etiqueta</label>
<input type="file" id="etiqueta_envio"><div id="thumbnails"></div>
<button id="confirmar" hidden>Confirmar Seleção da Etiqueta</button>
<button id="comprar">Finalizar Compra</button>
<section id="preview" hidden><h4><i></i>Etiqueta recortada</h4><img id="saida"></section>
<script>
window.compras=0;window.cliques=0;window.confirmacoes=0;
var cropper=undefined;
var arq=document.querySelector('#etiqueta_envio'), mini=document.querySelector('#thumbnails');
arq.onchange=()=>{mini.innerHTML='<canvas width="58" height="85"></canvas>';mini.firstChild.onclick=()=>{
  window.cliques++; if(window.cliques===1)return;
  let area={x:2,y:2,width:500,height:700};
  cropper={ready:true,disabled:false,getImageData:()=>({naturalWidth:588,naturalHeight:850}),getData:()=>area,setData:a=>area=a,setAspectRatio:()=>{}};
  document.querySelector('#confirmar').hidden=false;
}};
document.querySelector('#confirmar').onclick=()=>{
 window.confirmacoes++;if(window.confirmacoes===1)return;
 const c=document.createElement('canvas');c.width=588;c.height=850;
 document.querySelector('#saida').src=c.toDataURL();document.querySelector('#preview').hidden=false;document.querySelector('#confirmar').hidden=true;
};
document.querySelector('#comprar').onclick=()=>window.compras++;
</script>'''

class TestNavegador(unittest.TestCase):
    def test_fluxo_com_falhas_e_sem_compra(self):
        with patch.object(r,'HOST','localhost'), patch.object(r,'BASE','https://localhost'), sync_playwright() as pw:
            kwargs={'headless':True}
            if os.environ.get('CHROMIUM_TESTE'):kwargs['executable_path']=os.environ['CHROMIUM_TESTE']
            browser=pw.chromium.launch(**kwargs)
            try:
                ctx=browser.new_context();real=ctx.new_page();real.set_default_timeout(3000)
                real.route('**/*',lambda route:route.abort())
                requisicoes=[]
                from types import SimpleNamespace
                from urllib.parse import urlsplit
                class PaginaFixture:
                    url='about:blank'
                    def __getattr__(self,nome):return getattr(real,nome)
                    def goto(self,url,**kwargs):
                        u=urlsplit(url);requisicoes.append(('GET',u.path))
                        if u.hostname!=r.HOST:raise AssertionError('Acesso externo proibido')
                        if u.path==r.PREP:
                            html=HTML_PREP
                            if u.query:html+='<p>SKU: TESTE</p><a class="btn-success w-100" href="/dashboard/prepcenter/buy/8400">Fazer Pedido</a>'
                        elif u.path==r.PREP+'/buy/8400':html=HTML_BUY
                        else:raise AssertionError('Rota desconhecida')
                        real.set_content('<base href="https://localhost/">'+html)
                        self.url=url
                        return SimpleNamespace(status=200)
                p=PaginaFixture()
                s=r.Sessao('falso','falso');s.pagina=p;s.registrar=lambda *a:None
                falhas=set()
                def injetar(etapa,momento):
                    if (etapa,momento) in [('buscar_sku','antes'),('abrir_formulario','depois')] and etapa not in falhas:
                        falhas.add(etapa);raise PWTimeout('injetado')
                pol=r.Politica
                def curta(tentativas=3,espera=15,intervalo=1):return pol(tentativas,min(espera,0.8),0)
                with patch.object(r,'Politica',curta):
                    for q in (1,2,3):
                        rr=r.Resiliencia(lambda *a:None,injetar)
                        s.formulario(rr,'TESTE',q,{'name':'teste.pdf','mimeType':'application/pdf','buffer':b'%PDF-falso'},588/850)
                        self.assertEqual(p.locator(r.QTD).input_value(),str(q))
                        self.assertEqual(p.evaluate('window.cliques'),2)
                        self.assertEqual(p.evaluate('window.confirmacoes'),2)
                        self.assertEqual(p.evaluate('window.compras'),0)
                self.assertEqual(falhas,{'buscar_sku','abrir_formulario'})
                self.assertEqual(sum(path.endswith('/buy/8400') for _,path in requisicoes),3)
                self.assertTrue(all(m=='GET' for m,_ in requisicoes))
            finally:browser.close()

if __name__=='__main__':unittest.main(verbosity=2)
