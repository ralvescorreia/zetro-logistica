from flask import (
    Flask, render_template, request,
    redirect, session, url_for, abort
)
from werkzeug.security import check_password_hash
from pathlib import Path
import json
import secrets
import sqlite3

BASE = Path(__file__).resolve().parent
DB = BASE / "instance" / "zetro.db"

config = json.loads(
    (BASE / "instance" / "config.json").read_text()
)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=config["secret_key"],
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict"
)

def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(32)
    return session["csrf"]

def validar_csrf():
    token = request.form.get("csrf", "")
    esperado = session.get("csrf", "")
    if not esperado or not secrets.compare_digest(
        token.encode(), esperado.encode()
    ):
        abort(400)

@app.route("/login", methods=["GET", "POST"])
def login():
    erro = None

    if request.method == "POST":
        validar_csrf()

        usuario = request.form.get("usuario", "")
        senha = request.form.get("senha", "")

        if (
            usuario == config["usuario"]
            and check_password_hash(config["senha"], senha)
        ):
            session.clear()
            session["usuario"] = usuario
            return redirect(url_for("home"))

        erro = "Usuario ou senha incorretos."

    return render_template(
        "painel.html", logado=False,
        erro=erro, csrf=csrf_token()
    )


# ZETRO_TEMU_AGRUPAMENTO_20261212
# ZETRO_CONTROLE_TEMU_20261212 — somente leitura do controle logistico existente
from contextlib import closing as _temu_closing
from datetime import date as _temu_date

_TEMU_GRUPOS = {'temu_pendentes': 'pendentes', 'temu_expedidos': 'expedidos', 'temu_fora': 'fora', 'temu_conferir': 'conferir', 'temu_shopmix': 'shopmix', 'temu_enviados': 'enviados', 'temu_erros': 'erros', 'temu_processando': 'processando'}

def _temu_periodo(inicio, fim):
    try:
        inicio = _temu_date.fromisoformat(inicio).isoformat() if inicio else ''
        fim = _temu_date.fromisoformat(fim).isoformat() if fim else ''
    except (ValueError, TypeError):
        abort(400, 'Periodo Temu invalido')
    if inicio and fim and inicio > fim:
        abort(400, 'Data inicial posterior a data final')
    return inicio, fim

def _temu_status_nome(valor):
    from pedidos import STATUS
    chave = str(valor)
    numero = int(chave) if chave.isdigit() else -1
    return str(STATUS.get(valor, STATUS.get(chave, STATUS.get(numero, 'Desconhecido'))))

