import fcntl

from preparar_shopmix import preparar
from robo_fluxo_real import executar, AUDITORIA
from credenciais_shopmix import obter_credenciais

numero = input("Numero do pedido Tiny: ").strip()
sku = input("SKU Shop Mix [STO4263_001]: ").strip()

sku = sku or "STO4263_001"

pacote = preparar(numero)

if len(pacote["produtos"]) != 1:
    raise SystemExit("Escolha um pedido com um unico produto")

produto = pacote["produtos"][0]

if float(produto["quantidade"]) != 1:
    raise SystemExit("Escolha um pedido com apenas um kit")

print("Pedido:", numero)
print("NF:", pacote["numero_nf"])
print("SKU fiscal original:", produto["sku"])
print("SKU temporario Shop Mix:", sku)
print("Etiqueta:", pacote["nome_etiqueta"])

# Vinculacao temporaria apenas em memoria
produto["sku_shopmix"] = sku

email, senha = obter_credenciais()

AUDITORIA.mkdir(mode=0o700, exist_ok=True)

with (AUDITORIA / "robo.lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    executar(
        email,
        senha,
        "TESTE MANUAL - Pedido " + numero,
        pacote
    )
