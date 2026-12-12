"""Anotação diagnóstica do snapshot do piloto. Não executa movimentações."""
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo
from conferencia_lote import conferir_lote


def anotar(linhas, ids_piloto, depositos, conferir=conferir_lote, limite=100):
    nomes = {str(v): k.upper() for k,v in depositos.items()}
    selecionados = []
    for r in linhas:
        r['baixa'] = {'estado':'FORA_PILOTO', 'texto':'Fora do piloto', 'acao':'Não conferido nesta etapa', 'itens':[]}
        if not any(str(i.get('produto_id')) in ids_piloto for i in r['itens']):
            continue
        r['baixa'] = {'estado':'NAO_CONFERIDA', 'texto':'Não conferida', 'acao':'Conferência necessária', 'itens':[]}
        if str(r['nota_id']).isdigit() and int(r['nota_id']) > 0:
            selecionados.append(r)
    freq = Counter(r['nota_id'] for r in selecionados)
    alvos = [r for r in selecionados if freq[r['nota_id']]==1][:limite]
    inicio = datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat()
    try:
        resultados,nprod = conferir([(r['nota_id'],r['numero'],r['destino']) for r in alvos], depositos=nomes)
    except Exception:
        resultados,nprod = [],0
    por_nf = {str(x[0]):x for x in resultados}
    for r in alvos:
        x = por_nf.get(str(r['nota_id']))
        if not x or str(x[1])!=str(r['numero']) or x[2]!=r['destino']:
            continue
        nid,pedido,dest,nf,estado,itens = x
        detalhe=[{'produto':pid,'qtd':str(q),'estado':e,'saidas':', '.join(f'{nomes.get(d,d)}: {v}' for d,v in s.items()) or '—'} for pid,e,s,q in itens]
        deposito = estado.removeprefix('BAIXA_COMPATIVEL_') if estado.startswith('BAIXA_COMPATIVEL_') else None
        if deposito:
            texto = 'Baixa vinculada: '+deposito
            if dest=='PROPRIA' and deposito=='GERAL' or dest=='SHOP MIX' and deposito=='SHOPMIX':
                acao = 'Depósito compatível com a sugestão; validar postagem e saldo'
            elif dest=='RESERVA' and deposito=='GERAL':
                acao = 'Avaliar transferência Reserva → Geral; não executada'
            elif dest=='SHOP MIX' and deposito=='GERAL':
                acao = 'Revisar correção da baixa Geral → Shop Mix; não executada'
            else:
                acao = 'Revisar destino e depósito antes do envio'
        elif estado=='SEM_SAIDA_VINCULADA':
            texto,acao = 'Sem saída vinculada encontrada','Confirmar lançamento na NF e reservas; não lançar automaticamente'
        else:
            texto,acao = 'Divergência ou consulta inconclusiva','Conferência manual necessária'
        r['baixa']={'estado':estado,'texto':texto,'acao':acao,'nf':nf,'itens':detalhe}
    return {'inicio':inicio,'fim':datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat(),'historicos':nprod,'contagem':dict(Counter(r['baixa']['estado'] for r in linhas)), 'limite':limite}