def _temu_pedidos(destino, busca, status, inicio, fim, canal, visao):
    # A classificacao e os itens fiscais continuam vindo das estruturas existentes.
    # Nao confiar em status_nome Enviado para confirmar expedicao Temu.
    inicio, fim = _temu_periodo(inicio, fim)
    cond = ['1=1']; args = []
    if canal:
        cond.append('LOWER(TRIM(p.marketplace))=LOWER(?)')
        args.append(canal)
    if destino:
        cond.append('p.destino_efetivo = ?'); args.append(destino)
    if busca:
        termo = '%' + busca.lower().replace('!', '!!').replace('%','!%').replace('_','!_') + '%'
        cond.append("""(LOWER(CAST(p.numero AS TEXT)) LIKE ? ESCAPE '!'
                    OR LOWER(COALESCE(CAST(p.nota_fiscal AS TEXT), '')) LIKE ? ESCAPE '!'
                    OR EXISTS (SELECT 1 FROM itens_fiscais i WHERE i.pedido_id=p.id
                      AND (LOWER(COALESCE(i.sku,'')) LIKE ? ESCAPE '!'
                           OR LOWER(COALESCE(i.descricao,'')) LIKE ? ESCAPE '!')))""")
        args.extend([termo]*4)
    if inicio:
        cond.append('SUBSTR(p.data_pedido,1,10) >= ?'); args.append(inicio)
    if fim:
        cond.append('SUBSTR(p.data_pedido,1,10) <= ?'); args.append(fim)
    from operacao import prod_catalogo
    from baixa_shopmix import configuracao

    try:
        catalogo = prod_catalogo(configuracao())
        catalogo_ok = True
    except Exception:
        catalogo = {}
        catalogo_ok = False

    habilitado = request.args.get('habilitado','')

    expr = """CASE
        WHEN _catalogo_ok()=0 OR NOT EXISTS (
            SELECT 1 FROM itens_fiscais i
            WHERE i.pedido_id=p.id
        ) THEN -1
        WHEN NOT EXISTS (
            SELECT 1 FROM itens_fiscais i
            WHERE i.pedido_id=p.id
            AND _sku_habilitado(i.produto_id,i.sku)=0
        ) THEN 1
        ELSE 0 END"""

    if habilitado in ('sim','nao'):
        cond.append('('+expr+') = ?')
        args.append(1 if habilitado=='sim' else 0)

    cte = """WITH base_temu AS (
        SELECT p.*, """ + expr + """ AS habilitado, _temu_status_nome(p.situacao) AS status_nome, o.estado AS temu_compra,
            (SELECT m.estado FROM prod.envio_manual m
             WHERE m.pedido_id=CAST(p.id AS TEXT)
             AND m.nf=CAST(p.nota_fiscal AS TEXT)
            ) AS envio_manual,
            (SELECT m.detalhe FROM prod.envio_manual m
             WHERE m.pedido_id=CAST(p.id AS TEXT)
             AND m.nf=CAST(p.nota_fiscal AS TEXT)
            ) AS envio_manual_detalhe, o.ordem AS ordem_shopmix, e.destino AS exp_destino, t.consultado AS consulta_temu, CASE
            WHEN CAST(p.situacao AS TEXT)='8'
                 OR LOWER(TRIM(COALESCE(_temu_status_nome(p.situacao),''))) LIKE 'cancel%'
                 OR LOWER(TRIM(COALESCE(_temu_status_nome(p.situacao),''))) LIKE 'dados incomplet%'
                THEN 'fora'
            WHEN o.estado='COMPRA_CONFIRMADA'
                 THEN 'shopmix'
            WHEN o.estado IN (
                 'COMPRA_INCERTA','COMPRA_ENVIANDO',
                 'ESTOQUE_ENVIANDO','EXPEDICAO_INCERTA',
                 'ETIQUETA_BLOQUEADA','DIVERGENTE')
                 OR p.status_logistico='Erro'
                 OR e.estado='Bloqueado' THEN 'erros'
            WHEN p.status_logistico='Postado'
                 OR LOWER(TRIM(_temu_status_nome(p.situacao)))
                 IN ('entregue','postado') THEN 'enviados'
            WHEN LOWER(TRIM(p.marketplace))!='temu'
                 AND (CAST(p.situacao AS TEXT)='5'
                 OR LOWER(TRIM(_temu_status_nome(p.situacao)))='enviado')
                 AND o.estado IS NULL THEN 'enviados'
            WHEN e.estado='Concluido'
                 OR p.status_logistico='Expedido'
                 OR o.estado='ETIQUETA_PRONTA'
                 OR t.grupo='expedidos' THEN 'expedidos'
            WHEN o.estado IS NOT NULL
                 OR e.estado IS NOT NULL
                 OR p.status_logistico='Processando'
                 THEN 'processando'
            WHEN LOWER(TRIM(p.marketplace))='temu'
                 AND CAST(p.situacao AS TEXT)='5' THEN
                 CASE WHEN t.grupo='pendentes'
                 THEN 'pendentes' ELSE 'conferir' END
            WHEN LOWER(TRIM(_temu_status_nome(p.situacao)))
                 ='faturado' THEN 'pendentes'
            WHEN LOWER(TRIM(_temu_status_nome(p.situacao)))
                 ='pronto para envio' THEN 'expedidos'
            ELSE 'conferir'  END AS temu_grupo
        FROM pedidos_operacionais p
        LEFT JOIN prod.operacoes o ON CAST(o.pedido_id AS TEXT)=CAST(p.id AS TEXT)
          AND o.nf=CAST(p.nota_fiscal AS TEXT)
        LEFT JOIN exp_itens e
          ON e.pedido_id=p.id
          AND e.nota_id=CAST(p.nota_fiscal AS TEXT)
        LEFT JOIN temu_expedicao_cache t ON t.pedido_id=CAST(p.id AS TEXT) AND t.nf=CAST(p.nota_fiscal AS TEXT)
        WHERE """ + ' AND '.join(cond) + ') '
    abas = {
        'pendentes': "temu_grupo IN ('pendentes','expedidos','processando','erros','conferir')",
        'temu': '1=1',
        'shopmix': "(temu_compra IS NOT NULL OR exp_destino='Shop Mix' OR (exp_destino IS NULL AND destino_manual='Shop Mix'))",
        'erros': "temu_grupo IN ('erros','conferir')",
        'historico': "temu_grupo IN ('shopmix','enviados','fora')",
        'todos': '1=1'
    }
    filtro, filtro_args = ' WHERE '+abas[visao], []
    if status in _TEMU_GRUPOS:
        filtro += ' AND temu_grupo=?'
        filtro_args = [_TEMU_GRUPOS[status]]
    # Abre a base em modo somente leitura, inclusive no painel.
    uri = Path(DB).resolve().as_uri() + '?mode=ro'
    with _temu_closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.create_function("_temu_status_nome", 1, _temu_status_nome)
        conn.create_function("_catalogo_ok", 0, lambda: int(catalogo_ok))
        conn.create_function("_sku_habilitado", 2,
            lambda pid,sku: int(str(pid) in catalogo
            and catalogo[str(pid)]==str(sku or '').strip()))
        conn.execute('ATTACH DATABASE ? AS prod', ((Path(DB).resolve().parent/'producao_shopmix.db').as_uri()+'?mode=ro',))
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        cont = dict.fromkeys(_TEMU_GRUPOS.values(), 0)
        for grupo, n in conn.execute(cte + 'SELECT temu_grupo,COUNT(*) FROM base_temu WHERE '+abas[visao]+' GROUP BY temu_grupo', args):
            cont[grupo] = n
        cont['todos'] = sum(cont.values())
        cont['total_a_expedir'] = conn.execute(cte + """
            SELECT COUNT(DISTINCT id)
            FROM base_temu
            WHERE (
                LOWER(TRIM(marketplace)) != 'temu'
                AND LOWER(TRIM(status_nome)) IN (
                    'faturado','pronto para envio'
                )
            ) OR (
                LOWER(TRIM(marketplace)) = 'temu'
                AND temu_grupo = 'pendentes'
            )
        """, args).fetchone()[0]


        cont['calc_marketplaces'] = [
            {
                'marketplace': r[0],
                'total': r[1],
                'faturados': r[2],
                'prontos': r[3],
                'temu': r[4]
            }
            for r in conn.execute(cte + """
                SELECT MIN(TRIM(marketplace)),
                       COUNT(DISTINCT id),
                       COUNT(DISTINCT CASE
                           WHEN LOWER(TRIM(marketplace))!='temu'
                           AND LOWER(TRIM(status_nome))='faturado'
                           THEN id END),
                       COUNT(DISTINCT CASE
                           WHEN LOWER(TRIM(marketplace))!='temu'
                           AND LOWER(TRIM(status_nome))='pronto para envio'
                           THEN id END),
                       COUNT(DISTINCT CASE
                           WHEN LOWER(TRIM(marketplace))='temu'
                           THEN id END)
                FROM base_temu
                WHERE (
                    LOWER(TRIM(marketplace)) != 'temu'
                    AND LOWER(TRIM(status_nome)) IN (
                        'faturado','pronto para envio'
                    )
                ) OR (
                    LOWER(TRIM(marketplace)) = 'temu'
                    AND temu_grupo = 'pendentes'
                )
                GROUP BY LOWER(TRIM(marketplace))
                ORDER BY COUNT(DISTINCT id) DESC
            """, args)
        ]

        cont['postados'] = conn.execute(cte + "SELECT COUNT(*) FROM base_temu WHERE temu_grupo='expedidos' AND status_logistico='Postado'", args).fetchone()[0]
        total = conn.execute(cte + 'SELECT COUNT(*) FROM base_temu' + filtro, args+filtro_args).fetchone()[0]
        pag = calcular_paginacao(total)
        # Mesma estrutura de linhas da tela existente; somente 25 itens por pagina.
        rows = [dict(r) for r in conn.execute(cte + 'SELECT * FROM base_temu' + filtro +
                    ' ORDER BY data_pedido DESC, id DESC LIMIT 25 OFFSET ?',
                    args+filtro_args+[(pag['pagina']-1)*25])]
        for r in rows:
            r['itens'] = [dict(i) for i in conn.execute(
                'SELECT sku,descricao,quantidade FROM itens_fiscais WHERE pedido_id=?', (r['id'],))]
            for i in r['itens']:
                # O template original usa filtros numericos na quantidade.
                try: i['quantidade'] = float(i['quantidade'])
                except (ValueError, TypeError): i['temu_quantidade_invalida'] = True; i['quantidade'] = 0.0
    return rows, pag, cont


