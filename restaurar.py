"""Restauração — a única operação destrutiva do sistema.

Três travas, nesta ordem, antes de qualquer escrita:

- **Destino permitido.** `backuprestore-sandbox` é o único contêiner aceito.
  Não existe flag que libere outro nome: o erro caro não é escolher o arquivo
  errado, é acertar o arquivo e errar o destino. Restaurar sobre qualquer outro
  contêiner é trabalho manual, consciente, com o procedimento do RESTAURAR.md.
- **Confirmação digitada (regra 6).** O nome do banco de destino, digitado à
  mão. Sem "tem certeza? [Sim]" — a fricção é o recurso de segurança.
- **Dump de segurança (regra 5).** Antes de tocar no destino, dump do estado
  atual, verificado como qualquer outro artefato. Sem opção de pular.

O dump é aplicado e conferido num banco temporário antes da troca de nomes no sandbox.
"""

from __future__ import annotations

import datetime
import json
import os
import time
import uuid

import banco
import motor
import travas
from configuracao import caminho_sob_raiz
from projetos import CONTAINER_SANDBOX, Projeto


class RestauracaoRecusada(RuntimeError):
    """Uma das travas barrou a operação. Nada foi escrito."""


class OrigemIndisponivel(RuntimeError):
    """Não dá para ler a origem agora — e isso não diz nada sobre o artefato.

    A comparação do ensaio é a segunda pergunta ("bate com a origem?"); a
    primeira ("este dump restaura?") já foi respondida quando isto acontece.
    Separar as duas evita que uma stack parada pareça um artefato ruim.
    """


def _literal_sql(valor: str) -> str:
    """Representa texto como literal PostgreSQL sem permitir injeção."""
    if "\x00" in valor:
        raise RestauracaoRecusada("nome de banco contém caractere nulo")
    return "'" + valor.replace("'", "''") + "'"


def _identificador_sql(valor: str) -> str:
    """Representa banco/identificador PostgreSQL preservando nomes válidos."""
    if not valor or "\x00" in valor or len(valor.encode("utf-8")) > 63:
        raise RestauracaoRecusada("nome de banco vazio ou inválido")
    return '"' + valor.replace('"', '""') + '"'


def _psql(container: str, usuario: str, base: str, sql: str) -> str:
    processo = motor._rodar(
        ["docker", "exec", container, "psql", "-U", usuario, "-d", base, "-tAc", sql]
    )
    if processo.returncode != 0:
        raise RuntimeError(f"psql falhou: {motor._erro(processo)}")
    return processo.stdout.decode("utf-8", "replace").strip()


def banco_existe(container: str, usuario: str, nome: str) -> bool:
    saida = _psql(container, usuario, "postgres",
                  f"SELECT 1 FROM pg_database WHERE datname = {_literal_sql(nome)}")
    return saida == "1"


def resumo_banco(container: str, usuario: str, nome: str) -> dict[str, int]:
    """Contagem de linhas por tabela — é assim que se prova que a restauração
    trouxe os dados, e não só criou o esquema.

    Contagem exata (`count(*)` por tabela, numa só consulta): `n_live_tup` é
    estimativa do coletor de estatísticas e diverge em tabela grande ou com
    muita escrita recente, o que faria um dump íntegro "não conferir"."""
    sql = """
        SELECT coalesce(json_object_agg(nome, quantidade), '{}'::json) FROM (
            SELECT CASE WHEN schemaname = 'public' THEN format('%I', relname)
                        ELSE format('%I.%I', schemaname, relname) END AS nome,
                   ((xpath('/row/c/text()', query_to_xml(
                       format('select count(*) as c from %I.%I', schemaname, relname),
                       false, true, '')))[1])::text::bigint AS quantidade
            FROM pg_stat_user_tables
        ) AS tabelas
    """
    return json.loads(_psql(container, usuario, nome, sql))


