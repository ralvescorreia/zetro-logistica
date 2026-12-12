"""Homologacao isolada. Nenhuma operacao de compra implementada."""
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urljoin, urlencode, parse_qs
from decimal import Decimal
from io import BytesIO
import hashlib
import re
import time
from playwright.sync_api import sync_playwright, Error as PWError, TimeoutError as PWTimeout
from pypdf import PdfReader, PdfWriter

HOST = 'app.gruposhopmix.com.br'
BASE = 'https://' + HOST
PREP = '/dashboard/prepcenter'
QTD = 'input[type="number"].qtd_comprar:visible'
BUSCA = 'input[name="name"][placeholder="Buscar produtos..."]'

class Divergencia(RuntimeError):
    """Dados ou invariantes invalidos: nunca prosseguir nem repetir cegamente."""

class Recuperavel(RuntimeError):
    """Estado transitorio ou etapa que nao atingiu a pos-condicao."""

class SessaoIndisponivel(Recuperavel):
    pass

class EtapaEsgotada(Recuperavel):
    pass

TRANSITORIOS = (PWError, Recuperavel)

def exigir(condicao, mensagem):
    if not condicao:
        raise Divergencia(mensagem)

def aguardar(verificar, segundos, pausa=0.3):
    limite = time.monotonic() + segundos
    while True:
        try:
            if verificar():
                return True
        except TRANSITORIOS:
            pass
        resto = limite - time.monotonic()
        if resto <= 0:
            return False
        time.sleep(min(pausa, resto))

@dataclass
class Politica:
    tentativas: int = 3
    espera: float = 15
    intervalo: float = 1

class Resiliencia:
    def __init__(self, registrar, injetar=None):
        self.registrar = registrar
        self.injetar = injetar or (lambda etapa, momento: None)

    def executar(self, nome, acao, concluido, politica=None, recuperar=None):
        """Verifica antes/depois, inclusive se a acao lancar erro. Somente pre-compra."""
        p = politica or Politica()
        for n in range(1, p.tentativas + 1):
            self.registrar(f'ETAPA {nome}: tentativa {n}/{p.tentativas}')
            if aguardar(concluido, 0):
                self.registrar(f'ETAPA {nome}: estado ja confirmado')
                return
            try:
                self.injetar(nome, 'antes')
                acao()
                self.injetar(nome, 'depois')
            except TRANSITORIOS as erro:
                self.registrar(f'ETAPA {nome}: {type(erro).__name__}')
            if aguardar(concluido, p.espera):
                self.registrar(f'ETAPA {nome}: OK')
                return
            if n < p.tentativas:
                self.registrar(f'ETAPA {nome}: recuperando')
                if recuperar:
                    recuperar()
                time.sleep(p.intervalo)
        raise EtapaEsgotada(f'{nome}: tentativas esgotadas')

def unico(loc):
    return loc.count() == 1 and loc.is_visible()


def conferir_saldo_box(pagina, sku, q):
    padrao = re.compile(
        r'^\s*Estoque dispon[ií]vel\s*:\s*([+\-−]?\d+)\s*unidades?\s*$',
        re.I
    )
    saldo = pagina.get_by_text(padrao)
    saldo.first.wait_for(state='visible', timeout=20000)
    exigir(unico(saldo), 'Saldo BOX nao confirmado')
    m = padrao.fullmatch(saldo.inner_text())
    exigir(m is not None, 'Saldo BOX ilegivel')
    n = int(m.group(1).replace('−', '-'))
    if n < q:
        raise Divergencia(
            f'Estoque insuficiente na Shop Mix | {sku} | '
            f'Disponivel: {n} | Necessario: {q}'
        )
    return n


def rota(pagina, caminho, consulta=None):
    u = urlsplit(pagina.url)
    return (u.scheme == 'https' and u.netloc == HOST and
            u.path.rstrip('/') == caminho.rstrip('/') and
            (consulta is None or parse_qs(u.query) == consulta))

def sitio(pagina):
    return urlsplit(pagina.url).scheme == 'https' and urlsplit(pagina.url).netloc == HOST

