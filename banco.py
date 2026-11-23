"""Catálogo SQLite: o que existe, se está íntegro e o que aconteceu.

Sem ORM. São três tabelas de forma fixa; `criar_tabelas()` usa `IF NOT EXISTS`
e é chamada a cada início. Uma camada de mapeamento aqui seria mais código que
o schema inteiro. A única migração é a do tipo `volume` (02/10/2026), em
`_aceitar_tipo_volume`: o SQLite não altera um CHECK no lugar.

Cada função abre e fecha a própria conexão. O modo WAL permite que a interface
leia enquanto o motor escreve, que é a única concorrência que existe.
"""

from __future__ import annotations

import datetime
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from projetos import CAMINHO_CATALOGO

SITUACOES_ARTEFATO = ("criando", "valido", "corrompido", "ausente", "removido")
SITUACOES_EXECUCAO = ("fila", "rodando", "sucesso", "falha")
# `volume`: cópia `.tar.gz` de um diretório de contêiner, feita no VPS com o
# contêiner pausado (hoje, o SQLite do Wealthfolio). Ver `vps.py`.
TIPOS_ARTEFATO = ("banco", "codigo", "volume")
FINALIDADES = ("regular", "pre_restauracao")

# As colunas de `artefatos` ficam à parte porque a migração do tipo `volume`
# recria a tabela com elas, e duas cópias da definição divergiriam.
COLUNAS_ARTEFATOS = """(
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    projeto          TEXT NOT NULL,
    tipo             TEXT NOT NULL CHECK (tipo IN ('banco','codigo','volume')),
    finalidade       TEXT NOT NULL DEFAULT 'regular'
                     CHECK (finalidade IN ('regular','pre_restauracao')),
    situacao         TEXT NOT NULL DEFAULT 'criando'
                     CHECK (situacao IN ('criando','valido','corrompido','ausente','removido')),
    caminho_relativo TEXT NOT NULL,
    bytes            INTEGER NOT NULL DEFAULT 0,
    sha256           TEXT,
    criado_em        TEXT NOT NULL,
    validado_em      TEXT,
    duracao_ms       INTEGER,
    fixado           INTEGER NOT NULL DEFAULT 0,
    execucao_id      INTEGER
)"""

INDICES_ARTEFATOS = """
CREATE INDEX IF NOT EXISTS ix_artefatos_projeto ON artefatos(projeto, tipo, criado_em DESC);
CREATE INDEX IF NOT EXISTS ix_artefatos_caminho ON artefatos(caminho_relativo);
CREATE INDEX IF NOT EXISTS ix_artefatos_situacao ON artefatos(situacao);
"""

ESQUEMA = f"""
CREATE TABLE IF NOT EXISTS artefatos {COLUNAS_ARTEFATOS};

CREATE TABLE IF NOT EXISTS execucoes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    projeto       TEXT NOT NULL,
    operacao      TEXT NOT NULL,
    situacao      TEXT NOT NULL DEFAULT 'fila'
                  CHECK (situacao IN ('fila','rodando','sucesso','falha')),
    fase          TEXT,
    progresso     INTEGER NOT NULL DEFAULT 0,
    pedido_em     TEXT NOT NULL,
    iniciado_em   TEXT,
    terminado_em  TEXT,
    erro          TEXT
);

CREATE TABLE IF NOT EXISTS eventos (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    execucao_id INTEGER,
    projeto     TEXT,
    momento     TEXT NOT NULL,
    tipo        TEXT NOT NULL,
    severidade  TEXT NOT NULL DEFAULT 'info'
                CHECK (severidade IN ('info','aviso','erro')),
    mensagem    TEXT NOT NULL
);

{INDICES_ARTEFATOS}
CREATE INDEX IF NOT EXISTS ix_execucoes_projeto_id ON execucoes(projeto, id DESC);
CREATE INDEX IF NOT EXISTS ix_execucoes_pedido ON execucoes(pedido_em DESC);
CREATE INDEX IF NOT EXISTS ix_eventos_momento ON eventos(momento DESC);
"""


def agora() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


