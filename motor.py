"""O núcleo: produz os dois artefatos (banco, código) e não confia em nenhum
deles sem reler. Um terceiro artefato, `config` (zip de `.env`/`.certs`/
`.secrets`), não faz parte do escopo: segredos exigem proteção independente, e
um backup deste sistema não reconstrói sozinho um projeto do zero. Não
reintroduza esse artefato sem decisão explícita do mantenedor.

As sete regras que este módulo implementa, e por que cada uma existe:

1. Escrita atômica — tudo nasce em `temp/` e só vira nome final por `os.replace`,
   que é atômico no mesmo volume. Um dump interrompido no meio nunca pode deixar
   um arquivo truncado com cara de dump bom.
2. Verificar antes de confiar — código de saída zero não prova nada. Todo
   artefato é lido de volta (`pg_restore --file=/dev/null`, SHA-256 dos membros do ZIP, e a cópia de
   volume do VPS por inteiro, em `verificar_volume`) antes de ser aceito.
3. Nunca apagar antes de ter o substituto — a retenção roda depois de tudo
   verificado, e nunca remove o último artefato válido de um tipo.
4. Devolver o contêiner ao estado em que estava — em `finally`, inclusive quando
   o dump falha. O backup noturno não pode deixar quatro Postgres ligados, nem
   derrubar um que estava em uso.
7. SHA-256 gravado no catálogo e no manifesto, reconferível por `verificar()`.

As regras 5 e 6 (dump de segurança e confirmação digitada) são da restauração e
vivem em `restaurar.py`.

Sobre versões: `pg_dump` e `pg_restore` rodam dentro do contêiner do próprio
projeto, então a versão da ferramenta é sempre a do servidor. O host não precisa
ter PostgreSQL instalado — e não tem. A exceção é `verificar()`, que confere o
acervo já gravado e empresta o `pg_restore` do sandbox: o contêiner do projeto
pode estar parado, e para projeto de origem VPS ele nem existe neste host.
"""

from __future__ import annotations

import datetime
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import threading
import time
import uuid
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

import banco
import travas
from configuracao import (
    ConfiguracaoInvalida,
    caminho_catalogo,
    caminho_sob_raiz,
    raiz_backup,
)
from projetos import CONTAINER_SANDBOX, Projeto

TEMPO_LIMITE_PADRAO = 3600  # dumps grandes; o maior hoje leva ~1 min

# `verificar` passa quase todo o tempo esperando `docker exec` subir (~0,2 s
# por dump, contra milissegundos de hash). Quatro releituras simultâneas no
# sandbox dividem esse tempo sem disputar disco nem CPU de forma relevante.
TRABALHADORES_VERIFICACAO = 4


class FalhaDeBackup(RuntimeError):
    """Erro previsto do fluxo: mensagem já legível para o operador."""


class ReleituraIndisponivel(FalhaDeBackup):
    """A ferramenta não conseguiu julgar o arquivo."""


@dataclass
class Resultado:
    tipo: str
    caminho: str
    bytes: int
    sha256: str
    duracao_ms: int


# --------------------------------------------------------------------------
# Infraestrutura
# --------------------------------------------------------------------------


def _rodar(
    comando: list[str],
    *,
    entrada_arquivo: str | None = None,
    saida_arquivo: str | None = None,
    tempo_limite: int = TEMPO_LIMITE_PADRAO,
) -> subprocess.CompletedProcess:
    """Ponto único de execução externa — o lugar para olhar quando algo do
    Docker ou do Git se comportar diferente do esperado."""
    entrada = open(entrada_arquivo, "rb") if entrada_arquivo else None
    saida = open(saida_arquivo, "wb") if saida_arquivo else subprocess.PIPE
    try:
        return subprocess.run(
            comando,
            stdin=entrada,
            stdout=saida,
            stderr=subprocess.PIPE,
            timeout=tempo_limite,
            check=False,
        )
    finally:
        if entrada:
            entrada.close()
        if saida is not subprocess.PIPE:
            saida.close()


def _erro(processo: subprocess.CompletedProcess) -> str:
    bruto = processo.stderr or b""
    texto = bruto.decode("utf-8", errors="replace").strip() if isinstance(bruto, bytes) else str(bruto)
    return texto.splitlines()[-1] if texto else f"código de saída {processo.returncode}"


