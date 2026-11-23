"""Interface — olha e dispara, nunca executa.

Toda operação real acontece em `motor.py` e `restaurar.py`, os mesmos módulos
que a CLI usa. As rotas aqui abrem uma thread e devolvem a página; o progresso
vem do catálogo, gravado pelo motor. Foi exatamente o inverso disso que
inviabilizou o MVP em React: um navegador não executa pg_dump, então o
progresso de lá era `sleep(700ms)` e o SHA-256 era `Math.random()`.

Uso:
    python web.py        →  http://127.0.0.1:5401

Escuta só em 127.0.0.1. Sem login, como o resto do escopo — mas então o
servidor não pode ficar exposto na rede.
"""

from __future__ import annotations

import os
import threading

from datetime import datetime
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for

import banco
import motor
import restaurar as restauracao
import travas
from configuracao import raiz_backup, raiz_permitida, servidores_vps
from projetos import (
    AMBIENTE_LOCAL,
    AMBIENTE_VPS,
    CONTAINER_SANDBOX,
    PROJETOS,
    RAIZ_PROJETOS,
    por_slug,
)

USUARIO_SANDBOX = "sandbox"
ROTULOS = {"banco": "Banco de dados", "codigo": "Código", "volume": "Volume"}

# A tarefa agendada roda todo dia. Dois dias sem nenhuma execução no catálogo
# não é falha registrada — é ausência de registro, que foi exatamente como uma
# tarefa desabilitada passou despercebida. Dois dias em vez de um para não
# alarmar por um único atraso (host desligado numa noite).
DIAS_DE_SILENCIO_ATE_ALERTAR = 2

# A tarefa agendada faz duas coisas: sincroniza os projetos de origem VPS e faz
# backup dos locais. Uma falha em qualquer outro par projeto/operação veio de
# uma chamada manual — inclusive as recusas de `backup` num projeto de origem
# VPS, que o motor rejeita por projeto. Nada as repetirá, então elas nunca
# sairiam do destaque sozinhas; e um alerta que não some é um alerta que se
# aprende a ignorar.
OPERACAO_DO_AGENDAMENTO = {AMBIENTE_LOCAL: "backup", AMBIENTE_VPS: "sincronizacao"}

app = Flask(__name__)


# --------------------------------------------------------------------------
# Fronteira de origem
# --------------------------------------------------------------------------
#
# Escutar em 127.0.0.1 impede que a rede alcance este servidor. NÃO impede
# duas coisas que passam pelo navegador de quem está no host:
#
# 1. CSRF de origem cruzada -- enquanto `web.py` estiver rodando, qualquer
#    página aberta no navegador pode enviar um POST de formulário para
#    `http://127.0.0.1:5401/...` sem precisar ler a resposta. Isso dispara
#    backups em série ou alterna a marca de "fixado" nos artefatos.
# 2. DNS rebinding -- um domínio hostil que resolva para 127.0.0.1 faz o
#    navegador falar com este servidor mandando `Host: dominio.hostil`, e aí
#    até as rotas GET (o catálogo, o progresso das execuções) viram leitura
#    para fora.
#
# Duas checagens baratas fecham as duas, sem trazer login nem `SECRET_KEY`
# para um utilitário que não tem nenhum dos dois:
#
# - `Host` precisa ser loopback, em toda requisição -- mata o rebinding;
# - Nos métodos mutantes, a origem informada deve ser a desta aplicação, inclusive a porta.
#
# Origin ausente é aceito de propósito: navegador sempre manda `Origin` num
# POST de formulário, então a ausência significa cliente que não é navegador
# (curl, script) -- que não é o cenário de CSRF e é como a CLI conversaria
# com o servidor se um dia precisar.
HOSTS_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
METODOS_MUTANTES = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _hospedeiro(valor: str) -> str:
    """Valida a autoridade do cabeçalho Host e extrai seu hostname."""
    try:
        endereco = urlsplit(f"//{valor}")
        if endereco.username is not None or endereco.path or endereco.query or endereco.fragment:
            return ""
        _ = endereco.port  # valida o formato e o intervalo da porta
        return endereco.hostname or ""
    except ValueError:
        return ""