@contextmanager
def conectar() -> Iterator[sqlite3.Connection]:
    conexao = sqlite3.connect(CAMINHO_CATALOGO, timeout=30)
    conexao.row_factory = sqlite3.Row
    conexao.execute("PRAGMA journal_mode=WAL")
    conexao.execute("PRAGMA foreign_keys=ON")
    try:
        yield conexao
        conexao.commit()
    except Exception:
        conexao.rollback()
        raise
    finally:
        conexao.close()


def criar_tabelas() -> None:
    with conectar() as conexao:
        conexao.executescript(ESQUEMA)
    _aceitar_tipo_volume()


def _aceitar_tipo_volume() -> None:
    """Migra o catálogo criado antes do tipo `volume`.

    O `CREATE TABLE IF NOT EXISTS` não toca uma tabela que já existe, e o
    catálogo de antes tem `CHECK (tipo IN ('banco','codigo'))`: a primeira
    cópia de volume buscada do VPS seria recusada pelo próprio SQLite. Como o
    SQLite não altera CHECK, a tabela é recriada com as mesmas linhas e os
    mesmos ids, numa transação só (o procedimento da documentação do SQLite
    para mudar uma tabela). Depois disso o CHECK já aceita `volume` e esta
    função não faz nada.

    Rollback: o código anterior lê a tabela migrada sem diferença nenhuma (o
    CHECK só ficou mais largo); as linhas de volume ele não mostra nem confere
    além do SHA-256.
    """
    with conectar() as conexao:
        conexao.execute("BEGIN IMMEDIATE")
        definicao = conexao.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'artefatos'"
        ).fetchone()["sql"]
        if "'volume'" in definicao:
            return
        antes = conexao.execute("SELECT COUNT(*) FROM artefatos").fetchone()[0]
        sequencia = conexao.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'artefatos'"
        ).fetchone()
        conexao.execute(f"CREATE TABLE artefatos_migracao {COLUNAS_ARTEFATOS}")
        # Colunas nomeadas, e não `SELECT *`: uma tabela antiga com outra
        # ordem ou outra coluna faz a cópia falhar inteira, em vez de trocar
        # valores de lugar.
        colunas = (
            "id, projeto, tipo, finalidade, situacao, caminho_relativo, bytes, sha256,"
            " criado_em, validado_em, duracao_ms, fixado, execucao_id"
        )
        conexao.execute(
            f"INSERT INTO artefatos_migracao ({colunas}) SELECT {colunas} FROM artefatos"
        )
        depois = conexao.execute("SELECT COUNT(*) FROM artefatos_migracao").fetchone()[0]
        if depois != antes:
            raise RuntimeError(
                f"migração do catálogo abortada: {antes} artefato(s) antes, {depois} depois"
            )
        conexao.execute("DROP TABLE artefatos")
        conexao.execute("ALTER TABLE artefatos_migracao RENAME TO artefatos")
        # O AUTOINCREMENT promete não reusar id. A tabela nova herdou só o
        # maior id existente; a sequência antiga pode estar acima dele.
        if sequencia is not None:
            conexao.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'artefatos'",
                (sequencia["seq"],),
            )
        for comando in INDICES_ARTEFATOS.strip().splitlines():
            conexao.execute(comando)


# --------------------------------------------------------------------------
# Execuções
# --------------------------------------------------------------------------


def abrir_execucao(projeto: str, operacao: str) -> int:
    with conectar() as conexao:
        cursor = conexao.execute(
            "INSERT INTO execucoes (projeto, operacao, situacao, pedido_em, iniciado_em)"
            " VALUES (?, ?, 'rodando', ?, ?)",
            (projeto, operacao, agora(), agora()),
        )
        return int(cursor.lastrowid)


def enfileirar_execucao(projeto: str, operacao: str) -> int:
    """Usada pela interface: cria o pedido, quem executa é o worker."""
    with conectar() as conexao:
        cursor = conexao.execute(
            "INSERT INTO execucoes (projeto, operacao, situacao, pedido_em)"
            " VALUES (?, ?, 'fila', ?)",
            (projeto, operacao, agora()),
        )
        return int(cursor.lastrowid)


