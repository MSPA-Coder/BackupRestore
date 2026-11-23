"""Ensaio operacional real, limitado ao sandbox, sem ler backups ou bancos do operador.

Usa o runtime já configurado do BackupRestore no host, como os comandos `ensaio`
e `verificar`. Docker, pg_dump, pg_restore, catálogo e hashes não são dublês.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import banco  # noqa: E402
import cli  # noqa: E402
import configuracao  # noqa: E402
import motor  # noqa: E402
import restaurar  # noqa: E402
import travas  # noqa: E402
from projetos import CONTAINER_SANDBOX, Projeto  # noqa: E402

ORIGEM = "validacao_sintetica_origem"
DESTINO = "validacao_sintetica_destino"


def ensaiar_trava_no_host():
    """Confere a exclusão do runtime real, inclusive Windows, sem tocar contêiner operacional."""
    codigo = (
        "import sys; import banco, travas; banco.CAMINHO_CATALOGO=sys.argv[1]; "
        "print('pronto', flush=True); "
        "\nwith travas.container_exclusivo(sys.argv[2]): print('adquiriu', flush=True)"
    )
    with travas.container_exclusivo(CONTAINER_SANDBOX):
        processo = subprocess.Popen(
            [sys.executable, "-c", codigo, banco.CAMINHO_CATALOGO, CONTAINER_SANDBOX],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            assert processo.stdout.readline().strip() == "pronto"
            try:
                processo.wait(timeout=0.3)
            except subprocess.TimeoutExpired:
                pass
            else:
                raise AssertionError("segundo processo entrou enquanto a trava estava ocupada")
        except Exception:
            processo.kill()
            processo.communicate()
            raise
    saida, erro = processo.communicate(timeout=10)
    assert processo.returncode == 0 and saida.strip() == "adquiriu", erro

    codigo = (
        "import sys, time; import banco, travas; banco.CAMINHO_CATALOGO=sys.argv[1]; "
        "\nwith travas.container_exclusivo(sys.argv[2]): "
        "print('ocupada', flush=True); time.sleep(60)"
    )
    processo = subprocess.Popen(
        [sys.executable, "-c", codigo, banco.CAMINHO_CATALOGO, CONTAINER_SANDBOX],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert processo.stdout.readline().strip() == "ocupada"
    finally:
        processo.kill()
        processo.communicate(timeout=10)
    with travas.container_exclusivo(CONTAINER_SANDBOX):
        pass

    codigo_catalogo = (
        "import sys; import banco, travas; banco.CAMINHO_CATALOGO=sys.argv[1]; "
        "print('pronto', flush=True); "
        "\nwith travas.catalogo_exclusivo(): print('adquiriu', flush=True)"
    )
    with travas.catalogo_exclusivo():
        # O ensaio chama restauração e comparação enquanto já detém a trava.
        with travas.catalogo_exclusivo():
            processo = subprocess.Popen(
                [sys.executable, "-c", codigo_catalogo, banco.CAMINHO_CATALOGO],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                assert processo.stdout.readline().strip() == "pronto"
                try:
                    processo.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    raise AssertionError("segundo processo entrou no catálogo durante o ensaio")
            except Exception:
                processo.kill()
                processo.communicate()
                raise
    saida, erro = processo.communicate(timeout=10)
    assert processo.returncode == 0 and saida.strip() == "adquiriu", erro


def sql(base, comando):
    feito = subprocess.run(
        ["docker", "exec", "-i", CONTAINER_SANDBOX, "psql", "-U", "sandbox", "-d", base,
         "-v", "ON_ERROR_STOP=1", "-tA"],
        input=comando.encode("utf-8"), capture_output=True, check=True,
    )
    return feito.stdout.decode("utf-8").strip()


def main():
    if motor.estado_container(CONTAINER_SANDBOX) != (True, True):
        raise RuntimeError("O sandbox já preparado precisa estar disponível.")
    if motor.projeto_compose_do_container(CONTAINER_SANDBOX) != restaurar.PROJETO_COMPOSE_SANDBOX:
        raise RuntimeError("O contêiner precisa pertencer ao Compose de ensaio.")
    criados = []
    # Não reaproveita nem apaga bancos que já existam, mesmo dentro do sandbox.
    existentes = sql("postgres", "SELECT datname FROM pg_database").splitlines()
    if any(nome in existentes for nome in (ORIGEM, DESTINO, "ensaio_ensaio_sintetico")):
        raise RuntimeError("Os nomes reservados ao ensaio já existem; nenhum dado foi alterado.")
    try:
        for nome in (ORIGEM, DESTINO):
            sql("postgres", f'CREATE DATABASE "{nome}"')
            criados.append(nome)
        sql(ORIGEM, """CREATE TABLE valores (id integer primary key, valor numeric(24,8), nota text);
            INSERT INTO valores VALUES (1, 123456789.12345678, 'ação'), (2, -0.00000001, NULL);
            CREATE TABLE vazio (id integer);
            CREATE SCHEMA arquivo;
            CREATE TABLE arquivo.valores (id integer);
            INSERT INTO arquivo.valores VALUES (1);
        """)
        sql(DESTINO, "CREATE TABLE preservar (id integer); INSERT INTO preservar VALUES (42)")
        with tempfile.TemporaryDirectory(prefix="backuprestore-ensaio-") as temporario:
            raiz = Path(temporario) / "backups"
            with (
                patch.object(configuracao, "ARQUIVO_CONFIGURACAO", str(Path(temporario) / "config.json")),
                patch.object(banco, "CAMINHO_CATALOGO", str(Path(temporario) / "catalogo.sqlite3")),
                patch.dict(os.environ, {
                    "BACKUPRESTORE_RAIZ_BACKUP": str(raiz),
                    "BACKUPRESTORE_RAIZ_PERMITIDA": str(raiz),
                }),
            ):
                banco.criar_tabelas()
                ensaiar_trava_no_host()
                projeto = Projeto("ensaio_sintetico", "Ensaio sintético", "", CONTAINER_SANDBOX,
                                  "sandbox", ORIGEM, tipos=("banco",))
                motor.fazer_backup(projeto)
                assert motor.verificar(projeto.slug) == {
                    "conferidos": 1, "ausentes": 0, "corrompidos": 0, "nao_verificados": 0,
                }
                assert cli.main(["verificar", "--projeto", projeto.slug]) == 0
                artefato = banco.listar_artefatos(projeto.slug)[0]
                truncado = Path(temporario) / "incompleto.dump"
                completo = Path(motor.caminho_artefato(artefato["caminho_relativo"]))
                truncado.write_bytes(completo.read_bytes()[:-48])
                try:
                    motor._reler_dump(CONTAINER_SANDBOX, str(truncado))
                except motor.FalhaDeBackup:
                    pass
                else:
                    raise AssertionError("dump truncado aceito na releitura")
                incompleto = banco.registrar_artefato(
                    projeto=projeto.slug, tipo="banco", caminho_relativo="incompleto.dump",
                    bytes_=truncado.stat().st_size, sha256=motor.sha256_arquivo(truncado),
                    duracao_ms=0, execucao_id=None,
                )
                truncado.rename(raiz / "incompleto.dump")
                try:
                    restaurar.restaurar(incompleto, container_destino=CONTAINER_SANDBOX,
                                        banco_destino=DESTINO, usuario_destino="sandbox", confirmacao=DESTINO)
                except RuntimeError as erro:
                    assert "pg_restore falhou" in str(erro), str(erro)
                else:
                    raise AssertionError("restauração incompleta aceita")
                assert sql(DESTINO, "SELECT id FROM preservar") == "42"
                resultado = restaurar.restaurar(
                    artefato["id"], container_destino=CONTAINER_SANDBOX,
                    banco_destino=DESTINO, usuario_destino="sandbox", confirmacao=DESTINO,
                )
                consulta = "SELECT id, valor, COALESCE(nota, '<nulo>') FROM valores ORDER BY id"
                assert sql(DESTINO, consulta) == sql(ORIGEM, consulta)
                assert sql(DESTINO, "SELECT count(*) FROM vazio") == "0"
                assert sql(DESTINO, "SELECT to_regclass('preservar') IS NULL") == "t"
                assert resultado["tabelas"] == {"valores": 2, "arquivo.valores": 1, "vazio": 0}
                seguranca = Path(resultado["dump_de_seguranca"])
                assert seguranca.is_file() and seguranca.stat().st_size > 0
                sql(DESTINO, "UPDATE valores SET valor = 7 WHERE id = 1")
                restaurar.restaurar(
                    artefato["id"], container_destino=CONTAINER_SANDBOX,
                    banco_destino=DESTINO, usuario_destino="sandbox", confirmacao=DESTINO,
                )
                assert sql(DESTINO, consulta) == sql(ORIGEM, consulta)
                assert banco.listar_execucoes()[0]["situacao"] == "sucesso"
                assert motor.estado_container(CONTAINER_SANDBOX) == (True, True)
                conferidos = motor.verificar(projeto.slug)
                assert conferidos["corrompidos"] == 1 and conferidos["nao_verificados"] == 0
                with patch.object(cli, "por_slug", return_value=projeto):
                    assert cli.main(["ensaio", "--projeto", projeto.slug]) == 0
                assert "ensaio_ensaio_sintetico" not in sql("postgres", "SELECT datname FROM pg_database").splitlines()
                print(json.dumps({
                    "resultado": "aprovado", "linhas_restauradas": sum(resultado["tabelas"].values()),
                    "decimal_e_unicode_preservados": True, "tabela_vazia_preservada": True,
                    "dump_de_seguranca_verificado": True, "reexecucao_restaurou_mesmo_estado": True,
                    "destino_preservado_na_falha": True, "esquemas_distintos_conferidos": True,
                    "ensaio_pela_cli": True, "catalogo_isolado": True,
                    "verificacao_do_acervo": True,
                    "exclusao_entre_processos": True,
                }, ensure_ascii=False))
    finally:
        # Apenas nomes constantes, conferidos como inexistentes antes da criação.
        for nome in reversed(criados):
            sql("postgres", f'DROP DATABASE "{nome}" WITH (FORCE)')


if __name__ == "__main__":
    main()