@app.context_processor
def _estado_do_docker() -> dict[str, bool]:
    """Toda tela diz se o Docker responde: o rodapé não afirma o que não conferiu."""
    return {"docker_ok": motor.docker_disponivel()}


@app.before_request
def _recusar_origem_estranha():
    if _hospedeiro(request.host) not in HOSTS_LOOPBACK:
        abort(403, "este servidor só atende em loopback")

    if request.method not in METODOS_MUTANTES:
        return None

    origem = request.headers.get("Origin")
    if origem is not None and origem.lower() != f"{request.scheme}://{request.host}".lower():
        abort(403, "origem não permitida")
    return None


# Tudo que a página carrega vem deste mesmo servidor: um script, uma folha de
# estilo, nenhum trecho embutido no HTML. A política recusa o resto, de modo
# que um texto do catálogo que vire marcação não executa nem busca nada fora.
CABECALHOS_DE_SEGURANCA = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@app.after_request
def _cabecalhos_de_seguranca(resposta):
    for nome, valor in CABECALHOS_DE_SEGURANCA.items():
        resposta.headers.setdefault(nome, valor)
    return resposta


# --------------------------------------------------------------------------
# Apresentação
# --------------------------------------------------------------------------


@app.template_filter("tamanho")
def filtro_tamanho(bytes_: int | None) -> str:
    if not bytes_:
        return "—"
    valor = float(bytes_)
    for unidade in ("B", "KB", "MB", "GB"):
        if valor < 1024 or unidade == "GB":
            return f"{valor:.1f} {unidade}"
        valor /= 1024
    return f"{valor:.1f} GB"


@app.template_filter("momento")
def filtro_momento(texto: str | None) -> str:
    if not texto:
        return "nunca"
    data, _, hora = texto.partition("T")
    ano, mes, dia = data.split("-")
    return f"{dia}/{mes} {hora[:5]}"


# --------------------------------------------------------------------------
# Páginas
# --------------------------------------------------------------------------


def _falhas_do_agendamento() -> list:
    """Só o que a tarefa diária repete — e que, portanto, pode se resolver."""
    automaticas = {
        (projeto.slug, OPERACAO_DO_AGENDAMENTO.get(projeto.ambiente))
        for projeto in PROJETOS
    }
    return [
        falha for falha in banco.falhas_atuais()
        if (falha["projeto"], falha["operacao"]) in automaticas
    ]


def _problemas(totais: dict[str, dict[str, int]]) -> int:
    return totais["corrompido"]["quantidade"] + totais["ausente"]["quantidade"]


def _dias_desde(momento: str | None) -> int | None:
    if not momento:
        return None
    try:
        return (datetime.now() - datetime.fromisoformat(momento)).days
    except ValueError:
        return None


def _completo(projeto, resumo: dict) -> bool:
    """Completo é ter o último artefato de cada tipo que o projeto produz,
    não banco e código incondicionalmente: o projeto do VPS não tem código, e
    o do Wealthfolio não tem banco, só volume."""
    return all(resumo.get(tipo) for tipo in projeto.tipos)


@app.get("/")
def painel():
    resumos = banco.resumos_projetos(tuple(p.slug for p in PROJETOS))
    totais = banco.totais_por_situacao()
    execucoes = banco.listar_execucoes(limite=20)
    # O que está falhando *agora* — não o histórico. Fica no topo do painel
    # porque o código de saída da tarefa agendada não chega a lugar nenhum.
    falhas = _falhas_do_agendamento()
    dias_sem_execucao = _dias_desde(banco.momento_ultima_execucao())
    return render_template(
        "painel.html",
        projetos=PROJETOS,
        resumos=resumos,
        completos={p.slug: _completo(p, resumos[p.slug]) for p in PROJETOS},
        falhas=falhas,
        dias_sem_execucao=dias_sem_execucao,
        silencio=dias_sem_execucao is None or dias_sem_execucao >= DIAS_DE_SILENCIO_ATE_ALERTAR,
        total_artefatos=totais["valido"]["quantidade"],
        total_bytes=totais["valido"]["bytes"],
        problemas=_problemas(totais),
        espaco_livre=motor.espaco_livre(),
        raiz=raiz_backup(),
        em_andamento=[e for e in execucoes if e["situacao"] in ("fila", "rodando")],
    )