def navegar(pagina, destino):
    u = urlsplit(destino)
    exigir(u.scheme == 'https' and u.netloc == HOST, 'Destino externo proibido')
    exigir(u.path in ('/login', PREP) or re.fullmatch(PREP + r'/buy/[0-9]+/?', u.path), 'Rota fora da homologacao')
    r = pagina.goto(destino, wait_until='domcontentloaded', timeout=60000)
    if not r:
        raise Recuperavel('Navegacao sem resposta')
    if r.status in (401, 403, 429) or r.status >= 500:
        raise Recuperavel(f'HTTP {r.status}')
    exigir(r.status == 200, f'HTTP inesperado: {r.status}')


def validar_pacote(pacote, registrar):
    produtos = pacote['produtos']
    exigir(len(produtos) == 1, 'NF com mais de um SKU: conferencia manual')
    produto = produtos[0]
    sku = str(produto.get('sku_shopmix') or '').strip()
    exigir(bool(sku), 'SKU sem vinculo')
    q = Decimal(str(produto['quantidade']))
    exigir(q.is_finite() and q > 0 and q == q.to_integral_value(), 'Quantidade fiscal invalida')
    pdf = Path(pacote['etiqueta'])
    conteudo = pdf.read_bytes()
    exigir(len(conteudo) == pacote['bytes'] and hashlib.sha256(conteudo).hexdigest() == pacote['sha256'], 'Integridade do PDF divergente')
    leitor = PdfReader(BytesIO(conteudo))
    canal = str(pacote['marketplace']).strip().lower()
    exigir(len(leitor.pages) > 0, 'PDF sem paginas')
    if len(leitor.pages) > 1:
        exigir(canal in ('shein', 'kwai'), 'PDF multipagina exige conferencia')
        escritor = PdfWriter()
        escritor.add_page(leitor.pages[0])
        memoria = BytesIO()
        escritor.write(memoria)
        conteudo = memoria.getvalue()
        registrar('Primeira pagina extraida automaticamente')
    folha = leitor.pages[0]
    largura = float(folha.cropbox.width) * float(folha.user_unit) * 25.4 / 72
    altura = float(folha.cropbox.height) * float(folha.user_unit) * 25.4 / 72
    exigir(95 <= largura <= 110 and 140 <= altura <= 160 and folha.rotation == 0, 'Formato da etiqueta exige conferencia')
    registrar(f'PDF validado: {largura:.1f} x {altura:.1f} mm; quantidade {int(q)}')
    return sku, int(q), {'name': pdf.stem + '_etiqueta.pdf', 'mimeType': 'application/pdf', 'buffer': conteudo}, largura / altura

LOCALIZAR = '''() => {
  const global = typeof cropper !== 'undefined' ? cropper : window.cropper;
  const candidatos = [global, ...[...document.querySelectorAll('img')].map(img =>
    img.cropper || (window.jQuery && window.jQuery(img).data('cropper')))];
  return [...new Set(candidatos)].filter(c => c && typeof c.getImageData === 'function' &&
    typeof c.getData === 'function' && typeof c.setData === 'function');
}'''
PRONTO = '''() => { const l = (''' + LOCALIZAR + ''')();
  if (l.length !== 1) return false;
  const c=l[0], i=c.getImageData();
  return c.ready === true && !c.disabled && i.naturalWidth > 0 && i.naturalHeight > 0;
}'''
RECORTE = '''() => { const l = (''' + LOCALIZAR + ''')();
  if (l.length !== 1 || !l[0].ready) return null;
  const c=l[0], i=c.getImageData();
  c.setAspectRatio(i.naturalWidth/i.naturalHeight);
  c.setData({x:0,y:0,width:i.naturalWidth,height:i.naturalHeight});
  const a=c.getData();
  return {x:a.x,y:a.y,w:a.width,h:a.height,originalW:i.naturalWidth,originalH:i.naturalHeight};
}'''
AREA_OK = '''() => { const l = (''' + LOCALIZAR + ''')();
  if (l.length !== 1 || !l[0].ready) return false;
  const c=l[0], i=c.getImageData(), a=c.getData();
  return i.naturalWidth>0 && i.naturalHeight>0 && Math.abs(a.x)<=1 && Math.abs(a.y)<=1 &&
     Math.abs(a.width-i.naturalWidth)<=1 && Math.abs(a.height-i.naturalHeight)<=1 &&
     Math.abs(a.rotate||0)<=0.01 && (a.scaleX===undefined || a.scaleX===1) && (a.scaleY===undefined || a.scaleY===1);
}'''
# O titulo e a imagem no mesmo painel foram observados na compra manual.
# O seletor estrutural ainda precisa de homologacao no DOM real.
PREVIEW = '''(proporcao) => {
 const vis=e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none'};
 const titulos=[...document.querySelectorAll('body *')].filter(e=>e.textContent.trim()==='Etiqueta recortada' && ![...e.children].some(c=>c.textContent.trim()==='Etiqueta recortada') && vis(e));
 for(const t of titulos){let p=t.parentElement;for(let n=0;p&&n<5;n++,p=p.parentElement){
   if(p===document.body||p.querySelector('button[type=submit]'))break;
   const imagens=[...p.querySelectorAll('img')].filter(e=>vis(e)&&e.complete&&e.naturalWidth>0&&e.naturalHeight>0&&Math.abs(e.naturalWidth/e.naturalHeight-proporcao)<0.04);
   if(imagens.length===1)return true;
 }}return false;
}'''

