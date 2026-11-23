"""Camada 2: busca, verificação e catalogação de dumps e cópias de volume do VPS.

O BackupRestore não fala mais com a produção diretamente — não dispara
`pg_dump`, não consulta nem liga contêiner de projeto real. Fala só com o
agente restrito do servidor (`_manutencao/vps/backup-agent.sh`, instalado com
uma chave SSH dedicada travada por `command=`), que só sabe quatro verbos:
`listar`, `enviar`, `apagar`, `estado`.

O ciclo, por projeto, para cada dump que existe lá e ainda não está aqui:

1. buscar o arquivo (`enviar`);
2. conferir o SHA-256 contra o que `listar` informou;
3. reler no **sandbox** local com `pg_restore --file=/dev/null` — não no contêiner do
   projeto: a origem é outra máquina, o sandbox é o destino de leitura neutro
   que este projeto já usa para todo ensaio. A cópia de volume (`.tar.gz`, o
   SQLite do Wealthfolio) é relida aqui mesmo, por `motor.verificar_volume`;
4. registrar no catálogo, com o carimbo de tempo do **servidor**, não da hora
   do download — é o que faz a retenção continuar correta depois de um PC que
   ficou dias fora buscar vários de uma vez;
5. só então pedir a remoção lá (`apagar`) — o servidor decide sozinho se
   recusa por ser o mais recente; essa recusa é esperada, não é falha.

Nenhuma falha no passo 5 interrompe o ciclo: a retenção é higiene do servidor,
a busca é a proteção do dado, e deixar a primeira derrubar a segunda inverte a
prioridade. Um `apagar` que não responde vira aviso e o laço segue para o
próximo dump — o servidor reaplica a retenção no ciclo seguinte.

Um dump que reprova o SHA-256 ou a releitura não entra no catálogo e não tem
remoção pedida — regra 3 do projeto ("nunca apagar antes de ter o
substituto"), atravessando a rede.
"""

from __future__ import annotations

import datetime
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field

import banco
import motor
import travas
from configuracao import SERVIDOR_PRINCIPAL, alvo_vps, caminho_sob_raiz, servidores_vps
from projetos import AMBIENTE_VPS, CONTAINER_SANDBOX, PROJETOS, Projeto, projeto_descoberto

TEMPO_LIMITE_COMANDO = 60
TEMPO_LIMITE_ENVIO = 600