@app.get("/projetos")
def listar_projetos():
    return render_template(
        "projetos.html",
        projetos=PROJETOS,
        resumos=banco.resumos_projetos(tuple(p.slug for p in PROJETOS)),
    )


def _pagina_artefatos(**filtros):
    pagina = request.args.get("pagina", 1, type=int)
    if not 1 <= pagina <= (2**63 - 1) // 100:
        abort(404)
    linhas = banco.listar_artefatos(**filtros, limite=101, deslocamento=(pagina - 1) * 100)
    argumentos = {**request.args, **(request.view_args or {})}
    def endereco(numero):
        return url_for(request.endpoint, **{**argumentos, "pagina": numero})
    return dict(artefatos=linhas[:100], anterior=endereco(pagina - 1) if pagina > 1 else None,
                proxima=endereco(pagina + 1) if len(linhas) > 100 else None)


@app.get("/projeto/<slug>")
def projeto(slug: str):
    try:
        alvo = por_slug(slug)
    except KeyError:
        abort(404)
    contagens = banco.contagens_do_projeto(slug)
    # Uma aba por tipo que o projeto produz, mais a de qualquer tipo que tenha
    # artefato mesmo assim (nada no catálogo fica sem tela).
    abas = {t: r for t, r in ROTULOS.items() if t in alvo.tipos or t in contagens}
    tipo = request.args.get("tipo", alvo.tipos[0])
    if tipo not in abas:
        tipo = alvo.tipos[0]
    return render_template(
        "projeto.html",
        projeto=alvo,
        tipo=tipo,
        rotulos=abas,
        contagens={t: contagens.get(t, 0) for t in abas},
        **_pagina_artefatos(projeto=slug, tipo=tipo),
        resumo=banco.resumo_projeto(slug),
        sandbox=CONTAINER_SANDBOX,
    )


@app.get("/backups")
def backups():
    projeto_atual = request.args.get("projeto", "")
    tipo_atual = request.args.get("tipo", "")
    if projeto_atual and projeto_atual not in {p.slug for p in PROJETOS}:
        abort(404)
    if tipo_atual and tipo_atual not in ROTULOS:
        abort(404)

    return render_template(
        "backups.html",
        **_pagina_artefatos(projeto=projeto_atual or None, tipo=tipo_atual or None),
        projetos=PROJETOS,
        projeto_atual=projeto_atual,
        tipo_atual=tipo_atual,
        rotulos=ROTULOS,
    )


@app.get("/restaurar")
def restaurar_catalogo():
    # Dump de projeto que saiu de `PROJETOS` continua no catálogo, mas não tem
    # como ser restaurado por aqui (o ensaio precisa do projeto): não se lista.
    return render_template("restaurar_catalogo.html", **_pagina_artefatos(
        tipo="banco", situacao="valido", projetos=tuple(p.slug for p in PROJETOS),
    ))


@app.get("/integridade")
def integridade():
    artefatos = [a for a in banco.listar_artefatos(limite=500) if a["tipo"] in ROTULOS]
    # A tabela mostra os 500 mais recentes; os números contam o acervo inteiro.
    totais = banco.totais_por_situacao()
    return render_template(
        "integridade.html",
        artefatos=artefatos,
        inteiros=totais["valido"]["quantidade"],
        problemas=_problemas(totais),
    )


@app.get("/retencao")
def retencao():
    validos = banco.contagens_validas()
    contagens = {
        projeto_atual.slug: {tipo: validos.get((projeto_atual.slug, tipo), 0) for tipo in ROTULOS}
        for projeto_atual in PROJETOS
    }
    return render_template("retencao.html", projetos=PROJETOS, contagens=contagens)


@app.get("/configuracoes")
def configuracoes():
    return render_template(
        "configuracoes.html",
        raiz_backup=raiz_backup(),
        raiz_permitida=raiz_permitida(),
        raiz_projetos=RAIZ_PROJETOS,
        espaco_livre=motor.espaco_livre(),
        # Só leitura: quem escreve é `cli.py configurar-vps`.
        servidores=servidores_vps(),
    )


@app.get("/historico")
def historico():
    return render_template(
        "historico.html",
        execucoes=banco.listar_execucoes(limite=60),
        eventos=banco.listar_eventos(limite=80),
    )