def _estoque_painel():
    from decimal import Decimal
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    try:
        dados=json.loads(
            (BASE/'instance'/'separacao_painel.json').read_text()
        )

        dt=datetime.fromisoformat(dados['atualizado'])
        if dt.tzinfo is None:
            return {}, 'Horário desconhecido', True

        atualizado=dt.astimezone(
            ZoneInfo('America/Sao_Paulo')
        ).strftime('%d/%m/%Y %H:%M')

        idade=(datetime.now(timezone.utc)-dt).total_seconds()
        desatualizado=idade>1800 or idade < -60

        saldos={}
        duplicados=set()

        for r in dados.get('estoque',[]):
            sku=str(r.get('sku') or '').strip()

            if not sku:
                continue

            if sku in saldos:
                duplicados.add(sku)
                continue

            saldos[sku]={}

            for deposito in ('geral','shopmix'):
                try:
                    v=Decimal(str(r[deposito]))
                    saldos[sku][deposito]=(
                        format(v,'f') if v.is_finite() else '—'
                    )
                except Exception:
                    saldos[sku][deposito]='—'

        for sku in duplicados:
            saldos.pop(sku,None)

        return saldos,atualizado,desatualizado

    except Exception:
        return {}, 'Não disponível', True


@app.route("/")
def home():
    if "usuario" not in session:
        return redirect(url_for("login"))

    if 'temu_inicio' not in request.args and 'temu_fim' not in request.args:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo

        hoje=datetime.now(ZoneInfo('America/Sao_Paulo')).date()
        filtros=request.args.to_dict()
        filtros['temu_inicio']='2026-12-11'
        filtros['temu_fim']=hoje.isoformat()

        return redirect(url_for('home', **filtros))

    with sqlite3.connect(DB) as conn:
        conn.execute("SELECT 1")

    from pedidos import listar_pedidos


    with sqlite3.connect(DB) as conn:
        indicadores = {
            "total": conn.execute(
                "SELECT COUNT(*) FROM pedidos_operacionais"
            ).fetchone()[0],
            "shopmix": conn.execute(
                "SELECT COUNT(*) FROM pedidos_operacionais WHERE destino_efetivo='Shop Mix'"
            ).fetchone()[0],
            "propria": conn.execute(
                "SELECT COUNT(*) FROM pedidos_operacionais WHERE destino_efetivo='Propria'"
            ).fetchone()[0],
            "revisao": conn.execute(
                "SELECT COUNT(*) FROM pedidos_operacionais WHERE destino_efetivo='Revisao'"
            ).fetchone()[0]
        }

        canais = conn.execute("""
            SELECT marketplace, COUNT(*)
            FROM pedidos_operacionais
            GROUP BY marketplace
            ORDER BY COUNT(*) DESC
        """).fetchall()

    canal = request.args.get("canal", "")
    destino = request.args.get("destino", "")
    busca = request.args.get("busca", "").strip()

    logistica_status = request.args.get("logistica_status", "")

    visao = request.args.get('visao') or ('temu' if canal.strip().lower()=='temu' else 'pendentes')
    if visao not in ('pendentes','temu','shopmix','erros','historico','todos'):
        abort(400)
    if visao=='temu':
        canal='Temu'

    pedidos,paginacao,temu_totais = _temu_pedidos(
        '', busca, logistica_status,
        request.args.get('temu_inicio',''),
        request.args.get('temu_fim',''),
        canal, visao)

    estoque_painel,estoque_atualizado,estoque_antigo = _estoque_painel()

    return render_template(
        "painel.html",
        estoque_painel=estoque_painel,
        estoque_atualizado=estoque_atualizado,
        estoque_antigo=estoque_antigo,
        paginacao=paginacao,
        temu_totais=temu_totais, visao=visao,
        log_status=STATUS_LOGISTICOS,
        log_totais=indicadores_logisticos(),
        logado=True,
        csrf=csrf_token(),
        pedidos=pedidos,
        indicadores=indicadores,
        canais=canais,
        job=ultimo_job()
    )

