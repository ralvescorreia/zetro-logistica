from decimal import Decimal
from tiny_client import consultar


def estoque_fisico(produto_id):

    resposta = consultar(f"/estoque/{produto_id}")

    if str(resposta.get("id")) != str(produto_id):
        raise RuntimeError("Produto retornado incorreto")

    if "saldo" not in resposta:
        raise RuntimeError("Saldo fisico nao retornado")

    saldo = Decimal(str(resposta["saldo"]))

    if not saldo.is_finite():
        raise RuntimeError("Saldo fisico invalido")

    return saldo


def validar_estoque(produto_id, quantidade=1):

    saldo = estoque_fisico(produto_id)
    quantidade = Decimal(str(quantidade))

    if not quantidade.is_finite() or quantidade <= 0:
        raise RuntimeError("Quantidade invalida")

    return {
        "produto_id": produto_id,
        "saldo_fisico": saldo,
        "quantidade": quantidade,
        "autorizado": saldo > 0 and saldo >= quantidade
    }