def marcar_fase(execucao_id: int, fase: str, progresso: int) -> None:
    with conectar() as conexao:
        conexao.execute(
            "UPDATE execucoes SET fase = ?, progresso = ?, situacao = 'rodando',"
            " iniciado_em = COALESCE(iniciado_em, ?) WHERE id = ?",
            (fase, progresso, agora(), execucao_id),
        )


def fechar_execucao(execucao_id: int, situacao: str, erro: str | None = None) -> None:
    with conectar() as conexao:
        conexao.execute(
            "UPDATE execucoes SET situacao = ?, erro = ?, terminado_em = ?,"
            " progresso = CASE WHEN ? = 'sucesso' THEN 100 ELSE progresso END"
            " WHERE id = ?",
            (situacao, erro, agora(), situacao, execucao_id),
        )


def ultimo_id_execucao() -> int:
    """Marca d'água para delimitar uma rodada do agendador.

    O `id` é monotônico e único; `pedido_em` tem resolução de segundo e empata
    entre projetos, então não serve para dizer o que pertence a esta rodada.
    """
    with conectar() as conexao:
        linha = conexao.execute("SELECT COALESCE(MAX(id), 0) AS ultimo FROM execucoes").fetchone()
        return int(linha["ultimo"])


def execucoes_desde(id_minimo: int) -> list[sqlite3.Row]:
    """Execuções abertas depois da marca, na ordem em que aconteceram."""
    with conectar() as conexao:
        return conexao.execute(
            "SELECT * FROM execucoes WHERE id > ? ORDER BY id", (id_minimo,)
        ).fetchall()


# --------------------------------------------------------------------------
# Artefatos
# --------------------------------------------------------------------------


def registrar_artefato(
    *,
    projeto: str,
    tipo: str,
    caminho_relativo: str,
    bytes_: int,
    sha256: str,
    duracao_ms: int,
    execucao_id: int | None,
    finalidade: str = "regular",
    criado_em: str | None = None,
) -> int:
    """Grava um artefato já verificado. Nada entra aqui como 'valido' sem ter
    passado pela releitura em `motor.verificar_*`.

    ``criado_em`` normalmente é agora — o instante em que este host produziu o
    artefato. Um artefato buscado do VPS (`vps.py`) passa o carimbo do
    servidor: é quando o dado foi capturado lá, não quando chegou aqui, e é
    isso que ordena a retenção corretamente depois de um PC que ficou dias
    fora buscar vários de uma vez. ``validado_em`` continua sendo sempre agora
    — o instante em que *este* host confirmou a integridade.
    """
    with conectar() as conexao:
        cursor = conexao.execute(
            "INSERT INTO artefatos (projeto, tipo, finalidade, situacao, caminho_relativo,"
            " bytes, sha256, criado_em, validado_em, duracao_ms, execucao_id)"
            " VALUES (?, ?, ?, 'valido', ?, ?, ?, ?, ?, ?, ?)",
            (
                projeto,
                tipo,
                finalidade,
                caminho_relativo,
                bytes_,
                sha256,
                criado_em or agora(),
                agora(),
                duracao_ms,
                execucao_id,
            ),
        )
        return int(cursor.lastrowid)


def marcar_situacao_artefato(artefato_id: int, situacao: str) -> None:
    with conectar() as conexao:
        conexao.execute(
            "UPDATE artefatos SET situacao = ? WHERE id = ?", (situacao, artefato_id)
        )


def fixar_artefato(artefato_id: int, fixado: bool) -> None:
    with conectar() as conexao:
        conexao.execute(
            "UPDATE artefatos SET fixado = ? WHERE id = ?", (1 if fixado else 0, artefato_id)
        )


def artefatos_validos(projeto: str, tipo: str, finalidade: str = "regular") -> list[sqlite3.Row]:
    """Mais recentes primeiro."""
    with conectar() as conexao:
        return conexao.execute(
            "SELECT * FROM artefatos WHERE projeto = ? AND tipo = ? AND finalidade = ?"
            " AND situacao = 'valido' ORDER BY criado_em DESC, id DESC",
            (projeto, tipo, finalidade),
        ).fetchall()