@app.route("/logout", methods=["POST"])
def logout():
    validar_csrf()
    session.clear()
    return redirect(url_for("login"))

from tiny import tiny
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.register_blueprint(tiny)


from jobs import solicitar_sincronizacao, ultimo_job

@app.route("/sincronizar", methods=["POST"])
def sincronizar_tiny():
    if "usuario" not in session:
        return redirect("/login")

    validar_csrf()
    solicitar_sincronizacao()

    return redirect(url_for("home"))

from produtos import listar_produtos, salvar_regra

@app.route("/produtos", methods=["GET", "POST"])
def produtos_page():
    if "usuario" not in session:
        return redirect("/login")

    if request.method == "POST":
        validar_csrf()

        try:
            salvar_regra(
                request.form.get("sku", ""),
                request.form.get("destino", "")
            )
        except ValueError:
            abort(400)

        return redirect(url_for("produtos_page", salvo=1))

    produtos = listar_produtos()

    indicadores = {
        "total": len(produtos),
        "shopmix": sum(p["destino"] == "Shop Mix" for p in produtos),
        "propria": sum(p["destino"] == "Propria" for p in produtos),
        "revisao": sum(p["destino"] == "Revisao" for p in produtos),
        "sem_regra": sum(not p["destino"] for p in produtos)
    }

    busca = request.args.get("busca", "").strip().casefold()

    if busca:
        produtos = [
            p for p in produtos
            if busca in p["sku"].casefold()
            or busca in (p["descricao"] or "").casefold()
        ]

    paginacao = calcular_paginacao(len(produtos))
    inicio = (paginacao["pagina"] - 1) * 25
    produtos = produtos[inicio:inicio + 25]

    return render_template(
        "produtos.html",
        paginacao=paginacao,
        produtos=produtos,
        vinculos=listar_vinculos(),
        indicadores=indicadores,
        csrf=csrf_token()
    )