# NOTA SOBRE OS ALERTAS DO CODEQL NESTE MÓDULO
#
# O nome de arquivo dos dumps nasce da saída de um comando SSH (o agente no
# VPS), então o CodeQL o trata como entrada não confiável e abre alertas em
# todo ponto onde ele vira caminho ou volta para uma linha de comando:
# `py/path-injection` aqui e em `tests/test_vps.py` (10, severidade alta) e
# `py/command-line-injection` em `motor.py`, no `subprocess.run` (1, crítico).
#
# `_argumento` (abaixo) passa o nome por `shlex.quote` antes de ele entrar na
# linha do `ssh`. É a correção certa por si só — o `ssh` entrega a string a um
# shell remoto, e é o único ponto deste projeto onde texto de fora encosta em
# contexto de shell —, mas **não silencia o alerta**, e vale registrar por quê
# para ninguém tentar de novo:
#
# O CodeQL não sabe que o `ssh` roda um shell do outro lado. O que ele
# reclama é mais simples e anterior a isso: dado não confiável chegando a um
# `subprocess.run`, ponto. Um argumento controlado por terceiro pode virar
# *flag* do programa invocado (um nome começando com `-`), e para essa
# preocupação `shlex.quote` não é barreira — ele escapa metacaractere de
# shell, não injeção de argumento. Verificado empiricamente: o alerta foi
# reaberto de propósito depois do `shlex.quote` entrar, a análise rodou no
# commit com a correção, e ele continuou apontando `motor.py:88`.
#
# Então os 11 alertas seguem dispensados como falso positivo. O que sustenta
# a dispensa — conferido no servidor, não deduzido da documentação:
#
# 1. O `subprocess.run` de `motor._rodar` recebe **lista**, sem `shell=True`:
#    não há shell local interpretando nada.
# 2. A chave dedicada em `authorized_keys` do VPS está presa por
#    `command="/home/ubuntu/backup-agent.sh"`, com `no-pty`,
#    `no-port-forwarding`, `no-agent-forwarding` e `no-X11-forwarding`. A
#    string que este módulo monta nunca roda como comando remoto: o sshd
#    executa só o agente e deixa a intenção em `SSH_ORIGINAL_COMMAND`. O
#    agente a quebra com `read -r -a` (divisão em palavras, sem `eval` e sem
#    substituição), aceita quatro verbos e recusa o resto; o argumento passa
#    por `resolver_dump`, que faz a própria checagem com `realpath`.
#
# E, para os caminhos locais, mais duas:
#
# 3. `_PADRAO_LISTAGEM`, abaixo: o nome só é aceito se casar
#    `[a-z_]+_banco_\d{8}_\d{6}\.dump` ou, desde 02/10/2026,
#    `[a-z_]+_volume_\d{8}_\d{6}\.tar\.gz`. Não cabe barra, `..`, ponto fora
#    da extensão nem metacaractere de shell; uma linha fora do formato
#    levanta `FalhaDeSincronizacao` e nada é lido.
# 4. `configuracao.caminho_sob_raiz`, que resolve o caminho (seguindo links
#    simbólicos) e recusa qualquer destino fora da raiz de backup.
#
# Comentário `# codeql[...]` NÃO resolve: o code scanning do GitHub ignora
# supressão por comentário (só a CLI do CodeQL a honra) — testado neste
# repositório, o alerta continua. O caminho é dispensar os alertas na
# interface, como já foi feito para os de `configuracao.py`.
#
# O que invalidaria as dispensas restantes, e precisa disparar reavaliação:
# afrouxar `_PADRAO_LISTAGEM`, tirar o `command=` do `authorized_keys`, ou o
# agente passar a avaliar `SSH_ORIGINAL_COMMAND` em vez de só quebrá-lo em
# palavras.

# Espelha o formato que `backup-agent.sh verbo_listar` imprime: uma linha por
# arquivo, "<slug>/<arquivo> <bytes> <sha256-ou-sem-hash>". O tipo e a
# extensão andam juntos (`_EXTENSAO_DO_TIPO`); o par trocado é recusado em
# `listar_remoto`.
_PADRAO_LISTAGEM = re.compile(
    r"^(?P<slug>[a-z_]+)/(?P<arquivo>[a-z_]+_(?P<tipo>banco|volume)_"
    r"(?P<carimbo>\d{8}_\d{6})\.(?P<extensao>dump|tar\.gz))"
    r" (?P<bytes>\d+) (?P<sha256>[0-9a-f]{64}|sem-hash)$"
)
_EXTENSAO_DO_TIPO = {"banco": "dump", "volume": "tar.gz"}

# `listar` sozinho devolve só os dumps: é o que o BackupRestore anterior a
# 02/10/2026 entende, e ele recusa a sincronização inteira diante de uma linha
# desconhecida. Este pede também as cópias de volume. O agente anterior ignora
# o argumento e responde só os dumps, então a ordem de atualização dos dois
# lados não importa.
COMANDO_LISTAR = "listar tudo"


class FalhaDeSincronizacao(RuntimeError):
    """Erro previsto do ciclo de busca: mensagem já legível para o operador."""


@dataclass
class DumpRemoto:
    """Um arquivo da listagem do servidor: dump de banco ou cópia de volume."""

    slug_servidor: str
    arquivo: str
    caminho_remoto: str  # "<slug>/<arquivo>" — o que enviar/apagar esperam
    bytes: int
    sha256: str
    carimbo: str
    tipo: str = "banco"  # "banco" ou "volume": a pasta e a releitura dependem dele


