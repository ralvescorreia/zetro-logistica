"""Diagnóstico de estoque por NF. Exclusivamente leitura; não autoriza despachos."""
import argparse
import json
import time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path


def quantidade(v):
    d = Decimal(str(v))
    if not d.is_finite() or d <= 0:
        raise ValueError('Quantidade inválida')
    return d


def consultar_api(endpoint, params=None):
    from tiny_client import consultar
    from requests.exceptions import HTTPError
    time.sleep(3)
    try:
        return consultar(endpoint, params) if params is not None else consultar(endpoint)
    except HTTPError as exc:
        if exc.response is None or exc.response.status_code != 429:
            raise
        time.sleep(65)
        return consultar(endpoint, params) if params is not None else consultar(endpoint)


def movimentos(produto_id, consulta=consultar_api):
    offset = 0
    vistos = set()
    registros = []
    total_anterior = None
    for _ in range(100):
        r = consulta(f'/estoque/{produto_id}/logs-movimentacao', {'limit': 100, 'offset': offset})
        listas = [v for v in r.values() if isinstance(v, list)]
        if len(listas) != 1 or not isinstance(r.get('paginacao'), dict):
            raise ValueError('Formato da paginação não reconhecido')
        linhas = listas[0]
        p = r['paginacao']
        total = int(p['total'])
        if int(p['offset']) != offset or total < 0:
            raise ValueError('Paginação inconsistente')
        if total_anterior is not None and total != total_anterior:
            raise ValueError('Histórico mudou durante consulta; repetir')
        total_anterior = total
        for m in linhas:
            mid = str(m['id'])
            if mid in vistos or str(m['idProduto']) != str(produto_id):
                raise ValueError('Movimentação duplicada ou produto divergente')
            vistos.add(mid)
            registros.append(m)
        offset += len(linhas)
        if offset == total:
            return registros
        if not linhas or offset > total:
            raise ValueError('Histórico incompleto')
    raise ValueError('Limite de páginas atingido; histórico incompleto')


def analisar(nota_id, esperado, registros):
    saidas = defaultdict(Decimal)
    entradas = defaultdict(Decimal)
    ids = []
    for m in registros:
        if str(m.get('idOrigem')) != str(nota_id) or str(m.get('objOrigem', '')).lower() != 'notafiscal':
            continue
        ids.append(str(m['id']))
        deposito = str(m['idDeposito'])
        if not deposito.isdigit() or int(deposito) <= 0:
            raise ValueError('Depósito inválido')
        q = quantidade(m['quantidade'])
        tipo = str(m['tipo']).upper()
        if tipo == 'S':
            saidas[deposito] += q
        elif tipo == 'E':
            entradas[deposito] += q
        else:
            return 'REVISAR_TIPO', dict(saidas), dict(entradas), ids
    total = sum(saidas.values(), Decimal(0))
    if entradas:
        estado = 'REVISAR_ENTRADAS_OU_ESTORNO'
    elif total == 0:
        estado = 'SEM_SAIDA_VINCULADA_ENCONTRADA'
    elif total != esperado:
        estado = 'REVISAR_QUANTIDADE'
    elif len(saidas) != 1:
        estado = 'REVISAR_MULTIPLOS_DEPOSITOS'
    else:
        estado = 'SAIDA_VINCULADA_COMPATIVEL'
    return estado, dict(saidas), dict(entradas), ids


def conferir(nota_id, consulta=consultar_api):
    nf = consulta(f'/notas/{nota_id}')
    if str(nf.get('id')) != str(nota_id):
        raise ValueError('ID da NF não confirmado no retorno')
    itens = nf.get('itens')
    if not isinstance(itens, list) or not itens:
        raise ValueError('Itens da NF não reconhecidos')
    agrupado = defaultdict(Decimal)
    for item in itens:
        pid = str(item.get('idProduto', ''))
        if not pid.isdigit() or int(pid) <= 0:
            raise ValueError('Item sem ID de produto válido')
        agrupado[pid] += quantidade(item['quantidade'])
    config = json.loads(Path('instance/piloto_shopmix.json').read_text())
    nomes = {str(v): k.upper() for k, v in config['depositos'].items()}
    print(f"NF: {nf.get('numero')} | ID: {nota_id} | Tipo: {nf.get('tipo')} | Situação: {nf.get('situacao')}")
    for pid, esperado in agrupado.items():
        registros = movimentos(pid, consulta)
        estado, saidas, entradas, ids = analisar(nota_id, esperado, registros)
        print(f'\nProduto {pid} | Quantidade NF: {esperado} | Registros consultados: {len(registros)}')
        print('Resultado:', estado)
        for dep, q in saidas.items():
            print(f'  Saída: {nomes.get(dep, dep)} ({dep}) = {q}')
        for dep, q in entradas.items():
            print(f'  Entrada: {nomes.get(dep, dep)} ({dep}) = {q}')
        print('IDs das movimentações:', ', '.join(ids) or 'nenhum')
    print('\nDIAGNÓSTICO APENAS — não autoriza expedição nem confirma ausência de baixa.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('nota_id', type=int, help='ID interno da NF, não seu número fiscal')
    a = p.parse_args()
    try:
        conferir(a.nota_id)
    except Exception as e:
        print(f'CONFERÊNCIA INCONCLUSIVA: {type(e).__name__}: {e}')
        raise SystemExit(1)


if __name__ == '__main__':
    main()