class Sessao:
    def __init__(self, email, senha, injetar=None):
        self.email, self.senha = email, senha
        self.injetar = injetar
        self.pw = self.browser = self.contexto = self.pagina = None
        self.registrar = lambda *a: None
        self.aberturas = 0

    def fechar(self):
        for obj, metodo in [(self.contexto,'close'), (self.browser,'close'), (self.pw,'stop')]:
            if obj is not None:
                try: getattr(obj, metodo)()
                except Exception as erro: self.registrar(f'Encerramento {metodo}: {type(erro).__name__}')
        self.pw = self.browser = self.contexto = self.pagina = None

    def abrir(self):
        self.fechar()
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(headless=True)
        self.contexto = self.browser.new_context(viewport={'width':1280,'height':800})
        self.pagina = self.contexto.new_page()
        self.pagina.set_default_timeout(20000)
        self.aberturas += 1
        # Nao registrar valores de formularios, tokens ou corpos HTTP.
        self.pagina.on('pageerror', lambda erro: self.registrar('Erro JavaScript: ' + type(erro).__name__))
        self.pagina.on('requestfailed', lambda req: self.registrar('Requisicao falhou: ' + req.method + ' ' + str(urlsplit(req.url).hostname)))
        self.registrar('Navegador iniciado')

    def autenticado(self):
        p = self.pagina
        return bool(p and not p.is_closed() and sitio(p) and not rota(p,'/login') and unico(p.get_by_role('link',name=re.compile(r'Prep Center\s*$'))))

    def login(self, r):
        p = self.pagina
        email = p.get_by_role('textbox',name='E-mail')
        senha = p.get_by_role('textbox',name='Senha')
        entrar = p.get_by_role('button',name='Entrar',exact=True)
        def formulario(): return rota(p,'/login') and unico(email) and unico(senha) and unico(entrar)
        def acao():
            if not formulario():
                navegar(p, BASE+'/login')
                if not aguardar(lambda: formulario() or self.autenticado(),30):
                    raise Recuperavel('Login nao renderizado')
            if self.autenticado(): return
            email.fill(self.email,timeout=20000)
            senha.fill(self.senha,timeout=20000)
            entrar.click(timeout=20000)
        try:
            r.executar('autenticacao',acao,self.autenticado,Politica(2,60,2))
        except EtapaEsgotada as erro:
            raise SessaoIndisponivel(str(erro)) from erro
        self.registrar('Sessao autenticada')

    def modal(self, r):
        p=self.pagina
        modal=p.locator('#newsModal')
        fechar=modal.get_by_role('button',name='Close',exact=True)
        def fechado(): return not modal.is_visible()
        def acao():
            if fechado(): return
            if not unico(fechar): raise Recuperavel('Botao do aviso ainda nao disponivel')
            fechar.click(timeout=10000)
        # Aviso informativo, jamais um modal financeiro. Se persistir, a navegacao GET
        # do Prep Center pode substituir o documento. A etapa seguinte verifica a pagina.
        try: r.executar('modal_noticias',acao,fechado,Politica(2,5,1))
        except EtapaEsgotada: self.registrar('Aviso persistente: substituir documento pelo Prep Center')

    def processar(self,pacote,registrar):
        self.registrar=registrar
        sku,q,upload,proporcao=validar_pacote(pacote,registrar)
        # 2 sessoes no maximo, 2 formularios por sessao; sem repeticao financeira.
        ultimo=None
        for sess in range(2):
            try:
                if self.pagina is None or self.pagina.is_closed(): self.abrir()
                r=Resiliencia(registrar,self.injetar)
                self.login(r)
                self.modal(r)
                for tentativa in range(2):
                    try:
                        registrar(f'Formulario limpo {tentativa+1}/2')
                        self.formulario(r,sku,q,upload,proporcao)
                        registrar('Formulario preparado. Aguardando confirmacao da compra.', self.pagina)
                        return
                    except TRANSITORIOS as erro:
                        ultimo=erro
                        registrar(f'Formulario recuperavel: {type(erro).__name__}' + (f': {erro}' if isinstance(erro,Recuperavel) else ''), self.pagina)
                        if not self.autenticado(): raise SessaoIndisponivel('Sessao perdida durante formulario') from erro
                raise EtapaEsgotada('Formularios esgotados') from ultimo
            except TRANSITORIOS as erro:
                ultimo=erro
                registrar(f'Sessao {sess+1}/2: {type(erro).__name__}')
                self.fechar()
            except Divergencia:
                # Nunca manter formulario divergente para o pedido seguinte.
                self.fechar()
                raise
        if isinstance(ultimo,SessaoIndisponivel):
            raise SessaoIndisponivel('Sessao indisponivel apos recuperacoes') from ultimo
        raise EtapaEsgotada('Pedido nao preparado apos recuperacoes' + (f': {ultimo}' if isinstance(ultimo,Recuperavel) else '')) from ultimo

    def formulario(self,r,sku,q,upload,proporcao):
        p=self.pagina
        reg=self.registrar
        termo=sku.lower()
        consulta={'name':[termo]}
        busca=p.locator(BUSCA)
        # Descartar o formulario anterior. Uma listagem sem filtro ja pronta pode ser reutilizada.
        r.executar('prep_center',lambda:navegar(p,BASE+PREP),
                   lambda:rota(p,PREP,{}) and unico(busca),Politica(2,30,1))
        self.modal(r)
        form=busca.locator('xpath=ancestor::form[1]')
        exigir(str(form.get_attribute('method')).upper()=='GET','Metodo de busca inesperado')
        u=urlsplit(form.evaluate('(e)=>e.action'))
        exigir(u.scheme=='https' and u.netloc==HOST and u.path.rstrip('/')==PREP,'Destino de busca inesperado')
        resultado=p.get_by_text(re.compile(r'^\s*SKU\s*:\s*'+re.escape(sku)+r'\s*$',re.I))
        endereco=BASE+PREP+'?'+urlencode({'name':termo})
        def busca_ok(): return rota(p,PREP,consulta) and unico(resultado)
        r.executar('buscar_sku',lambda:navegar(p,endereco),busca_ok,Politica(2,20,1))
        encontrados=p.get_by_text(re.compile(r'SKU\s*:',re.I)).all_text_contents()
        exigir([re.sub(r'\s+','',x).upper() for x in encontrados]==['SKU:'+sku.upper()], 'Resultado da busca divergente ou ambiguo')
        conferir_saldo_box(p,sku,q)
        botao=p.locator('a[href*="/dashboard/prepcenter/buy/"]:visible').filter(has_text=re.compile(r'Fazer\s+Pedido',re.I))
        if not aguardar(lambda:unico(botao),30):
            if botao.count()>1: raise Divergencia('Mais de um Fazer Pedido')
            raise Recuperavel('Link Fazer Pedido nao pronto')
        href=botao.get_attribute('href',timeout=20000)
        if not href: raise Recuperavel('Link sem href')
        destino=urljoin(p.url,href)
        u=urlsplit(destino)
        exigir(u.scheme=='https' and u.netloc==HOST and re.fullmatch(PREP+r'/buy/[0-9]+/?',u.path) and not u.query and not u.fragment,'Link de compra inesperado')
        id_sku=u.path.rstrip('/').split('/')[-1]
        campo=p.locator(QTD)
        def formulario_ok(): return rota(p,u.path,{}) and unico(campo)
        r.executar('abrir_formulario',lambda:navegar(p,destino),formulario_ok,Politica(2,30,1))
        self.modal(r)
        exigir(campo.count()==1,'Campo de quantidade ambiguo')
        # O data-idsku e o name foram observados no DOM do Prep Center.
        exigir(campo.get_attribute('data-idsku')==id_sku and campo.get_attribute('name')==f'qtd_comprar[{id_sku}]','Identidade do campo nao corresponde ao link validado')
        def qtd_ok():
            return formulario_ok() and campo.input_value(timeout=3000)==str(q) and campo.evaluate('(e)=>e.checkValidity()')
        def preencher():
            if not formulario_ok(): raise Recuperavel('Formulario perdeu estado')
            campo.fill(str(q),timeout=20000)
            campo.press('Tab',timeout=20000)
        r.executar('quantidade',preencher,qtd_ok,Politica(3,5,1))
        reg(f'Quantidade fiscal validada: {q}',p)
        radio=p.get_by_role('radio',name=re.compile('Anexar PDF da etiqueta'))
        r.executar('tipo_envio',lambda:radio.check(timeout=20000),lambda:unico(radio) and radio.is_checked(timeout=3000),Politica(2,5,1))
        arquivo=p.locator('#etiqueta_envio')
        mini=p.locator('#thumbnails canvas')
        if not aguardar(lambda: arquivo.count()==1,20):
            if arquivo.count()>1: raise Divergencia('Input da etiqueta ambiguo')
            raise Recuperavel('Input da etiqueta nao renderizado')
        def arquivo_ok():
            return arquivo.evaluate('(e)=>e.files.length===1 && e.files[0].name!==""') and arquivo.evaluate('(e)=>[e.files[0].name,e.files[0].size]')==[upload['name'],len(upload['buffer'])]
        def mini_ok(): return arquivo_ok() and unico(mini) and mini.evaluate('(e)=>e.width>0 && e.height>0')
        def anexar():
            if not formulario_ok() or not qtd_ok(): raise Recuperavel('Formulario perdeu estado')
            # Nao enviar novamente em cima de uma renderizacao em andamento.
            if arquivo_ok(): return
            arquivo.set_input_files(upload,timeout=30000)
        r.executar('renderizar_pdf',anexar,mini_ok,Politica(2,25,1))
        def pronto(): return formulario_ok() and mini_ok() and p.evaluate(PRONTO)
        def selecionar():
            if not formulario_ok() or not mini_ok(): raise Recuperavel('Miniatura nao pronta')
            mini.click(timeout=20000)
        r.executar('selecionar_miniatura',selecionar,pronto,Politica(3,15,1))
        def recortar():
            if not pronto(): raise Recuperavel('Editor perdeu prontidao')
            area=p.evaluate(RECORTE)
            if area is None: raise Recuperavel('Editor nao pronto')
            reg('Recorte: '+str(area))
        r.executar('recorte_integral',recortar,lambda:pronto() and p.evaluate(AREA_OK),Politica(2,5,1))
        exigir(p.evaluate(AREA_OK),'Recorte integral nao comprovado')
        reg('Recorte integral validado',p)
        confirmar=p.get_by_role('button',name=re.compile('Confirmar Seleção da'))
        finalizar=p.get_by_role('button',name=re.compile('Finalizar Compra'))
        def confirmado():
            return (formulario_ok() and not confirmar.is_visible() and unico(finalizar) and
                    qtd_ok() and arquivo_ok() and p.evaluate(PREVIEW,proporcao))
        def confirmar_etiqueta():
            if not confirmar.is_visible(): raise Recuperavel('Editor nao visivel; conferir pos-condicao')
            if not pronto() or not p.evaluate(AREA_OK): raise Recuperavel('Recorte perdeu validade')
            confirmar.click(timeout=20000)
        r.executar('confirmar_etiqueta',confirmar_etiqueta,confirmado,Politica(2,15,1))
        exigir(confirmado(),'Etiqueta final ou quantidade nao comprovada')
        reg('Selecao da etiqueta confirmada',p)
        # FINALIZAR COMPRA: exclusivamente verificacao de visibilidade, jamais clique.