@dataclass
class ResultadoSincronizacao:
    buscados: int = 0
    ja_existentes: int = 0
    reprovados: int = 0
    apagados: int = 0
    mantidos: int = 0
    avisos: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# O agente, por SSH
# --------------------------------------------------------------------------


def _argumento(caminho_remoto: str) -> str:
    """Escapa o argumento para o shell do outro lado do SSH.

    O `ssh` entrega a string ao shell remoto — é o único ponto deste projeto
    onde texto vindo de fora encosta num contexto de shell, e por isso o
    escape é feito aqui em vez de se confiar só nas barreiras de fora.

    Para todo nome legítimo isto é uma função identidade: `shlex.quote` só
    aspa quando aparece caractere fora de `[a-zA-Z0-9_@%+=:,./-]`, e o formato
    aceito por `_PADRAO_LISTAGEM` cabe inteiro nesse conjunto. Um nome
    malformado vira uma palavra literal e o agente recusa por verbo/argumento
    inválido — em vez de o shell remoto interpretar qualquer coisa.
    """
    return shlex.quote(caminho_remoto)


def _ssh(alvo: dict[str, str], comando: str, *, saida_arquivo: str | None = None,
         tempo_limite: int = TEMPO_LIMITE_COMANDO):
    """Um `ssh` que estoura o tempo vira `FalhaDeSincronizacao` como qualquer
    outra recusa do servidor. Sem isto, o `TimeoutExpired` sobe cru pelo laço
    de `sincronizar_projeto` e derruba o projeto inteiro — inclusive os dumps
    que ainda nem tinham sido buscados. Observado em produção: uma travada
    de rede no `apagar` de um dump velho custou a cópia local de três dias."""
    try:
        return motor._rodar(
            [
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                "-i", alvo["chave"], f"{alvo['usuario']}@{alvo['host']}", comando,
            ],
            saida_arquivo=saida_arquivo,
            tempo_limite=tempo_limite,
        )
    except subprocess.TimeoutExpired:
        raise FalhaDeSincronizacao(
            f"o servidor não respondeu a '{comando}' em {tempo_limite}s"
        ) from None


def _alvo_configurado(servidor: str) -> dict[str, str]:
    alvo = alvo_vps(servidor)
    if alvo is None:
        opcao = "" if servidor == SERVIDOR_PRINCIPAL else f" --servidor {servidor}"
        raise FalhaDeSincronizacao(
            f"servidor {servidor!r} não configurado — rode: "
            f"python cli.py configurar-vps <host>{opcao} --chave <caminho>"
        )
    return alvo


_PASTA_DA_LINHA = re.compile(r"^(?P<slug>[a-z_]+)/")


def listar_remoto(alvo: dict[str, str], slug_servidor: str | None = None) -> list[DumpRemoto]:
    """A listagem do agente, linha a linha, recusando o que foge do formato.

    Com `slug_servidor`, só as linhas daquela pasta do servidor interessam, e
    uma linha de OUTRA pasta, mesmo fora do formato, não derruba a
    sincronização deste projeto. Em 10/10/2026 um dump manual em
    `~/backups/manual/` derrubou os seis projetos do VPS1 de uma vez, porque
    cada um lia a listagem inteira e recusava a linha alheia. A linha sem pasta
    reconhecível continua derrubando todos: aí é o agente que não fala mais o
    contrato, e nada do que ele disser merece confiança."""
    processo = _ssh(alvo, COMANDO_LISTAR)
    if processo.returncode != 0:
        raise FalhaDeSincronizacao(f"listar falhou: {motor._erro(processo)}")

    dumps: list[DumpRemoto] = []
    for linha in processo.stdout.decode("utf-8", "replace").splitlines():
        linha = linha.strip()
        if not linha:
            continue
        pasta = _PASTA_DA_LINHA.match(linha)
        if slug_servidor is not None and pasta and pasta["slug"] != slug_servidor:
            continue
        m = _PADRAO_LISTAGEM.match(linha)
        if not m or _EXTENSAO_DO_TIPO[m["tipo"]] != m["extensao"]:
            raise FalhaDeSincronizacao(f"linha de 'listar' com formato inesperado: {linha!r}")
        dumps.append(DumpRemoto(
            slug_servidor=m["slug"],
            arquivo=m["arquivo"],
            caminho_remoto=f"{m['slug']}/{m['arquivo']}",
            bytes=int(m["bytes"]),
            sha256=m["sha256"],
            carimbo=m["carimbo"],
            tipo=m["tipo"],
        ))
    return dumps