def descartar_banco(container: str, usuario: str, nome: str) -> None:
    """Remove do sandbox o banco restaurado por um ensaio.

    O ensaio já respondeu o que tinha de responder; deixar a cópia de produção
    no volume do sandbox só a guardaria em claro num segundo lugar. Mesmas
    travas da restauração: só o sandbox, certificado pelo rótulo do Compose, e
    só nomes `ensaio_*`, para que nunca apague outro banco.
    """
    if container != CONTAINER_SANDBOX:
        raise RestauracaoRecusada(f"descarte recusado: somente {CONTAINER_SANDBOX!r}")
    if not nome.startswith("ensaio_"):
        raise RestauracaoRecusada(f"descarte recusado: {nome!r} não é um banco de ensaio")
    projeto_compose = motor.projeto_compose_do_container(container)
    if projeto_compose != PROJETO_COMPOSE_SANDBOX:
        raise RestauracaoRecusada(
            f"{container!r} não foi certificado como sandbox (projeto Compose {projeto_compose!r})."
        )
    _psql(container, usuario, "postgres",
          f"DROP DATABASE IF EXISTS {_identificador_sql(nome)} WITH (FORCE)")
    banco.registrar_evento("restauracao.descarte", f"{container}/{nome} descartado após o ensaio")


def _dump_de_seguranca(
    container: str, usuario: str, base: str, slug_projeto: str, execucao_id: int | None
) -> str | None:
    """Regra 5. Devolve o caminho, ou None se não havia o que preservar."""
    if not banco_existe(container, usuario, base):
        return None

    pasta = caminho_sob_raiz("projects", slug_projeto, "pre_restauracao")
    os.makedirs(pasta, exist_ok=True)
    pasta = caminho_sob_raiz("projects", slug_projeto, "pre_restauracao")
    carimbo = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    nome = f"{slug_projeto}_seguranca_{carimbo}_{uuid.uuid4().hex}.dump"
    motor._pasta_temp()
    tmp = caminho_sob_raiz("temp", nome + ".tmp")
    final = caminho_sob_raiz("projects", slug_projeto, "pre_restauracao", nome)

    inicio = time.monotonic()
    try:
        processo = motor._rodar(
            ["docker", "exec", container, "pg_dump", "--format=custom",
             "--no-owner", "--no-acl", "-U", usuario, "-d", base],
            saida_arquivo=tmp,
        )
        if processo.returncode:
            raise RestauracaoRecusada(f"dump de segurança falhou: {motor._erro(processo)}")
        try:
            motor._reler_dump(container, tmp)
        except motor.FalhaDeBackup as erro:
            raise RestauracaoRecusada(f"dump de segurança inválido: {erro}") from erro
        digest = motor.sha256_arquivo(tmp)
        tamanho = os.path.getsize(tmp)
        os.replace(tmp, final)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    banco.registrar_artefato(
        projeto=slug_projeto, tipo="banco", caminho_relativo=motor._relativo(final),
        bytes_=tamanho, sha256=digest, duracao_ms=int((time.monotonic() - inicio) * 1000),
        execucao_id=execucao_id, finalidade="pre_restauracao",
    )
    return final


PROJETO_COMPOSE_SANDBOX = "backuprestore-sandbox"


def restaurar(
    artefato_id: int,
    *,
    container_destino: str,
    banco_destino: str,
    usuario_destino: str,
    confirmacao: str,
) -> dict:
    """Restaura um dump do catálogo exclusivamente no sandbox descartável."""

    # Trava 1 — allowlist exata. Antes de tudo, inclusive de ler o artefato ou
    # falar com o Docker. Bloquear somente os nomes conhecidos deixaria passar
    # um contêiner real novo, renomeado ou informado por engano.
    if container_destino != CONTAINER_SANDBOX:
        raise RestauracaoRecusada(
            f"destino recusado: somente {CONTAINER_SANDBOX!r} é aceito para "
            "restauração automática. Para outro destino, siga o RESTAURAR.md à mão."
        )

    # Trava 2 — confirmação digitada.
    if confirmacao.strip() != banco_destino:
        raise RestauracaoRecusada(
            f"confirmação não confere: digite exatamente {banco_destino!r}"
        )

    if (not banco_destino or len(banco_destino.encode("utf-8")) > 63
            or any(c in banco_destino for c in ("\x00", "="))
            or banco_destino.startswith(("postgresql://", "postgres://"))
            or banco_destino in {"postgres", "template0", "template1"}):
        raise RestauracaoRecusada("nome de banco inválido ou reservado para administração")

    with travas.catalogo_exclusivo():
        return _restaurar_exclusivo(artefato_id, container_destino, banco_destino, usuario_destino)


