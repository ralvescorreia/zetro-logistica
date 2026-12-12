"""Planejamento de baixa por NF. Somente consulta/simulacao; nenhuma escrita no Tiny."""
import argparse
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from conferencia_estoque import consultar_api, movimentos, analisar, quantidade

BASE = Path(__file__).resolve().parent / 'instance'
COMPATIVEL = 'SAIDA_VINCULADA_COMPATIVEL'
SEM_SAIDA = 'SEM_SAIDA_VINCULADA_ENCONTRADA'
URL_BAIXA = 'https://api.tiny.com.br/api2/nota.fiscal.lancar.estoque.php'


def planejar(nf_id, destino, itens, depositos):
    """Itens: (pid, quantidade, estado, saidas, saldo por nome). Sem efeitos externos."""
    if destino not in ('geral', 'shopmix') or not itens:
        return 'BLOQUEAR_DADOS', {}
    alvo = str(depositos[destino])
    geral = str(depositos['geral'])
    estados = {i[2] for i in itens}
    if estados == {COMPATIVEL}:
        origens = {str(d) for i in itens for d in i[3]}
        if any(len(i[3]) != 1 or sum(i[3].values(), Decimal(0)) != i[1] for i in itens):
            return 'BLOQUEAR_DIVERGENCIA', {}
        if origens == {alvo}:
            return 'MANTER_BAIXA_EXISTENTE', {}
        if destino == 'shopmix' and origens == {geral}:
            if any(i[4]['shopmix'] < i[1] for i in itens):
                return 'BLOQUEAR_SALDO_INSUFICIENTE', {}
            return 'PROPOR_CORRECAO_GERAL_SHOPMIX', {
                'nota': nf_id, 'itens': [{'produto': i[0], 'quantidade': str(i[1])} for i in itens],
                'observacao': 'Definir metodo homologado; nao executar transferencia ou estorno automaticamente.'}
        return 'BLOQUEAR_DEPOSITO_DIVERGENTE', {}
    if estados == {SEM_SAIDA} and all(not i[3] for i in itens):
        if any(i[4][destino] < i[1] for i in itens):
            return 'BLOQUEAR_SALDO_INSUFICIENTE', {}
        return 'PROPOR_BAIXA_CONFIRMAR_AUSENCIA', {
            'url': URL_BAIXA, 'parametros_sem_token': {'id': nf_id, 'id_deposito': alvo, 'formato': 'json'},
            'observacao': 'Confirmar no Tiny ausencia efetiva de baixa, reserva e elegibilidade antes de executar.'}
    return 'BLOQUEAR_DIVERGENCIA', {}


def diagnosticar(nf_id, destino):
    from estoque_depositos import estoque_por_deposito
    cfg = json.loads((BASE / 'piloto_shopmix.json').read_text())
    dep = cfg['depositos']
    if set(dep) != {'geral','shopmix','reserva'} or len({str(v) for v in dep.values()}) != 3:
        raise ValueError('Configuracao de depositos divergente')
    nf = consultar_api(f'/notas/{nf_id}')
    if str(nf.get('id')) != str(nf_id) or str(nf.get('tipo')) != 'S' or str(nf.get('situacao')) not in {'6','7'}:
        raise ValueError('NF nao reconhecida como saida autorizada/DANFE')
    if not isinstance(nf.get('itens'), list) or not nf['itens']:
        raise ValueError('NF sem itens')
    qs = defaultdict(Decimal)
    for item in nf['itens']:
        pid = str(item.get('idProduto',''))
        if not pid.isdigit() or int(pid) <= 0:
            raise ValueError('ID de produto invalido')
        qs[pid] += quantidade(item['quantidade'])
    if destino == 'shopmix':
        cat = json.loads((BASE / 'produtos_autorizados.json').read_text())
        habilitados = set(cfg['produtos_habilitados'])
        pares = [(str(p['produto_id']),p['sku_tiny']) for p in cat['produtos'] if p['sku_tiny'] in habilitados]
        if len(pares) != len(habilitados) or len({p[0] for p in pares}) != len(habilitados) or {p[1] for p in pares} != habilitados:
            raise ValueError('Catalogo piloto inconsistente')
        if not set(qs).issubset({p[0] for p in pares}):
            print('BLOQUEAR_SKU_FORA_DO_PILOTO'); return
    itens = []
    print(f"NF {nf.get('numero')} | ID {nf_id} | destino hipotetico: {destino}", flush=True)
    for pid, q in qs.items():
        estado, saidas, _, ids = analisar(nf_id, q, movimentos(pid))
        s = estoque_por_deposito(pid)
        saldos = {k: Decimal(str(s[k])) for k in dep}
        if any(not x.is_finite() or x < 0 for x in saldos.values()):
            raise ValueError('Saldo invalido')
        itens.append((pid,q,estado,saidas,saldos))
        print(f'  Produto {pid} | NF={q} | {estado} | saidas={saidas} | saldos={saldos}', flush=True)
    acao, plano = planejar(nf_id,destino,itens,dep)
    print('ACAO:', acao)
    if plano:
        print(json.dumps(plano, ensure_ascii=False, indent=2))
    print('Operacao liberada na configuracao:', cfg.get('operacao_liberada'))
    print('DIAGNOSTICO APENAS: nao verifica aptidao de despacho, reserva individual ou liberacao do BOX; nao executa nenhuma baixa.')