@dataclass
class Descoberta:
    """O que os servidores mostram e o catálogo ainda não conhece."""

    novos: list[Projeto] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)
    falhas: list[str] = field(default_factory=list)


def descobrir_projetos(conhecidos: tuple[Projeto, ...] = PROJETOS) -> Descoberta:
    """Pergunta a cada servidor configurado quais pastas ele tem em `~/backups`
    e devolve as que nenhum projeto cobre ainda.

    Cópia de arquivos (`volume`: os sites e a configuração do servidor) vira
    projeto novo sozinha. Banco novo não: a restauração precisa de usuário,
    banco e contêiner, que só quem cadastra sabe — vira aviso. Servidor que não
    responde é falha da descoberta, e os projetos já conhecidos dele seguem
    tentando a sincronização normal (e falhando com a mensagem de lá)."""
    resultado = Descoberta()
    cobertos = {(p.servidor, p.slug_servidor) for p in conhecidos if p.ambiente == AMBIENTE_VPS}
    for servidor, alvo in servidores_vps().items():
        try:
            remotos = listar_remoto(alvo)
        except FalhaDeSincronizacao as erro:
            # No catálogo, para o resumo da execução agendada mostrar: um
            # servidor sem projeto conhecido não deixaria rastro nenhum.
            execucao_id = banco.abrir_execucao(f"servidor_{servidor}", "descoberta")
            banco.fechar_execucao(execucao_id, "falha", str(erro))
            resultado.falhas.append(f"servidor {servidor!r}: {erro}")
            continue
        tipos: dict[str, set[str]] = {}
        for dump in remotos:
            tipos.setdefault(dump.slug_servidor, set()).add(dump.tipo)
        for slug_remoto in sorted(tipos):
            if (servidor, slug_remoto) in cobertos:
                continue
            if "banco" in tipos[slug_remoto]:
                resultado.avisos.append(
                    f"banco novo '{slug_remoto}' no servidor {servidor!r}: "
                    "cadastre-o em PROJETOS_FIXOS (projetos.py) para entrar no backup"
                )
                continue
            resultado.novos.append(projeto_descoberto(slug_remoto, servidor))
    return resultado


def enviar_remoto(alvo: dict[str, str], dump: DumpRemoto, destino: str) -> None:
    processo = _ssh(alvo, f"enviar {_argumento(dump.caminho_remoto)}",
                     saida_arquivo=destino, tempo_limite=TEMPO_LIMITE_ENVIO)
    if processo.returncode != 0:
        raise FalhaDeSincronizacao(f"enviar {dump.caminho_remoto} falhou: {motor._erro(processo)}")


def _apagar_remoto(alvo: dict[str, str], dump: DumpRemoto) -> str:
    """Pede a remoção no servidor. Recusa por ser o mais recente é esperada
    — quem decide é o servidor, não este cliente.

    Nada aqui levanta: o dump já está verificado e catalogado deste lado, então
    falhar em limpar o servidor é aviso, nunca motivo para abandonar os dumps
    seguintes. Vale para recusa, erro de rede e estouro de tempo igualmente."""
    try:
        processo = _ssh(alvo, f"apagar {_argumento(dump.caminho_remoto)}")
    except FalhaDeSincronizacao as erro:
        return f"aviso:{erro}"
    if processo.returncode == 0:
        return "apagado"
    # "é o dump mais recente de X" ou "é a cópia de volume mais recente de X".
    if "mais recente de" in motor._erro(processo):
        return "mantido"
    return f"aviso:{motor._erro(processo)}"