def _restaurar_exclusivo(artefato_id: int, container_destino: str, banco_destino: str,
                         usuario_destino: str) -> dict:

    artefato = banco.obter_artefato(artefato_id)
    if artefato is None:
        raise RestauracaoRecusada(f"artefato {artefato_id} não existe no catálogo")
    if artefato["tipo"] != "banco":
        raise RestauracaoRecusada(f"artefato {artefato_id} é do tipo {artefato['tipo']}")

    try:
        origem = motor.caminho_artefato(artefato["caminho_relativo"])
    except motor.FalhaDeBackup as erro:
        banco.marcar_situacao_artefato(artefato_id, "corrompido")
        raise RestauracaoRecusada("artefato tem caminho inseguro no catálogo") from erro
    if not os.path.exists(origem):
        banco.marcar_situacao_artefato(artefato_id, "ausente")
        raise RestauracaoRecusada(f"arquivo não encontrado: {origem}")

    # Reconferir o hash agora, não confiar no que o catálogo diz que era.
    if motor.sha256_arquivo(origem) != artefato["sha256"]:
        banco.marcar_situacao_artefato(artefato_id, "corrompido")
        raise RestauracaoRecusada(
            "SHA-256 não confere com o catálogo — artefato marcado como corrompido"
        )

    # Trava 3 — identidade. O nome de um contêiner não prova o que ele é: outro
    # contêiner pode ter sido criado com o mesmo nome. O Compose do sandbox é o
    # único que tem este rótulo, e ele é conferido antes de qualquer escrita.
    projeto_compose = motor.projeto_compose_do_container(container_destino)
    if projeto_compose != PROJETO_COMPOSE_SANDBOX:
        raise RestauracaoRecusada(
            f"{container_destino!r} não foi certificado como sandbox: esperado o projeto "
            f"Compose {PROJETO_COMPOSE_SANDBOX!r}, encontrado {projeto_compose!r}."
        )

    execucao_id = banco.abrir_execucao(artefato["projeto"], "restauracao")
    try:
        banco.marcar_fase(execucao_id, "Dump de segurança do destino", 15)
        seguranca = _dump_de_seguranca(
            container_destino, usuario_destino, banco_destino,
            artefato["projeto"], execucao_id,
        )
        banco.registrar_evento(
            "restauracao.seguranca",
            f"dump de segurança: {os.path.basename(seguranca)}" if seguranca
            else "destino não existia; nada a preservar",
            projeto=artefato["projeto"], execucao_id=execucao_id,
        )

        banco.marcar_fase(execucao_id, "Preparando banco temporário", 40)
        novo = "br_novo_" + uuid.uuid4().hex
        anterior = "br_anterior_" + uuid.uuid4().hex

        def administrar(sql: str) -> None:
            _psql(container_destino, usuario_destino, "postgres", sql)

        administrar(f"CREATE DATABASE {_identificador_sql(novo)}")
        try:
            banco.marcar_fase(execucao_id, "Aplicando pg_restore", 65)
            processo = motor._rodar(
                ["docker", "exec", "-i", container_destino, "pg_restore",
                 "--no-owner", "--no-acl", "--exit-on-error", "-U", usuario_destino, "-d", novo],
                entrada_arquivo=origem,
            )
            if processo.returncode:
                raise RuntimeError(f"pg_restore falhou: {motor._erro(processo)}")
            banco.marcar_fase(execucao_id, "Conferindo destino", 90)
            conteudo = resumo_banco(container_destino, usuario_destino, novo)
            destino = _identificador_sql(banco_destino)
            troca = []
            if seguranca:
                administrar("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            f"WHERE datname = {_literal_sql(banco_destino)}")
                troca.append(f"ALTER DATABASE {destino} RENAME TO {_identificador_sql(anterior)}")
            troca.append(f"ALTER DATABASE {_identificador_sql(novo)} RENAME TO {destino}")
            # Um único comando psql executa as renomeações na mesma transação.
            administrar("; ".join(troca))
        except Exception:
            administrar(f"DROP DATABASE IF EXISTS {_identificador_sql(novo)} WITH (FORCE)")
            raise
        if seguranca:
            try:
                administrar(f"DROP DATABASE {_identificador_sql(anterior)}")
            except RuntimeError as erro:
                banco.registrar_evento("restauracao.aviso", f"Banco anterior {anterior} mantido: {erro}",
                                       projeto=artefato["projeto"], execucao_id=execucao_id, severidade="aviso")

        banco.fechar_execucao(execucao_id, "sucesso")
        banco.registrar_evento(
            "restauracao.sucesso",
            f"{artefato['caminho_relativo']} restaurado em "
            f"{container_destino}/{banco_destino}: {len(conteudo)} tabela(s) com dados",
            projeto=artefato["projeto"], execucao_id=execucao_id,
        )
        return {
            "artefato": dict(artefato),
            "dump_de_seguranca": seguranca,
            "destino": f"{container_destino}/{banco_destino}",
            "tabelas": conteudo,
        }

    except Exception as erro:
        banco.fechar_execucao(execucao_id, "falha", str(erro))
        banco.registrar_evento("restauracao.falha", str(erro),
                               projeto=artefato["projeto"], execucao_id=execucao_id,
                               severidade="erro")
        raise


def comparar_com_origem(projeto: Projeto, container_destino: str, usuario_destino: str,
                        banco_destino: str) -> dict:
    if projeto.ambiente != "local":
        return _comparar_com_origem_exclusivo(projeto, container_destino, usuario_destino, banco_destino)
    with travas.catalogo_exclusivo(), travas.container_exclusivo(projeto.container):
        return _comparar_com_origem_exclusivo(projeto, container_destino, usuario_destino, banco_destino)


def _comparar_com_origem_exclusivo(projeto: Projeto, container_destino: str, usuario_destino: str,
                                   banco_destino: str) -> dict:
    """O ensaio: as mesmas tabelas, com as mesmas contagens, dos dois lados."""
    if projeto.ambiente != "local":
        # `projeto.container` é só um nome — para um projeto "vps" ele colide
        # de propósito com o contêiner local do mesmo nome (ver projetos.py).
        # Ler a "origem" por aqui compararia com o banco local errado. A
        # origem VPS deliberadamente não oferece um caminho de leitura SQL.
        raise RuntimeError(
            f"{projeto.slug}: comparação com a origem via contêiner local não vale "
            f"para ambiente={projeto.ambiente!r} — o nome do contêiner colide com o "
            "do projeto local"
        )
    existe, rodando = motor.estado_container(projeto.container)
    if not existe:
        raise OrigemIndisponivel(
            f"contêiner de origem {projeto.container} não existe — suba a stack do "
            f"projeto para comparar"
        )
    try:
        if not rodando:
            iniciado = motor._rodar(["docker", "start", projeto.container], tempo_limite=120)
            if iniciado.returncode != 0:
                raise OrigemIndisponivel(f"não foi possível iniciar {projeto.container}: {motor._erro(iniciado)}")
            motor._esperar_postgres(projeto)
        origem = resumo_banco(projeto.container, projeto.usuario, projeto.banco)
    finally:
        if not rodando:
            parado = motor._rodar(["docker", "stop", projeto.container], tempo_limite=120)
            if parado.returncode != 0:
                raise RuntimeError(f"não foi possível restaurar o estado original de {projeto.container}: {motor._erro(parado)}")

    destino = resumo_banco(container_destino, usuario_destino, banco_destino)
    tabelas = sorted(set(origem) | set(destino))
    divergencias = {
        tabela: (origem.get(tabela), destino.get(tabela))
        for tabela in tabelas
        if origem.get(tabela) != destino.get(tabela)
    }
    return {
        "tabelas_origem": len(origem),
        "tabelas_destino": len(destino),
        "linhas_origem": sum(origem.values()),
        "linhas_destino": sum(destino.values()),
        "divergencias": divergencias,
        # O dump é uma fotografia. Em sistemas ativos, a origem pode mudar
        # entre a captura e o ensaio; divergência contemporânea é diagnóstico,
        # não prova de falha do artefato que acabou de restaurar.
        "confere": not divergencias,
        "restauracao_valida": bool(destino),
    }