def autoteste():
    d={'geral':550360893,'shopmix':730722976,'reserva':759990385}
    D=Decimal
    def item(e, origem=None,g=0,s=30,q=1):
        return ('123',D(q),e,{str(d[origem]):D(q)} if origem else {},{'geral':D(g),'shopmix':D(s),'reserva':D(0)})
    casos=[
        ('Geral zerado, sem baixa, Shop Mix com saldo', 'shopmix', [item(SEM_SAIDA)], 'PROPOR_BAIXA_CONFIRMAR_AUSENCIA'),
        ('Baixa no Geral, destino Shop Mix', 'shopmix', [item(COMPATIVEL,'geral',9)], 'PROPOR_CORRECAO_GERAL_SHOPMIX'),
        ('Ja debitado na Shop Mix, inclusive ultimo kit', 'shopmix', [item(COMPATIVEL,'shopmix',s=0)], 'MANTER_BAIXA_EXISTENTE'),
        ('Ja debitado no Geral, inclusive ultimo kit', 'geral', [item(COMPATIVEL,'geral',s=0)], 'MANTER_BAIXA_EXISTENTE'),
        ('Sem baixa e sem saldo', 'shopmix', [item(SEM_SAIDA,s=0)], 'BLOQUEAR_SALDO_INSUFICIENTE'),
        ('Baixa parcial', 'shopmix', [item('REVISAR_QUANTIDADE')], 'BLOQUEAR_DIVERGENCIA'),
        ('NF com itens em estados diferentes', 'shopmix', [item(COMPATIVEL,'geral'),item(SEM_SAIDA)], 'BLOQUEAR_DIVERGENCIA'),
        ('Baixa no deposito inesperado', 'geral', [item(COMPATIVEL,'shopmix')], 'BLOQUEAR_DEPOSITO_DIVERGENTE'),
        ('Estorno ou entrada', 'shopmix', [item('REVISAR_ENTRADAS_OU_ESTORNO')], 'BLOQUEAR_DIVERGENCIA'),
    ]
    for nome,dest,itens,esperado in casos:
        atual,plano=planejar(1234,dest,itens,d)
        assert atual==esperado,(nome,atual,esperado)
        if atual=='PROPOR_BAIXA_CONFIRMAR_AUSENCIA':
            assert plano['parametros_sem_token']['id_deposito']==str(d[dest])
        print('OK |',nome,'|',atual)
    print(f'{len(casos)}/{len(casos)} testes passaram. Nenhuma consulta ou alteracao no Tiny.')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--teste',action='store_true')
    p.add_argument('--nf',type=int)
    p.add_argument('--destino',choices=['geral','shopmix'])
    a=p.parse_args()
    if a.teste and a.nf is None and a.destino is None:
        autoteste()
    elif not a.teste and a.nf and a.destino:
        try:
            diagnosticar(a.nf,a.destino)
        except Exception as e:
            print('BLOQUEAR_CONFERENCIA_INCONCLUSIVA:',type(e).__name__)
            raise SystemExit(1)
    else:
        p.error('Use --teste ou --nf ID --destino geral/shopmix')