# --------------------------------------------------------------------------
# Verificação (regra 2, do lado de cá): sandbox, não o contêiner do projeto
# --------------------------------------------------------------------------


def verificar_dump_no_sandbox(caminho: str) -> None:
    # `motor.estado_container` devolve (False, False) tanto para contêiner
    # ausente quanto para daemon que não responde — está no docstring dele, e
    # é correto para a interface. Aqui não: sem separar os dois casos, um
    # Docker ainda subindo é relatado como "sandbox não existe" e manda o
    # operador recriar um contêiner que está no lugar. Foi o que aconteceu em
    # 09/11/2026, numa rodada de recuperação: o mesmo sandbox dito inexistente
    # releu um dump com sucesso 18 segundos depois.
    if not motor.docker_disponivel() and not motor.esperar_docker():
        raise FalhaDeSincronizacao(
            f"o Docker não respondeu em {motor.SEGUNDOS_ESPERANDO_DOCKER}s — o daemon "
            "pode estar subindo. O sandbox não foi consultado; o dump continua no "
            "servidor para a próxima rodada."
        )
    existe, rodando = motor.estado_container(CONTAINER_SANDBOX)
    if not existe:
        raise FalhaDeSincronizacao(
            f"sandbox {CONTAINER_SANDBOX} não existe. Suba com: "
            "docker compose -f compose.yaml up -d"
        )
    if not rodando:
        motor._rodar(["docker", "start", CONTAINER_SANDBOX], tempo_limite=120)
    try:
        motor._reler_dump(CONTAINER_SANDBOX, caminho)
    except motor.FalhaDeBackup as erro:
        raise FalhaDeSincronizacao(str(erro)) from erro


def _criado_em_do_carimbo(carimbo: str) -> str:
    """O carimbo do servidor é UTC (`date -u` em `backup-db.sh`). Converte
    para hora local no mesmo formato que `banco.agora()` produz, para que a
    ordenação por `criado_em` continue comparável entre artefatos locais e
    de origem VPS."""
    utc = datetime.datetime.strptime(carimbo, "%Y%m%d_%H%M%S").replace(
        tzinfo=datetime.timezone.utc
    )
    local = utc.astimezone().replace(tzinfo=None)
    return local.isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Orquestração
# --------------------------------------------------------------------------


def sincronizar_projeto(projeto: Projeto, execucao_id: int | None = None) -> ResultadoSincronizacao:
    """Sincroniza o projeto sem concorrer com alterações do acervo."""
    if projeto.ambiente != AMBIENTE_VPS:
        return _sincronizar_exclusivo(projeto, execucao_id)
    try:
        with travas.catalogo_exclusivo():
            return _sincronizar_exclusivo(projeto, execucao_id)
    except Exception as erro:
        if execucao_id is not None:
            execucao = banco.obter_execucao(execucao_id)
            if execucao is not None and execucao["situacao"] == "fila":
                banco.fechar_execucao(execucao_id, "falha", str(erro))
        raise