# --------------------------------------------------------------------------
# Ações
# --------------------------------------------------------------------------


def _executar_em_thread(slug: str, execucao_id: int) -> None:
    alvo = por_slug(slug)

    def tarefa() -> None:
        try:
            motor.fazer_backup(alvo, execucao_id=execucao_id)
        except Exception:
            # fazer_backup já registrou a falha no catálogo e no histórico.
            pass

    threading.Thread(target=tarefa, daemon=True, name=f"backup-{slug}").start()


@app.post("/projeto/<slug>/backup")
def disparar_backup(slug: str):
    try:
        if por_slug(slug).ambiente != AMBIENTE_LOCAL:
            abort(400, "O projeto recebe backups pela sincronização do VPS.")
    except KeyError:
        abort(404)
    execucao_id = banco.enfileirar_execucao(slug, "backup")
    _executar_em_thread(slug, execucao_id)
    return redirect(url_for("projeto", slug=slug, execucao=execucao_id))


@app.post("/artefato/<int:artefato_id>/fixar")
def fixar(artefato_id: int):
    with travas.catalogo_exclusivo():
        artefato = banco.obter_artefato(artefato_id)
        if artefato is None:
            abort(404)
        banco.fixar_artefato(artefato_id, not artefato["fixado"])
    return redirect(url_for("projeto", slug=artefato["projeto"], tipo=artefato["tipo"]))


@app.get("/api/execucao/<int:execucao_id>")
def api_execucao(execucao_id: int):
    """Progresso real, gravado pelo motor a cada fase concluída."""
    execucao = banco.obter_execucao(execucao_id)
    if execucao is None:
        abort(404)
    return jsonify(dict(execucao))


# --------------------------------------------------------------------------
# Restauração
# --------------------------------------------------------------------------


def _projeto_restauravel(artefato):
    """O projeto do artefato, ou 404 se ele já saiu de `PROJETOS`."""
    try:
        return por_slug(artefato["projeto"])
    except KeyError:
        abort(404)


@app.get("/restaurar/<int:artefato_id>")
def tela_restaurar(artefato_id: int):
    artefato = banco.obter_artefato(artefato_id)
    if artefato is None:
        abort(404)
    if artefato["tipo"] != "banco":
        abort(400, "só dumps de banco são restauráveis por aqui")
    alvo = _projeto_restauravel(artefato)
    existe, _ = motor.estado_container(CONTAINER_SANDBOX)
    return render_template(
        "restaurar.html",
        artefato=artefato,
        projeto=alvo,
        sandbox=CONTAINER_SANDBOX,
        banco_destino=f"ensaio_{alvo.slug}",
        sandbox_disponivel=existe,
        erro=request.args.get("erro"),
    )


@app.post("/restaurar/<int:artefato_id>")
def executar_restauracao(artefato_id: int):
    artefato = banco.obter_artefato(artefato_id)
    if artefato is None:
        abort(404)
    alvo = _projeto_restauravel(artefato)
    destino = f"ensaio_{alvo.slug}"
    try:
        # O destino é fixo e descartável. A interface não oferece escolha de
        # contêiner, e `restaurar.py` aceita exclusivamente este nome.
        resultado = restauracao.restaurar(
            artefato_id,
            container_destino=CONTAINER_SANDBOX,
            banco_destino=destino,
            usuario_destino=USUARIO_SANDBOX,
            confirmacao=request.form.get("confirmacao", ""),
        )
    except restauracao.RestauracaoRecusada as erro:
        return redirect(url_for("tela_restaurar", artefato_id=artefato_id, erro=str(erro)))
    except Exception as erro:  # falha durante a restauração já ficou no histórico
        return redirect(url_for("tela_restaurar", artefato_id=artefato_id, erro=str(erro)))

    return render_template(
        "restaurado.html",
        resultado=resultado,
        projeto=alvo,
        sandbox=CONTAINER_SANDBOX,
        banco_destino=destino,
    )


if __name__ == "__main__":
    banco.criar_tabelas()
    os.makedirs(raiz_backup(), exist_ok=True)
    app.run(host="127.0.0.1", port=5401, debug=False)
