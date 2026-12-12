import json
import time
import requests

from pathlib import Path
from decimal import Decimal
from tiny_client import consultar

PASTA = Path(__file__).resolve().parent / "instance"


def configuracao():
    return json.loads(
        (PASTA / "piloto_shopmix.json").read_text()
    )


def consultar_seguro(produto_id):

    for tentativa in range(4):

        try:
            return consultar(f"/estoque/{produto_id}")

        except requests.HTTPError as erro:

            if (
                erro.response is None
                or erro.response.status_code != 429
                or tentativa == 3
            ):
                raise

            print("Limite da API. Nova tentativa em 65s.")
            time.sleep(65)


def estoque_por_deposito(produto_id):

    config = configuracao()
    dados = consultar_seguro(produto_id)

    if str(dados.get("id")) != str(produto_id):
        raise RuntimeError("Produto retornado incorreto")

    resultado = {}

    for nome, deposito_id in config["depositos"].items():

        encontrados = [
            d for d in dados["depositos"]
            if str(d["id"]) == str(deposito_id)
        ]

        if len(encontrados) != 1:
            raise RuntimeError(
                f"Deposito nao localizado: {nome}"
            )

        deposito = encontrados[0]

        saldo = Decimal(str(deposito["saldo"]))

        if not saldo.is_finite():
            raise RuntimeError("Saldo fisico invalido")

        resultado[nome] = saldo

    return resultado


if __name__ == "__main__":

    config = configuracao()

    catalogo = json.loads(
        (PASTA / "produtos_autorizados.json").read_text()
    )

    print("\nZETRO | ESTOQUE POR DEPOSITO\n")

    print(
        f"{'SKU':<20}"
        f"{'GERAL':>10}"
        f"{'SHOP MIX':>12}"
        f"{'RESERVA':>10}"
    )

    print("-" * 52)

    for sku in config["produtos_habilitados"]:

        produtos = [
            p for p in catalogo["produtos"]
            if p["sku_tiny"] == sku
        ]

        if len(produtos) != 1:
            raise RuntimeError(
                f"Produto nao identificado: {sku}"
            )

        saldos = estoque_por_deposito(
            produtos[0]["produto_id"]
        )

        print(
            f"{sku:<20}"
            f"{str(saldos['geral']):>10}"
            f"{str(saldos['shopmix']):>12}"
            f"{str(saldos['reserva']):>10}"
        )

        time.sleep(5)

    print("\nConsulta concluida.")