def _sincronizar_exclusivo(projeto: Projeto, execucao_id: int | None = None) -> ResultadoSincronizacao:
    """O ciclo da Camada 2 para um projeto: busca o que falta, verifica,
    cataloga e só então pede a limpeza no servidor."""
    proprio = execucao_id is None
    if proprio:
        execucao_id = banco.abrir_execucao(projeto.slug, "sincronizacao")

    if projeto.ambiente != AMBIENTE_VPS:
        erro = f"{projeto.slug}: sincronização com o VPS só existe para projetos ambiente='vps'"
        banco.registrar_evento("sincronizacao.falha", erro, projeto=projeto.slug,
                               execucao_id=execucao_id, severidade="erro")
        banco.fechar_execucao(execucao_id, "falha", erro)
        raise FalhaDeSincronizacao(erro)

    resultado = ResultadoSincronizacao()
    try:
        alvo = _alvo_configurado(projeto.servidor)
        banco.marcar_fase(execucao_id, "Consultando o servidor", 5)
        remotos = listar_remoto(alvo, projeto.slug_servidor)

        confirmados: dict[str, set[str]] = {}
        total = len(remotos) or 1
        for indice, dump in enumerate(remotos):
            banco.marcar_fase(
                execucao_id, f"Processando {dump.arquivo}", int(5 + (indice / total) * 85)
            )

            if dump.sha256 == "sem-hash":
                resultado.reprovados += 1
                banco.registrar_evento(
                    "sincronizacao.reprovado",
                    f"{dump.arquivo}: servidor não tem SHA-256 para conferir — não buscado. "
                    "Dump feito à mão não tem o arquivo .sha256: use ~/backup-db.sh --forcar.",
                    projeto=projeto.slug, execucao_id=execucao_id, severidade="erro",
                )
                continue

            final = caminho_sob_raiz("projects", projeto.slug, dump.tipo, dump.arquivo)
            if os.path.exists(final):
                relativo = motor._relativo(final)
                registro = banco.artefato_regular_valido(projeto.slug, dump.tipo, relativo)
                try:
                    confirmado = (
                        registro is not None and not os.path.islink(final)
                        and os.path.isfile(final) and registro["sha256"] == dump.sha256
                        and registro["bytes"] == dump.bytes == os.path.getsize(final)
                        and motor.sha256_arquivo(final) == dump.sha256
                    )
                except OSError:
                    confirmado = False
                if not confirmado:
                    resultado.reprovados += 1
                    banco.registrar_evento(
                        "sincronizacao.reprovado",
                        f"{dump.arquivo}: cópia local não conferida no catálogo ou divergente; "
                        "nenhuma remoção remota foi solicitada. Verifique ou reconstrua o catálogo.",
                        projeto=projeto.slug, execucao_id=execucao_id, severidade="erro",
                    )
                    continue
                resultado.ja_existentes += 1
            elif not _buscar_e_catalogar(projeto, alvo, dump, execucao_id):
                resultado.reprovados += 1
                continue
            else:
                resultado.buscados += 1

            # Regra 3, seção 5.2: só chega aqui um dump já verificado — agora
            # ou num ciclo anterior. O servidor decide se apaga.
            confirmados.setdefault(dump.tipo, set()).add(motor._relativo(final))
            marca = _apagar_remoto(alvo, dump)
            if marca == "apagado":
                resultado.apagados += 1
            elif marca == "mantido":
                resultado.mantidos += 1
            else:
                mensagem = f"{dump.arquivo}: {marca[len('aviso:'):]}"
                resultado.avisos.append(mensagem)
                banco.registrar_evento("sincronizacao.aviso", mensagem, projeto=projeto.slug,
                                       execucao_id=execucao_id, severidade="aviso")

        # Regra 3, do lado de cá: a retenção local só roda depois do ciclo
        # inteiro, quando todo dump que entrou no catálogo já passou pelo
        # SHA-256 e pela releitura. Um reprovado suspende a limpeza — sem
        # substituto confiável não se apaga nada.
        #
        # Sem esta chamada o `retencao` de `projetos.py` não tinha efeito
        # nenhum para projeto de VPS: o acervo local crescia sem limite (86
        # dumps contra 14 em 04/10/2026), porque a única outra chamada de
        # `aplicar_retencao` está no backup por contêiner, que ambiente='vps'
        # nunca executa.
        if not resultado.reprovados:
            banco.marcar_fase(execucao_id, "Aplicando retenção", 95)
            for tipo, caminhos in confirmados.items():
                removidos = motor.aplicar_retencao(projeto, tipo, caminhos)
                if removidos:
                    banco.registrar_evento(
                        "retencao", f"{removidos} artefato(s) de {tipo} removido(s)",
                        projeto=projeto.slug, execucao_id=execucao_id,
                    )

        resumo = (
            f"{resultado.buscados} buscado(s), {resultado.ja_existentes} já existia(m), "
            f"{resultado.reprovados} reprovado(s), {resultado.apagados} apagado(s) do "
            f"servidor, {resultado.mantidos} mantido(s) (mais recente)"
        )
        if resultado.reprovados:
            erro = (
                f"Sincronização incompleta: {resultado.reprovados} dump(s) remoto(s) "
                "reprovado(s)."
            )
            banco.fechar_execucao(execucao_id, "falha", erro)
            banco.registrar_evento(
                "sincronizacao.falha",
                f"{erro} {resumo}",
                projeto=projeto.slug, execucao_id=execucao_id, severidade="erro",
            )
        else:
            banco.fechar_execucao(execucao_id, "sucesso")
            banco.registrar_evento(
                "sincronizacao.sucesso",
                resumo,
                projeto=projeto.slug, execucao_id=execucao_id,
            )
        return resultado
    except Exception as erro:
        banco.fechar_execucao(execucao_id, "falha", str(erro))
        banco.registrar_evento("sincronizacao.falha", str(erro), projeto=projeto.slug,
                               execucao_id=execucao_id, severidade="erro")
        raise