def artefato_regular_valido(projeto: str, tipo: str, caminho: str) -> sqlite3.Row | None:
    with conectar() as conexao:
        return conexao.execute(
            "SELECT sha256, bytes FROM artefatos WHERE caminho_relativo = ? AND projeto = ?"
            " AND tipo = ? AND finalidade = 'regular' AND situacao = 'valido' ORDER BY id DESC LIMIT 1",
            (caminho, projeto, tipo),
        ).fetchone()


def artefatos_do_projeto(projeto: str) -> list[sqlite3.Row]:
    """Nome e SHA-256 dos artefatos válidos ou já removidos pela retenção: o que
    o vigia precisa para saber se um dump do servidor já passou por aqui."""
    with conectar() as conexao:
        return conexao.execute(
            "SELECT caminho_relativo, sha256 FROM artefatos WHERE projeto = ?"
            " AND situacao IN ('valido','removido')", (projeto,)
        ).fetchall()


def listar_artefatos(projeto: str | None = None, limite: int | None = 200, *,
                     tipo: str | None = None, situacao: str | None = None,
                     projetos: tuple[str, ...] | None = None, deslocamento: int = 0) -> list[sqlite3.Row]:
    filtros = ["situacao <> 'removido'"]
    parametros = []
    for coluna, valor in (("projeto", projeto), ("tipo", tipo), ("situacao", situacao)):
        if valor:
            filtros.append(f"{coluna} = ?")
            parametros.append(valor)
    if projetos is not None:
        if not projetos:
            return []
        filtros.append("projeto IN (" + ",".join("?" for _ in projetos) + ")")
        parametros.extend(projetos)
    with conectar() as conexao:
        return conexao.execute(
            "SELECT * FROM artefatos WHERE " + " AND ".join(filtros)
            + " ORDER BY criado_em DESC, id DESC LIMIT ? OFFSET ?",
            [*parametros, -1 if limite is None else limite, deslocamento],
        ).fetchall()


def contagens_do_projeto(slug: str) -> dict[str, int]:
    with conectar() as conexao:
        return dict(conexao.execute(
            "SELECT tipo, SUM(finalidade = 'regular') FROM artefatos"
            " WHERE projeto = ? AND situacao <> 'removido' GROUP BY tipo", (slug,),
        ))


def totais_por_situacao() -> dict[str, dict[str, int]]:
    """Quantidade e bytes de cada situação, sobre o acervo inteiro.

    Os números do painel e da integridade vêm daqui, e não de `len()` sobre
    `listar_artefatos`: aquela lista tem `LIMIT`, e um total contado nela
    encolhe calado quando o catálogo passa do limite — inclusive deixando de
    fora os corrompidos mais antigos, que são justamente os que pedem atenção.
    """
    with conectar() as conexao:
        linhas = conexao.execute(
            "SELECT situacao, COUNT(*) AS quantidade, COALESCE(SUM(bytes), 0) AS bytes"
            " FROM artefatos GROUP BY situacao"
        ).fetchall()
    totais = {situacao: {"quantidade": 0, "bytes": 0} for situacao in SITUACOES_ARTEFATO}
    for linha in linhas:
        totais[linha["situacao"]] = {"quantidade": linha["quantidade"], "bytes": linha["bytes"]}
    return totais


def contagens_validas(finalidade: str = "regular") -> dict[tuple[str, str], int]:
    """Artefatos válidos por (projeto, tipo) — o que a retenção conta."""
    with conectar() as conexao:
        linhas = conexao.execute(
            "SELECT projeto, tipo, COUNT(*) AS quantidade FROM artefatos"
            " WHERE finalidade = ? AND situacao = 'valido' GROUP BY projeto, tipo",
            (finalidade,),
        ).fetchall()
    return {(linha["projeto"], linha["tipo"]): linha["quantidade"] for linha in linhas}


def obter_artefato(artefato_id: int) -> sqlite3.Row | None:
    with conectar() as conexao:
        return conexao.execute(
            "SELECT * FROM artefatos WHERE id = ?", (artefato_id,)
        ).fetchone()