@app.route("/produtos/automacao", methods=["GET", "POST"])
def automacao_produtos_page():
    import os
    import fcntl
    import tempfile
    from contextlib import closing
    from operacao import prod_catalogo, AUDITORIA
    from baixa_shopmix import configuracao

    if "usuario" not in session:
        return redirect("/login")

    arquivo = BASE / "instance" / "piloto_shopmix.json"
    catalogo = BASE / "instance" / "produtos_autorizados.json"

    def carregar():
        cfg = json.loads(arquivo.read_text())
        cat = json.loads(catalogo.read_text())["produtos"]
        prod_catalogo(cfg)
        return cfg, cat

    def vinculos():
        with closing(sqlite3.connect(
            DB.resolve().as_uri()+"?mode=ro",
            uri=True
        )) as db:
            return {
                sku: sm for sku, sm, n in db.execute("""
                    SELECT sku_tiny, MAX(sku_shopmix), COUNT(*)
                    FROM vinculos_shopmix
                    GROUP BY sku_tiny
                """) if n==1 and str(sm or "").strip()
            }

    def salvar(texto):
        fd, tmp = tempfile.mkstemp(dir=arquivo.parent)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(texto)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, arquivo.stat().st_mode & 0o777)
            os.replace(tmp, arquivo)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    erro = None

    if request.method == "POST":
        validar_csrf()
        sku = request.form.get("sku", "")
        acao = request.form.get("acao", "")

        try:
            with (AUDITORIA/"robo.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

                cfg, cat = carregar()

                if sum(p["sku_tiny"]==sku for p in cat)!=1:
                    raise ValueError("Produto fora do catalogo")

                hab = set(cfg["produtos_habilitados"])

                if acao=="vincular":
                    from shopmix import salvar_vinculo

                    sm = request.form.get("sku_shopmix", "").strip()

                    if not sm or len(sm)>200 or any(ord(c)<32 for c in sm):
                        raise ValueError("Informe um SKU Shop Mix valido")

                    if sku in hab:
                        raise ValueError("Produto habilitado; vinculo bloqueado")

                    with closing(sqlite3.connect(
                        DB.resolve().as_uri()+"?mode=ro",
                        uri=True
                    )) as db:
                        existentes = db.execute(
                            "SELECT sku_shopmix FROM vinculos_shopmix WHERE sku_tiny=?",
                            (sku,)
                        ).fetchall()

                    if len(existentes)>1 or any(
                        str(r[0] or "").strip() for r in existentes
                    ):
                        raise ValueError("Produto ja possui vinculo")

                    salvar_vinculo(sku, sm)

                    app.logger.info(
                        "Novo vinculo Shop Mix: %s | %s | %s",
                        session["usuario"], sku, sm
                    )

                    return redirect(url_for(
                        "automacao_produtos_page", vinculado=1
                    ))

                if acao=="habilitar":
                    if sku not in vinculos():
                        raise ValueError("Produto sem vinculo Shop Mix")
                    hab.add(sku)
                elif acao=="desabilitar":
                    hab.discard(sku)
                else:
                    abort(400)

                cfg["produtos_habilitados"] = sorted(hab)
                prod_catalogo(cfg)

                anterior = arquivo.read_text()
                salvar(json.dumps(cfg, ensure_ascii=False, indent=2))

                try:
                    conferido = configuracao()
                    prod_catalogo(conferido)
                    if set(conferido["produtos_habilitados"]) != hab:
                        raise ValueError("Configuracao divergente")
                except Exception:
                    salvar(anterior)
                    raise ValueError("Configuracao recusada e restaurada")

                app.logger.info(
                    "Automacao produtos: %s | %s | %s",
                    session["usuario"], sku, acao
                )

            return redirect(url_for(
                "automacao_produtos_page", salvo=1
            ))

        except BlockingIOError:
            erro = "Robo em processamento. Tente novamente depois."
        except ValueError as e:
            erro = str(e)

    cfg, cat = carregar()
    hab = set(cfg["produtos_habilitados"])
    vs = vinculos()

    nomes = {
        p["sku"]: p.get("descricao") or ""
        for p in listar_produtos()
    }

    produtos = [
        {
            "sku": p["sku_tiny"],
            "descricao": nomes.get(p["sku_tiny"], ""),
            "shopmix": vs.get(p["sku_tiny"], ""),
            "habilitado": p["sku_tiny"] in hab
        }
        for p in cat
    ]

    produtos.sort(key=lambda p: (
        p["descricao"], p["sku"]
    ))

    return render_template(
        "automacao_produtos.html",
        produtos=produtos,
        total=len(hab),
        erro=erro,
        csrf=csrf_token()
    )




@app.route("/shopmix/envio-manual", methods=["POST"])
def envio_manual_page():
    from contextlib import closing
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if "usuario" not in session:
        return redirect("/login")

    validar_csrf()

    ids=set(request.form.getlist("pedido_ids"))

    if not ids or len(ids)>25:
        abort(400)

    selecionados={
        (pid,request.form.get("nf_"+pid,""))
        for pid in ids
    }

    if not all(
        pid.isascii() and pid.isdigit()
        and nf.isascii() and nf.isdigit()
        for pid,nf in selecionados
    ):
        abort(400)

    arquivo=BASE/"instance"/"producao_shopmix.db"
    total=0

    try:
        with closing(sqlite3.connect(
            DB.resolve().as_uri()+"?mode=ro",
            uri=True,timeout=15
        )) as local:

            with closing(sqlite3.connect(
                arquivo.resolve().as_uri()+"?mode=rw",
                uri=True,timeout=15
            )) as prod, prod:

                for pid,nf in selecionados:
                    pedido=local.execute("""
                        SELECT numero
                        FROM pedidos_operacionais
                        WHERE CAST(id AS TEXT)=?
                          AND CAST(nota_fiscal AS TEXT)=?
                    """,(pid,nf)).fetchone()

                    if not pedido:
                        continue

                    anterior=prod.execute("""
                        SELECT estado FROM operacoes
                        WHERE pedido_id=? AND nf=?
                    """,(pid,nf)).fetchone()

                    if anterior and anterior[0]=='COMPRA_CONFIRMADA':
                        continue

                    r=prod.execute("""
                        INSERT INTO envio_manual VALUES
                            (?, ?, ?, ?, 'PENDENTE', '', ?)
                        ON CONFLICT(pedido_id,nf)
                        DO UPDATE SET
                            estado='PENDENTE',
                            detalhe='',
                            usuario=excluded.usuario,
                            atualizado=excluded.atualizado
                        WHERE envio_manual.estado='REVISAR'
                    """,(
                        pid,nf,str(pedido[0]),
                        session["usuario"],
                        datetime.now(
                            ZoneInfo('America/Sao_Paulo')
                        ).isoformat()
                    ))

                    total+=r.rowcount

        flash(
            f"{total} de {len(ids)} pedidos solicitados. "
            "A produção dará prioridade aos elegíveis.",
            "success" if total else "error"
        )

    except Exception:
        app.logger.exception("Falha no envio manual")
        flash("Não foi possível solicitar o envio.","error")

    campos=(
        "pagina","visao","canal","destino","busca",
        "logistica_status","temu_inicio","temu_fim",
        "habilitado"
    )

    return redirect(url_for("home",**{
        c:request.form.get(c) or None
        for c in campos
    })+"#pedidos")




@app.route("/zetro-sw.js")
def zetro_service_worker():
    from flask import send_from_directory

    resposta = send_from_directory(
        app.static_folder,
        "zetro-sw.js",
        mimetype="application/javascript"
    )

    resposta.headers["Cache-Control"] = "no-cache"
    resposta.headers["Service-Worker-Allowed"] = "/"
    return resposta


def calcular_paginacao(total):
    por_pagina = 25
    paginas = max(1, (total + por_pagina - 1) // por_pagina)

    pagina = request.args.get("pagina", 1, type=int)
    pagina = max(1, min(pagina, paginas))

    return {
        "pagina": pagina,
        "paginas": paginas,
        "total": total,
        "inicio": (pagina - 1) * por_pagina + 1 if total else 0,
        "fim": min(pagina * por_pagina, total)
    }

@app.template_filter("data_br")
def data_br(valor):
    from datetime import date

    if not valor:
        return "—"

    try:
        return date.fromisoformat(str(valor)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return str(valor)


from classificacao import (
    contar_classificados,
    listar_classificados,
    salvar_excecao
)

@app.route("/pedido/excecao", methods=["POST"])
def pedido_excecao():
    if "usuario" not in session:
        return redirect("/login")

    validar_csrf()

    pedido_id = request.form.get("pedido_id", type=int)

    try:
        salvar_excecao(
            pedido_id,
            request.form.get("destino_manual", "")
        )
    except ValueError:
        abort(400)

    return redirect(url_for(
        "home",
        pagina=request.form.get("pagina", 1, type=int),
        canal=request.form.get("canal") or None,
        destino=request.form.get("destino_filtro") or None,
        busca=request.form.get("busca") or None,
        logistica_status=request.form.get("logistica_status") or None,
        visao=request.form.get("visao") or None,
        habilitado=request.form.get("habilitado") or None,
        temu_inicio=request.form.get("temu_inicio") or None,
        temu_fim=request.form.get("temu_fim") or None
    ) + "#pedidos")


from flask import flash
from logistica import (
    STATUS_LOGISTICOS,
    indicadores_logisticos,
    alterar_status
)

@app.route("/logistica/status", methods=["POST"])
def logistica_status_page():

    if "usuario" not in session:
        return redirect("/login")

    validar_csrf()

    try:
        total = alterar_status(
            request.form.getlist("pedido_ids"),
            request.form.get("novo_status", ""),
            session["usuario"]
        )

        flash(f"{total} pedidos atualizados.", "success")

    except ValueError as erro:
        flash(str(erro), "error")

    return redirect(url_for(
        "home",
        pagina=request.form.get("pagina", 1, type=int),
        canal=request.form.get("canal") or None,
        destino=request.form.get("destino") or None,
        busca=request.form.get("busca") or None,
        logistica_status=request.form.get("logistica_status") or None,
        visao=request.form.get("visao") or None,
        habilitado=request.form.get("habilitado") or None,
        temu_inicio=request.form.get("temu_inicio") or None,
        temu_fim=request.form.get("temu_fim") or None
    ) + "#pedidos")


from expedicao import bp as expedicao_bp
app.register_blueprint(expedicao_bp)


from shopmix import listar_vinculos, salvar_vinculo

@app.route("/shopmix/vinculo", methods=["POST"])
def shopmix_vinculo_page():

    if "usuario" not in session:
        return redirect("/login")

    validar_csrf()

    try:
        salvar_vinculo(
            request.form.get("sku_tiny", ""),
            request.form.get("sku_shopmix", "")
        )
    except ValueError:
        abort(400)

    return redirect(url_for(
        "produtos_page",
        salvo_vinculo=1,
        pagina=request.form.get("pagina", 1, type=int),
        busca=request.form.get("busca") or None
    ))

from auditoria import auditoria
app.register_blueprint(auditoria)
from monitoramento import monitoramento
app.register_blueprint(monitoramento)

# Painel de separacao (somente simulacao)
from painel_piloto import registrar as registrar_piloto
registrar_piloto(app, csrf_token, validar_csrf)


# ZETRO FINANCEIRO SHOPMIX
from financeiro_shopmix import registrar as registrar_financeiro_shopmix
registrar_financeiro_shopmix(app)

