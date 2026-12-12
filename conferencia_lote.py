"""Conferência de estoque em lote, somente leitura. Não libera expedições."""
import argparse
import json
import sqlite3
from collections import defaultdict, Counter
from contextlib import closing
from pathlib import Path
from decimal import Decimal
from conferencia_estoque import consultar_api, movimentos, analisar, quantidade

BASE = Path(__file__).resolve().parent
PASTA = BASE / 'instance'


def candidatos():
    cfg = json.loads((PASTA / 'piloto_shopmix.json').read_text())
    skus = set(cfg['produtos_habilitados'])
    cat = json.loads((PASTA / 'produtos_autorizados.json').read_text())
    ids = {str(p['produto_id']) for p in cat['produtos'] if p['sku_tiny'] in skus}
    if len(ids) != len(skus):
        raise ValueError('Catálogo do piloto inconsistente')
    snap = json.loads((PASTA / 'separacao_painel.json').read_text())
    with closing(sqlite3.connect(f'file:{PASTA / "zetro.db"}?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        resultado = []
        for r in snap['linhas']:
            if not str(r.get('nota_id','')).isdigit():
                continue
            p = db.execute('SELECT id, numero, nota_fiscal, status_logistico FROM pedidos WHERE id=?', (r['pedido_id'],)).fetchone()
            if not p or p['status_logistico'] != 'Aguardando' or str(p['nota_fiscal']) != r['nota_id']:
                continue
            itens = db.execute('SELECT produto_id FROM itens_fiscais WHERE pedido_id=?', (p['id'],)).fetchall()
            if not any(str(i['produto_id']) in ids for i in itens):
                continue
            resultado.append((r['nota_id'], r['numero'], r['destino']))
    return resultado


def conferir_lote(alvos, consulta=consultar_api, obter_movimentos=movimentos, depositos=None):
    cache = {}
    erros_cache = {}
    resultados = []
    for nid, pedido, destino in alvos:
        itens = []
        try:
            nf = consulta(f'/notas/{nid}')
            if str(nf.get('id')) != str(nid) or str(nf.get('tipo')) != 'S' or str(nf.get('situacao')) != '6':
                raise ValueError('NF não confirmada como saída autorizada')
            if not isinstance(nf.get('itens'), list) or not nf['itens']:
                raise ValueError('NF sem itens reconhecidos')
            qs = defaultdict(Decimal)
            for item in nf['itens']:
                pid = str(item.get('idProduto',''))
                if not pid.isdigit() or int(pid) <= 0:
                    raise ValueError('Produto inválido na NF')
                qs[pid] += quantidade(item['quantidade'])
            for pid, q in qs.items():
                if pid not in cache and pid not in erros_cache:
                    try:
                        cache[pid] = obter_movimentos(pid, consulta)
                    except Exception as e:
                        erros_cache[pid] = type(e).__name__
                if pid in erros_cache:
                    itens.append((pid, 'INCONCLUSIVO', {}, q))
                    continue
                estado, saidas, entradas, _ = analisar(nid, q, cache[pid])
                itens.append((pid, estado, saidas, q))
            estados = {i[1] for i in itens}
            deps = {d for i in itens for d in i[2]}
            if estados == {'SAIDA_VINCULADA_COMPATIVEL'} and len(deps) == 1:
                dep = next(iter(deps))
                nome = (depositos or {}).get(dep, dep)
                estado = 'BAIXA_COMPATIVEL_' + nome
            elif estados == {'SEM_SAIDA_VINCULADA_ENCONTRADA'}:
                estado = 'SEM_SAIDA_VINCULADA'
            elif 'INCONCLUSIVO' in estados:
                estado = 'INCONCLUSIVO'
            else:
                estado = 'REVISAR_DIVERGENCIA'
            resultados.append((nid, pedido, destino, str(nf.get('numero')), estado, itens))
        except Exception as e:
            resultados.append((nid, pedido, destino, '?', 'INCONCLUSIVO_' + type(e).__name__, itens))
    return resultados, len(cache)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('notas', nargs='*', help='IDs internos das NFs para teste')
    p.add_argument('--piloto', action='store_true', help='Pedidos do snapshot com algum produto habilitado')
    p.add_argument('--limite', type=int, default=10)
    a = p.parse_args()
    if bool(a.notas) == a.piloto or not 1 <= a.limite <= 100 or any(not n.isdigit() for n in a.notas):
        p.error('Informe IDs ou --piloto; limite de 1 a 100')
    alvos = candidatos() if a.piloto else [(n, '-', '-') for n in a.notas]
    alvos = list(dict((r[0], r) for r in alvos).values())
    cfg = json.loads((PASTA / 'piloto_shopmix.json').read_text())
    nomes = {str(v): k.upper() for k,v in cfg['depositos'].items()}
    print(f'NFs encontradas: {len(alvos)} | Nesta consulta: {min(a.limite, len(alvos))}', flush=True)
    resultados, nprod = conferir_lote(alvos[:a.limite], depositos=nomes)
    for nid, pedido, destino, numero, estado, itens in resultados:
        print(f'Pedido {pedido} | NF {numero} ({nid}) | Sugestão {destino} | {estado}')
        for pid, e, saidas, q in itens:
            detalhe = ', '.join(f'{nomes.get(d,d)}={v}' for d,v in saidas.items()) or '-'
            print(f'  Produto {pid} | NF={q} | {e} | {detalhe}')
    print('\nRESUMO')
    for e, n in Counter(r[4] for r in resultados).items():
        print(f'{e}: {n}')
    print(f'Históricos de produtos consultados com sucesso: {nprod}')
    print('Somente diagnóstico; cache desta execução não é prova de saldo atual. Nenhuma alteração ou autorização realizada.')

if __name__ == '__main__':
    main()