def _buscar_e_catalogar(
    projeto: Projeto, alvo: dict[str, str], dump: DumpRemoto, execucao_id: int | None
) -> bool:
    """Busca, confere e cataloga um dump. Devolve se deu certo; nunca deixa
    um `.tmp` para trás, dê certo ou não."""
    motor._pasta_temp()
    tmp = caminho_sob_raiz("temp", dump.arquivo + ".tmp")
    inicio = time.monotonic()
    try:
        enviar_remoto(alvo, dump, tmp)

        tamanho = os.path.getsize(tmp)
        if tamanho != dump.bytes:
            raise FalhaDeSincronizacao(f"{dump.arquivo}: tamanho recebido difere do informado pelo servidor")
        digest = motor.sha256_arquivo(tmp)
        if digest != dump.sha256:
            raise FalhaDeSincronizacao(
                f"SHA-256 não confere para {dump.arquivo}: "
                f"esperado {dump.sha256[:16]}…, recebido {digest[:16]}…"
            )
        if dump.tipo == "volume":
            # Não precisa do sandbox: é gzip e tar, relidos aqui mesmo.
            try:
                motor.verificar_volume(tmp)
            except motor.FalhaDeBackup as erro:
                raise FalhaDeSincronizacao(f"{dump.arquivo}: {erro}") from erro
        else:
            verificar_dump_no_sandbox(tmp)

        duracao = int((time.monotonic() - inicio) * 1000)
        criado_em = _criado_em_do_carimbo(dump.carimbo)
        final = caminho_sob_raiz("projects", projeto.slug, dump.tipo, dump.arquivo)
        motor._pasta_destino(projeto, dump.tipo)
        motor._promover(
            tmp, final,
            {
                "projeto": projeto.slug,
                "tipo": dump.tipo,
                "arquivo": dump.arquivo,
                "criado_em": criado_em,
                "bytes": tamanho,
                "sha256": digest,
                "duracao_ms": duracao,
                "origem": {"servidor": alvo["host"], "arquivo_remoto": dump.caminho_remoto},
            },
        )
        banco.registrar_artefato(
            projeto=projeto.slug, tipo=dump.tipo,
            caminho_relativo=motor._relativo(final),
            bytes_=tamanho, sha256=digest, duracao_ms=duracao,
            execucao_id=execucao_id, criado_em=criado_em,
        )
        return True
    except FalhaDeSincronizacao as erro:
        banco.registrar_evento("sincronizacao.reprovado", str(erro), projeto=projeto.slug,
                               execucao_id=execucao_id, severidade="erro")
        return False
    finally:
        # Sobra de tentativa falha (ou o `.tmp` já promovido, que simplesmente
        # não existe mais neste caminho) não fica ocupando espaço.
        if os.path.exists(tmp):
            os.remove(tmp)