def estado_container(nome: str) -> tuple[bool, bool]:
    """(existe, está rodando). Sem Docker, nada existe: a tela explica, não quebra."""
    try:
        processo = _rodar(["docker", "inspect", "-f", "{{.State.Running}}", nome], tempo_limite=30)
    except (OSError, subprocess.TimeoutExpired):
        return (False, False)
    if processo.returncode != 0:
        return (False, False)
    return (True, processo.stdout.decode().strip() == "true")


def docker_disponivel() -> bool:
    """Se o daemon responde agora. A interface mostra isto em vez de afirmar."""
    try:
        return _rodar(["docker", "version", "--format", "{{.Server.Version}}"],
                      tempo_limite=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


SEGUNDOS_ESPERANDO_DOCKER = 90


def esperar_docker(segundos: int = SEGUNDOS_ESPERANDO_DOCKER) -> bool:
    """Se o daemon respondeu, esperando até `segundos` por ele.

    Existe pela rodada de recuperação: quando a corrida das 03:30 é perdida
    porque o host estava dormindo ou desligado, o `StartWhenAvailable` da
    tarefa a executa no instante em que a máquina volta — e aí o daemon ainda
    não atende, seja porque o Docker Desktop está subindo, seja porque o
    backend WSL ainda não voltou do sono. Sem esperar, o agendamento chega
    primeiro e `estado_container` responde como se nada existisse.

    O contêiner não precisa ter caído para isso acontecer: em 09/11/2026 o
    sandbox estava no ar havia horas, e o `docker inspect` só estourou os 30 s
    de limite.

    Conta tempo de parede, e não tentativas como `_esperar_postgres`, porque
    aqui cada sondagem pode consumir o próprio limite de 5 s: 40 tentativas
    valeriam de 40 s a mais de 3 min, e o teto precisa ser previsível.
    """
    limite = time.monotonic() + segundos
    while True:
        if docker_disponivel():
            return True
        if time.monotonic() >= limite:
            return False
        time.sleep(2)


def projeto_compose_do_container(nome: str) -> str | None:
    """Projeto Compose que criou o contêiner; None se ele não existir ou não tiver rótulo."""
    formato = '{{index .Config.Labels "com.docker.compose.project"}}'
    try:
        processo = _rodar(["docker", "inspect", "-f", formato, nome], tempo_limite=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if processo.returncode != 0:
        return None
    return processo.stdout.decode().strip() or None


def _esperar_postgres(projeto: Projeto, tentativas: int = 40) -> None:
    for _ in range(tentativas):
        processo = _rodar(
            ["docker", "exec", projeto.container, "pg_isready", "-U", projeto.usuario, "-d", projeto.banco],
            tempo_limite=30,
        )
        if processo.returncode == 0:
            return
        time.sleep(1)
    raise FalhaDeBackup(f"{projeto.container}: PostgreSQL não ficou pronto a tempo")


def sha256_arquivo(caminho: str) -> str:
    digest = hashlib.sha256()
    with open(caminho, "rb") as arquivo:
        for bloco in iter(lambda: arquivo.read(1024 * 1024), b""):
            digest.update(bloco)
    return digest.hexdigest()


def _carimbo() -> str:
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


def _pasta_temp() -> str:
    # No mesmo volume do destino final: é o que torna o rename atômico.
    caminho = caminho_sob_raiz("temp")
    os.makedirs(caminho, exist_ok=True)
    return caminho_sob_raiz("temp")


def _pasta_destino(projeto: Projeto, tipo: str) -> str:
    caminho = caminho_sob_raiz("projects", projeto.slug, tipo)
    os.makedirs(caminho, exist_ok=True)
    return caminho_sob_raiz("projects", projeto.slug, tipo)


def _relativo(caminho_absoluto: str) -> str:
    return os.path.relpath(caminho_absoluto, raiz_backup()).replace("\\", "/")


def caminho_artefato(caminho_relativo: str) -> str:
    """Resolve uma referência do catálogo sem permitir sair da raiz de backup."""
    try:
        return caminho_catalogo(caminho_relativo)
    except ConfiguracaoInvalida as erro:
        raise FalhaDeBackup(f"caminho inseguro no catálogo: {erro}") from erro


# --------------------------------------------------------------------------
# Produção dos artefatos (regra 1: tudo nasce em temp/)
# --------------------------------------------------------------------------


def _gerar_dump(projeto: Projeto, destino_tmp: str) -> None:
    processo = _rodar(
        [
            "docker", "exec", projeto.container,
            "pg_dump", "--format=custom", "--no-owner", "--no-acl",
            "-U", projeto.usuario, "-d", projeto.banco,
        ],
        saida_arquivo=destino_tmp,
    )
    if processo.returncode != 0:
        raise FalhaDeBackup(f"pg_dump falhou: {_erro(processo)}")


def _inventario_codigo(projeto: Projeto) -> list[str]:
    """Arquivos rastreados e não ignorados, usando a própria semântica do Git."""
    if not projeto.e_repo_git:
        raise FalhaDeBackup(f"{projeto.caminho} não é um repositório Git")
    processo = _rodar(
        ["git", "-C", projeto.caminho, "ls-files", "-co", "--exclude-standard", "-z"],
        tempo_limite=600,
    )
    if processo.returncode != 0:
        raise FalhaDeBackup(f"não foi possível ler o inventário Git: {_erro(processo)}")

    ignorados = _rodar(["git", "-C", projeto.caminho, "ls-files", "-ci", "--exclude-standard", "-z"])
    if ignorados.returncode:
        raise FalhaDeBackup(f"não foi possível conferir as exclusões do Git: {_erro(ignorados)}")
    excluidos = set(ignorados.stdout.split(b"\0"))
    inventario: list[str] = []
    for bruto in processo.stdout.split(b"\0"):
        if not bruto or bruto in excluidos:
            continue
        relativo = os.fsdecode(bruto).replace("\\", "/")
        if not relativo or relativo.startswith("/") or ".." in PurePosixPath(relativo).parts:
            raise FalhaDeBackup(f"caminho inválido no inventário Git: {relativo!r}")
        partes = PurePosixPath(relativo.casefold()).parts
        nome = partes[-1]
        if (".secrets" in partes or ".certs" in partes or nome == ".env"
                or (nome.startswith(".env.") and not nome.endswith((".example", ".sample", ".template")))
                or nome.endswith((".pfx", ".p12", ".key"))):
            continue
        if relativo.casefold() == "backuprestore-manifest.json":
            raise FalhaDeBackup("nome reservado ao manifesto interno do ZIP")
        inventario.append(relativo)
    if not inventario:
        raise FalhaDeBackup("nenhum arquivo elegível foi encontrado pelo Git")
    return inventario


def _gerar_zip_codigo(projeto: Projeto, destino_tmp: str) -> dict[str, object]:
    caminhos = _inventario_codigo(projeto)
    inventario = []
    estado = _estado_git(projeto)
    raiz = os.path.realpath(projeto.caminho)
    with zipfile.ZipFile(destino_tmp, "w", zipfile.ZIP_DEFLATED) as pacote:
        for relativo in caminhos:
            origem = os.path.join(raiz, relativo)
            if os.path.normcase(os.path.realpath(origem)) != os.path.normcase(os.path.abspath(origem)):
                raise FalhaDeBackup(f"link no caminho do arquivo de código: {relativo}")
            info = zipfile.ZipInfo.from_file(origem, relativo)
            info.compress_type = zipfile.ZIP_DEFLATED
            digest = hashlib.sha256()
            with open(origem, "rb") as fonte, pacote.open(info, "w") as destino:
                antes = os.fstat(fonte.fileno())
                while bloco := fonte.read(1024 * 1024):
                    destino.write(bloco)
                    digest.update(bloco)
                depois = os.stat(origem)
                if (not os.path.samestat(antes, depois) or antes.st_size != info.file_size
                        or antes.st_size != depois.st_size or antes.st_mtime_ns != depois.st_mtime_ns):
                    raise FalhaDeBackup(f"arquivo mudou durante o empacotamento: {relativo}")
            inventario.append({"caminho": relativo, "bytes": info.file_size, "sha256": digest.hexdigest()})
        pacote.writestr(
            "backuprestore-manifest.json",
            json.dumps({"versao": 1, "projeto": projeto.slug, "tipo": "codigo",
                        "git": estado, "arquivos": inventario}, ensure_ascii=False, indent=2),
        )
    return {"git": estado, "arquivos": inventario}


def _estado_git(projeto: Projeto) -> dict:
    """Registra o commit e a presença de trabalho local no momento da cópia."""
    processo = _rodar(["git", "-C", projeto.caminho, "status", "--porcelain"], tempo_limite=120)
    linhas = [linha for linha in processo.stdout.decode("utf-8", "replace").splitlines() if linha.strip()]
    cabeca = _rodar(["git", "-C", projeto.caminho, "rev-parse", "HEAD"], tempo_limite=60)
    return {
        "head": cabeca.stdout.decode().strip() if cabeca.returncode == 0 else None,
        "arquivos_nao_commitados": len(linhas),
        "arvore_suja": bool(linhas),
    }


# --------------------------------------------------------------------------
# Verificação (regra 2: reler antes de aceitar)
# --------------------------------------------------------------------------


def _reler_dump(container: str, caminho: str) -> None:
    """A releitura em si, dado o contêiner que empresta o `pg_restore`.

    Quem verifica um dump recém-produzido usa o contêiner do próprio projeto,
    que acabou de gerá-lo e está de pé. Quem confere o acervo (`verificar`) usa
    o sandbox: o contêiner do projeto pode não existir — sempre é o caso de
    projeto de origem VPS, cujo Postgres roda em outra máquina.
    """
    if os.path.getsize(caminho) == 0:
        raise FalhaDeBackup("dump vazio")
    try:
        processo = _rodar(
            ["docker", "exec", "-i", container, "pg_restore", "--file=/dev/null"],
            entrada_arquivo=caminho,
        )
    except (OSError, subprocess.TimeoutExpired) as erro:
        raise ReleituraIndisponivel("não foi possível concluir a releitura do dump") from erro
    if processo.returncode:
        diagnostico = (processo.stderr or b"").lower()
        if (processo.returncode != 1 or b"pg_restore:" not in diagnostico
                or b"unsupported version" in diagnostico or b"out of memory" in diagnostico):
            raise ReleituraIndisponivel(f"releitura indisponível: {_erro(processo)}")
        raise FalhaDeBackup(f"dump não passou na releitura integral: {_erro(processo)}")


def verificar_dump(projeto: Projeto, caminho: str) -> None:
    _reler_dump(projeto.container, caminho)


def _sandbox_disponivel() -> bool:
    """Se o sandbox pode emprestar o `pg_restore` agora. Não cria contêiner."""
    existe, rodando = estado_container(CONTAINER_SANDBOX)
    if not existe:
        return False
    if not rodando:
        _rodar(["docker", "start", CONTAINER_SANDBOX], tempo_limite=120)
        _, rodando = estado_container(CONTAINER_SANDBOX)
    return rodando


# --------------------------------------------------------------------------
# Retenção (regra 3)
# --------------------------------------------------------------------------


def verificar_zip_codigo(caminho: str) -> None:
    try:
        with zipfile.ZipFile(caminho) as pacote:
            nomes = pacote.namelist()
            manifesto = "backuprestore-manifest.json"
            if manifesto not in nomes or len(set(nomes)) != len(nomes):
                raise FalhaDeBackup("manifesto ausente ou nomes duplicados no zip de código")
            dados = json.loads(pacote.read(manifesto))
            if not isinstance(dados, dict) or dados.get("versao") != 1:
                raise FalhaDeBackup("manifesto do zip de código inválido")
            itens = dados.get("arquivos")
            if not isinstance(itens, list) or not itens:
                raise FalhaDeBackup("inventário ausente ou vazio no zip de código")
            restantes = set(nomes) - {manifesto}
            for item in itens:
                nome = item.get("caminho") if isinstance(item, dict) else None
                if (not isinstance(nome, str) or nome not in restantes or "\\" in nome
                        or PureWindowsPath(nome).anchor or ".." in PurePosixPath(nome).parts):
                    raise FalhaDeBackup("caminho inválido ou divergente no inventário do zip")
                restantes.remove(nome)
                info = pacote.getinfo(nome)
                with pacote.open(info) as fonte:
                    digest = hashlib.file_digest(fonte, "sha256").hexdigest()
                if info.file_size != item.get("bytes") or digest != item.get("sha256"):
                    raise FalhaDeBackup(f"conteúdo divergente no zip: {nome}")
            if restantes:
                raise FalhaDeBackup("arquivos ausentes do inventário do zip")
    except (zipfile.BadZipFile, ValueError, EOFError, zlib.error) as erro:
        raise FalhaDeBackup(f"zip de código ilegível: {erro}") from erro


def verificar_volume(caminho: str) -> None:
    """Relê a cópia de um volume (`.tar.gz` feito no VPS com o contêiner
    pausado) sem precisar de Docker.

    Três perguntas, nesta ordem:

    1. O gzip chega ao fim? O CRC fica no fim do fluxo, e o `tarfile` pode
       parar de ler antes dele; por isso o fluxo é lido inteiro à parte.
    2. Cada membro passaria pelo filtro `data` do `tarfile`, o mesmo que a
       extração da restauração usa? Recusa `..`, link que aponta para fora e
       arquivo especial. Caminho absoluto o filtro só corrigiria (tira a
       barra), mas o `docker cp` nunca o produz: aqui ele é recusado. A cópia
       vem de outra máquina e um dia é extraída num disco de verdade.
    3. Há ao menos um arquivo regular? Cópia de volume vazio não serve de
       backup, e pela retenção poderia virar a única que sobrou.

    Arquivo de zero byte cai no `tarfile.open`, que recusa arquivo vazio.
    """
    try:
        with gzip.open(caminho, "rb") as fluxo:
            while fluxo.read(1024 * 1024):
                pass
        regulares = 0
        with tarfile.open(caminho, "r:gz") as pacote:
            for membro in pacote:
                if membro.name.startswith("/"):
                    raise FalhaDeBackup(f"membro com caminho absoluto: {membro.name}")
                tarfile.data_filter(membro, "/restauracao")
                regulares += membro.isfile()
    except tarfile.FilterError as erro:
        raise FalhaDeBackup(f"membro inseguro na cópia de volume: {erro}") from erro
    except (OSError, EOFError, zlib.error, tarfile.TarError) as erro:
        raise FalhaDeBackup(f"cópia de volume ilegível: {erro}") from erro
    if not regulares:
        raise FalhaDeBackup("cópia de volume sem nenhum arquivo")


def aplicar_retencao(projeto: Projeto, tipo: str, confirmados: set[str]) -> int:
    """Roda só depois que o artefato novo já foi verificado e registrado."""
    validos = banco.artefatos_validos(projeto.slug, tipo)
    if len(validos) <= projeto.retencao:
        return 0

    preservados = {linha["caminho_relativo"] for indice, linha in enumerate(validos)
                   if indice < projeto.retencao or linha["fixado"]}
    if not preservados.intersection(confirmados):
        return 0
    excedentes = [linha for linha in validos if linha["caminho_relativo"] not in preservados]

    removidos = 0
    for linha in excedentes:
        try:
            caminho = caminho_artefato(linha["caminho_relativo"])
        except FalhaDeBackup:
            banco.marcar_situacao_artefato(linha["id"], "corrompido")
            continue
        for alvo in (caminho, caminho + ".manifest.json"):
            if os.path.exists(alvo):
                os.remove(alvo)
        banco.marcar_situacao_artefato(linha["id"], "removido")
        removidos += 1
    return removidos


# --------------------------------------------------------------------------
# Orquestração
# --------------------------------------------------------------------------


def _promover(tmp: str, final: str, manifesto: dict) -> None:
    """Publica o manifesto completo antes do artefato já verificado.

    Após interrupção, um artefato publicado sempre tem manifesto para a
    reconstrução; um manifesto sem artefato não é catalogado.
    """
    caminho_manifesto = final + ".manifest.json"
    # Uma queda abrupta pode deixar um temporário anterior para o mesmo dump
    # remoto; cada tentativa usa seu próprio nome e não fica bloqueada por ele.
    temporario_manifesto = caminho_manifesto + "." + uuid.uuid4().hex + ".tmp"
    try:
        with open(temporario_manifesto, "x", encoding="utf-8") as arquivo:
            json.dump(manifesto, arquivo, indent=2, ensure_ascii=False)
            arquivo.flush()
            os.fsync(arquivo.fileno())
        os.replace(temporario_manifesto, caminho_manifesto)
        os.replace(tmp, final)
    finally:
        if os.path.exists(temporario_manifesto):
            os.remove(temporario_manifesto)


def _produzir(projeto: Projeto, tipo: str, execucao_id: int | None) -> Resultado:
    inicio = time.monotonic()
    carimbo = _carimbo()
    extensao = {"banco": "dump", "codigo": "zip"}[tipo]
    # O carimbo tem resolução de segundos; duas execuções no mesmo segundo
    # precisam de caminhos distintos tanto no temporário quanto no destino.
    nome = f"{projeto.slug}_{tipo}_{carimbo}_{uuid.uuid4().hex}.{extensao}"
    _pasta_temp()
    _pasta_destino(projeto, tipo)
    tmp = caminho_sob_raiz("temp", nome + ".tmp")
    final = caminho_sob_raiz("projects", projeto.slug, tipo, nome)

    extra: dict = {}
    try:
        if tipo == "banco":
            _gerar_dump(projeto, tmp)
            verificar_dump(projeto, tmp)
        elif tipo == "codigo":
            extra = _gerar_zip_codigo(projeto, tmp)
            verificar_zip_codigo(tmp)

        tamanho = os.path.getsize(tmp)
        digest = sha256_arquivo(tmp)
        duracao = int((time.monotonic() - inicio) * 1000)

        _promover(
            tmp,
            final,
            {
                "projeto": projeto.slug,
                "tipo": tipo,
                "arquivo": nome,
                "criado_em": datetime.datetime.now().isoformat(timespec="seconds"),
                "bytes": tamanho,
                "sha256": digest,
                "duracao_ms": duracao,
                "origem": {"container": projeto.container, "banco": projeto.banco}
                if tipo == "banco"
                else {"repositorio": projeto.caminho},
                **extra,
            },
        )
        return Resultado(tipo, final, tamanho, digest, duracao)
    finally:
        # Sobra de tentativa falha não fica ocupando espaço nem confundindo.
        if os.path.exists(tmp):
            os.remove(tmp)


def fazer_backup(
    projeto: Projeto,
    tipos: tuple[str, ...] | None = None,
    execucao_id: int | None = None,
) -> list[Resultado]:
    """Serializa ciclos sobre o mesmo contêiner entre threads e processos."""
    if projeto.ambiente != "local":
        # A recusa não toca o contêiner local que por acaso tem o mesmo nome.
        return _fazer_backup_exclusivo(projeto, tipos, execucao_id)
    try:
        with travas.catalogo_exclusivo(), travas.container_exclusivo(projeto.container):
            return _fazer_backup_exclusivo(projeto, tipos, execucao_id)
    except Exception as erro:
        # A interface cria o pedido antes de iniciar a thread. Se a trava não
        # puder ser aberta, não deixar esse pedido eternamente na fila.
        if execucao_id is not None:
            execucao = banco.obter_execucao(execucao_id)
            if execucao is not None and execucao["situacao"] == "fila":
                banco.fechar_execucao(execucao_id, "falha", str(erro))
        raise


def _fazer_backup_exclusivo(
    projeto: Projeto,
    tipos: tuple[str, ...] | None = None,
    execucao_id: int | None = None,
) -> list[Resultado]:
    """Backup completo de um projeto. Devolve o contêiner ao estado original
    aconteça o que acontecer."""
    tipos = tipos or projeto.tipos
    desconhecidos = set(tipos) - {"banco", "codigo"}
    # Só para projeto local. O de outro ambiente é recusado logo abaixo, pela
    # trava que fecha a execução: o botão "Novo backup" da interface a abre
    # antes de chamar esta função, e o projeto de volume do VPS (o Wealthfolio,
    # `tipos=("volume",)`) cairia aqui primeiro e a deixaria presa em "fila".
    if desconhecidos and projeto.ambiente == "local":
        raise FalhaDeBackup(
            f"tipo(s) de backup inválido(s): {', '.join(sorted(desconhecidos))}"
        )
    proprio = execucao_id is None
    if proprio:
        execucao_id = banco.abrir_execucao(projeto.slug, "backup")

    if projeto.ambiente != "local":
        # Produção por contêiner só faz sentido para o Docker deste host. Um
        # projeto de outro ambiente (hoje, "vps") tem o mesmo nome de
        # contêiner do projeto local por coincidência (ver projetos.py) — sem
        # esta trava, isto dispararia pg_dump no contêiner local e gravaria o
        # resultado no catálogo com o rótulo errado. Os artefatos desse
        # ambiente chegam por outro caminho (sincronização com o servidor).
        # Fecha a execução como as demais travas
        # pré-`try` desta função — senão ela fica presa em "fila" para sempre.
        erro = (
            f"{projeto.slug}: ambiente {projeto.ambiente!r} não produz backup por "
            "contêiner — use a sincronização própria desse ambiente"
        )
        banco.registrar_evento("backup.falha", erro, projeto=projeto.slug,
                               execucao_id=execucao_id, severidade="erro")
        banco.fechar_execucao(execucao_id, "falha", erro)
        raise FalhaDeBackup(erro)

    precisa_banco = "banco" in tipos
    existe, estava_rodando = estado_container(projeto.container)
    if precisa_banco and not existe:
        erro = f"contêiner {projeto.container} não existe"
        banco.registrar_evento("backup.falha", erro, projeto=projeto.slug,
                               execucao_id=execucao_id, severidade="erro")
        banco.fechar_execucao(execucao_id, "falha", erro)
        raise FalhaDeBackup(erro)

    resultados: list[Resultado] = []
    try:
        if precisa_banco and not estava_rodando:
            banco.marcar_fase(execucao_id, "Iniciando contêiner", 5)
            processo = _rodar(["docker", "start", projeto.container], tempo_limite=120)
            if processo.returncode != 0:
                raise FalhaDeBackup(f"não foi possível iniciar {projeto.container}: {_erro(processo)}")
            _esperar_postgres(projeto)

        total = len(tipos)
        for indice, tipo in enumerate(tipos):
            rotulo = {"banco": "Dump do banco", "codigo": "ZIP do código"}[tipo]
            banco.marcar_fase(execucao_id, rotulo, int(10 + (indice / total) * 80))
            resultado = _produzir(projeto, tipo, execucao_id)
            banco.registrar_artefato(
                projeto=projeto.slug,
                tipo=tipo,
                caminho_relativo=_relativo(resultado.caminho),
                bytes_=resultado.bytes,
                sha256=resultado.sha256,
                duracao_ms=resultado.duracao_ms,
                execucao_id=execucao_id,
            )
            resultados.append(resultado)

        # Regra 3: só agora, com os novos artefatos verificados e no catálogo.
        banco.marcar_fase(execucao_id, "Aplicando retenção", 95)
        for resultado in resultados:
            tipo = resultado.tipo
            removidos = aplicar_retencao(projeto, tipo, {_relativo(resultado.caminho)})
            if removidos:
                banco.registrar_evento(
                    "retencao", f"{removidos} artefato(s) de {tipo} removido(s)",
                    projeto=projeto.slug, execucao_id=execucao_id,
                )

    except Exception as erro:
        banco.fechar_execucao(execucao_id, "falha", str(erro))
        banco.registrar_evento("backup.falha", str(erro), projeto=projeto.slug,
                               execucao_id=execucao_id, severidade="erro")
        raise
    finally:
        # Regra 4.
        if precisa_banco and existe and not estava_rodando:
            try:
                parado = _rodar(["docker", "stop", projeto.container], tempo_limite=120)
                if parado.returncode != 0:
                    raise FalhaDeBackup(f"não foi possível parar {projeto.container}: {_erro(parado)}")
            except Exception as erro:
                mensagem = f"Não foi possível restaurar o estado original do contêiner {projeto.container}: {erro}"
                banco.fechar_execucao(execucao_id, "falha", mensagem)
                banco.registrar_evento("backup.falha", mensagem, projeto=projeto.slug,
                                       execucao_id=execucao_id, severidade="erro")
                raise FalhaDeBackup(mensagem) from erro

    banco.fechar_execucao(execucao_id, "sucesso")
    banco.registrar_evento(
        "backup.sucesso",
        f"{len(resultados)} artefato(s): " + ", ".join(r.tipo for r in resultados),
        projeto=projeto.slug, execucao_id=execucao_id,
    )
    return resultados


def verificar(projeto_slug: str | None = None) -> dict[str, int]:
    """Confere o acervo sem concorrer com retenção ou restauração."""
    with travas.catalogo_exclusivo():
        return _verificar_exclusivo(projeto_slug)


def _verificar_exclusivo(projeto_slug: str | None = None) -> dict[str, int]:
    """Regra 7: relê os arquivos e confere contra o SHA-256 do catálogo.
    É o que detecta corrupção silenciosa no destino.

    Duas garantias sobre o veredito, aprendidas caro: a releitura dos dumps
    acontece no **sandbox**, não no contêiner do projeto — que pode não existir,
    e nunca existe para projeto de origem VPS —; e, se o sandbox não estiver
    disponível, nenhum dump é julgado. `nao_verificados` conta esses, e a
    situação de cada um fica como estava.

    O contrário disso gravou `corrompido` em 90 artefatos íntegros de uma vez.
    Não é rótulo cosmético: `aplicar_retencao` conta artefatos válidos, então um
    dump marcado assim some da retenção, e a regra 3 passa a decidir sobre um
    acervo que não corresponde ao disco.
    """
    contagem = {"conferidos": 0, "ausentes": 0, "corrompidos": 0, "nao_verificados": 0}
    linhas = [
        linha for linha in banco.listar_artefatos(projeto_slug, limite=None)
        if linha["situacao"] in ("valido", "corrompido", "ausente")
    ]

    # Decidido uma única vez, na primeira vez que um dump chegar à releitura;
    # a trava impede que dois trabalhadores liguem o sandbox ao mesmo tempo ou
    # cheguem a vereditos diferentes sobre ele.
    trava = threading.Lock()
    sandbox: list[bool] = []

    def sandbox_de_pe() -> bool:
        with trava:
            if not sandbox:
                sandbox.append(_sandbox_disponivel())
            return sandbox[0]

    def conferir(linha) -> tuple[str, str | None]:
        """(chave da contagem, situação a gravar — None deixa como está).

        Roda nos trabalhadores e não toca o catálogo: quem grava é a thread
        principal, uma linha por vez, como antes do paralelismo.
        """
        try:
            caminho = caminho_artefato(linha["caminho_relativo"])
        except FalhaDeBackup:
            return "corrompidos", "corrompido"
        if not os.path.exists(caminho):
            return "ausentes", "ausente"
        if sha256_arquivo(caminho) != linha["sha256"]:
            return "corrompidos", "corrompido"
        if linha["tipo"] == "banco" and not sandbox_de_pe():
            return "nao_verificados", None
        try:
            if linha["tipo"] == "banco":
                _reler_dump(CONTAINER_SANDBOX, caminho)
            elif linha["tipo"] == "codigo":
                verificar_zip_codigo(caminho)
            elif linha["tipo"] == "volume":
                verificar_volume(caminho)
        except ReleituraIndisponivel:
            return "nao_verificados", None
        except FalhaDeBackup:
            return "corrompidos", "corrompido"
        return "conferidos", "valido"

    executor = ThreadPoolExecutor(max_workers=TRABALHADORES_VERIFICACAO)
    try:
        # `map` devolve na ordem de entrada e repassa a exceção inesperada
        # (disco, permissão) de quem a levantou, interrompendo o laço como a
        # versão sequencial fazia.
        for linha, (chave, situacao) in zip(linhas, executor.map(conferir, linhas)):
            if situacao is not None:
                banco.marcar_situacao_artefato(linha["id"], situacao)
            contagem[chave] += 1
    finally:
        # Numa exceção, o que ainda está na fila não roda: nada dali seria
        # gravado mesmo, e esperar por tudo só atrasaria o erro.
        executor.shutdown(wait=True, cancel_futures=True)
    return contagem


def espaco_livre() -> int:
    return shutil.disk_usage(raiz_backup()).free