# --------------------------------------------------------------------------
# Eventos e consultas de apresentação
# --------------------------------------------------------------------------


def registrar_evento(
    tipo: str,
    mensagem: str,
    *,
    projeto: str | None = None,
    execucao_id: int | None = None,
    severidade: str = "info",
) -> None:
    with conectar() as conexao:
        conexao.execute(
            "INSERT INTO eventos (execucao_id, projeto, momento, tipo, severidade, mensagem)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (execucao_id, projeto, agora(), tipo, severidade, mensagem),
        )


def listar_execucoes(limite: int = 50) -> list[sqlite3.Row]:
    with conectar() as conexao:
        return conexao.execute(
            "SELECT * FROM execucoes ORDER BY id DESC LIMIT ?", (limite,)
        ).fetchall()


def obter_execucao(execucao_id: int) -> sqlite3.Row | None:
    with conectar() as conexao:
        return conexao.execute(
            "SELECT * FROM execucoes WHERE id = ?", (execucao_id,)
        ).fetchone()


def falhas_atuais() -> list[sqlite3.Row]:
    """A tentativa mais recente de cada (projeto, operação), quando ela falhou.

    É o estado de agora, não o histórico: a falha some daqui sozinha quando a
    mesma operação volta a ter sucesso. Execuções em 'fila' ou 'rodando' ficam
    de fora da escolha do mais recente de propósito — uma rodada interrompida
    deixa linhas 'rodando' para sempre, e elas esconderiam a falha anterior.
    """
    with conectar() as conexao:
        return conexao.execute(
            "SELECT e.* FROM execucoes e JOIN ("
            "  SELECT projeto, operacao, MAX(id) AS id FROM execucoes"
            "  WHERE situacao IN ('sucesso','falha') GROUP BY projeto, operacao"
            ") ultima ON ultima.id = e.id"
            " WHERE e.situacao = 'falha' ORDER BY e.id DESC"
        ).fetchall()


def momento_ultima_execucao() -> str | None:
    """Quando o motor rodou pela última vez, para qualquer projeto e operação.

    Silêncio prolongado aqui é sintoma: a tarefa agendada foi desabilitada, ou
    o host ficou fora do ar. Não há falha registrada nesse caso — é justamente
    a ausência de registro que precisa aparecer.
    """
    with conectar() as conexao:
        linha = conexao.execute("SELECT MAX(pedido_em) AS momento FROM execucoes").fetchone()
        return linha["momento"] if linha and linha["momento"] else None


def listar_eventos(limite: int = 100) -> list[sqlite3.Row]:
    with conectar() as conexao:
        return conexao.execute(
            "SELECT * FROM eventos ORDER BY id DESC LIMIT ?", (limite,)
        ).fetchall()


def resumos_projetos(slugs: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    resumos = {slug: dict.fromkeys((*TIPOS_ARTEFATO, "ultima_execucao")) for slug in slugs}
    if not slugs:
        return resumos
    # Cada busca de LIMIT 1 usa o índice do projeto. A página inteira abre uma conexão.
    pedidos = "WITH pedidos(slug) AS (VALUES " + ",".join("(?)" for _ in slugs) + ") "
    with conectar() as conexao:
        for tipo in TIPOS_ARTEFATO:
            linhas = conexao.execute(pedidos + """
                SELECT a.* FROM pedidos JOIN artefatos a ON a.id = (
                    SELECT id FROM artefatos WHERE projeto = pedidos.slug AND tipo = ?
                    AND finalidade = 'regular' AND situacao = 'valido'
                    ORDER BY criado_em DESC, id DESC LIMIT 1)
            """, (*slugs, tipo))
            for linha in linhas:
                resumos[linha["projeto"]][tipo] = dict(linha)
        for linha in conexao.execute(pedidos + """
                SELECT e.* FROM pedidos JOIN execucoes e ON e.id = (
                    SELECT MAX(id) FROM execucoes WHERE projeto = pedidos.slug)
            """, slugs):
            resumos[linha["projeto"]]["ultima_execucao"] = dict(linha)
    return resumos


def resumo_projeto(slug: str) -> dict[str, Any]:
    return resumos_projetos((slug,))[slug]
