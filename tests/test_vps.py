from __future__ import annotations

import dataclasses
import datetime
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from argparse import Namespace
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import banco
import cli
import configuracao
import motor
import vps
from projetos import CONTAINER_SANDBOX, PROJETOS, por_slug
from tests.test_volume import COPIA_BOA

PROJETO_VPS = next(p for p in PROJETOS if p.ambiente == "vps")
PROJETO_LOCAL = next(p for p in PROJETOS if p.ambiente == "local")
WEALTHFOLIO = por_slug("wealthfolio_teste_vps")

ALVO = {"host": "vps.exemplo", "usuario": "ubuntu", "chave": "/chave"}


@contextmanager
def _ambiente_raiz(diretorio: str):
    """Isola raiz de backup e configuração local num diretório temporário —
    sem isto, `raiz_backup()` lê o `configuracao.local.json` real deste PC
    (já configurado por `cli.py configurar-raiz`) e o env var abaixo nunca
    vence, porque a chave do arquivo tem prioridade."""
    raiz = Path(diretorio, "backups")
    with (
        patch.object(configuracao, "ARQUIVO_CONFIGURACAO", str(Path(diretorio, "config.json"))),
        patch.dict(
            os.environ,
            {
                configuracao.VARIAVEL_RAIZ_PERMITIDA: str(raiz),
                "BACKUPRESTORE_RAIZ_BACKUP": str(raiz),
            },
            clear=False,
        ),
    ):
        yield


class ListagemRemotaTests(unittest.TestCase):
    def test_parseia_linha_valida(self) -> None:
        nome = f"{PROJETO_VPS.slug_servidor}_banco_20260820_040329.dump"
        linha = (
            f"{PROJETO_VPS.slug_servidor}/{nome} 41264 "
            "3f9124a1efe188c1a82aa5bc609253d42b0d84fe37cc9be7946d86b86273a688\n"
        )
        processo = subprocess.CompletedProcess(args=[], returncode=0, stdout=linha.encode(), stderr=b"")
        with patch.object(vps, "_ssh", return_value=processo):
            dumps = vps.listar_remoto(ALVO)
        self.assertEqual(len(dumps), 1)
        self.assertEqual(dumps[0].slug_servidor, PROJETO_VPS.slug_servidor)
        self.assertEqual(dumps[0].arquivo, nome)
        self.assertEqual(dumps[0].bytes, 41264)
        self.assertEqual(dumps[0].carimbo, "20260820_040329")

    def test_parseia_copia_de_volume(self) -> None:
        nome = "wealthfolio_teste_volume_20261002_060000.tar.gz"
        linha = f"wealthfolio_teste/{nome} 5120 " + "b" * 64 + "\n"
        processo = subprocess.CompletedProcess(args=[], returncode=0, stdout=linha.encode(), stderr=b"")
        with patch.object(vps, "_ssh", return_value=processo):
            dumps = vps.listar_remoto(ALVO)
        self.assertEqual(dumps[0].tipo, "volume")
        self.assertEqual(dumps[0].arquivo, nome)
        self.assertEqual(dumps[0].caminho_remoto, f"wealthfolio_teste/{nome}")
        self.assertEqual(dumps[0].carimbo, "20261002_060000")

    def test_tipo_e_extensao_trocados_sao_recusados(self) -> None:
        for nome in ("x/x_volume_20261002_060000.dump", "x/x_banco_20261002_060000.tar.gz"):
            processo = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=f"{nome} 1 {'a' * 64}\n".encode(), stderr=b""
            )
            with (
                self.subTest(nome=nome),
                patch.object(vps, "_ssh", return_value=processo),
                self.assertRaises(vps.FalhaDeSincronizacao),
            ):
                vps.listar_remoto(ALVO)

    def test_pede_ao_agente_tambem_as_copias_de_volume(self) -> None:
        """`listar` sozinho devolve só os dumps, para não derrubar o cliente
        antigo; quem sabe ler volume pede `listar tudo`. É o contrato com
        `_manutencao/vps/backup-agent.sh`."""
        vazio = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")
        with patch.object(vps, "_ssh", return_value=vazio) as ssh:
            vps.listar_remoto(ALVO)
        ssh.assert_called_once_with(ALVO, "listar tudo")

    def test_linha_mal_formada_e_recusada(self) -> None:
        processo = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"isso nao e uma linha valida\n", stderr=b""
        )
        with patch.object(vps, "_ssh", return_value=processo):
            with self.assertRaises(vps.FalhaDeSincronizacao):
                vps.listar_remoto(ALVO)

    def test_listar_com_erro_ssh_e_recusado(self) -> None:
        processo = subprocess.CompletedProcess(
            args=[], returncode=255, stdout=b"", stderr=b"Connection refused\n"
        )
        with patch.object(vps, "_ssh", return_value=processo):
            with self.assertRaises(vps.FalhaDeSincronizacao):
                vps.listar_remoto(ALVO)


class CarimboTests(unittest.TestCase):
    def test_converte_utc_do_servidor_para_local(self) -> None:
        resultado = vps._criado_em_do_carimbo("20260820_060015")
        esperado_utc = datetime.datetime(2026, 8, 20, 6, 0, 15, tzinfo=datetime.timezone.utc)
        esperado = esperado_utc.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
        self.assertEqual(resultado, esperado)


class ApagarRemotoTests(unittest.TestCase):
    def _dump(self) -> vps.DumpRemoto:
        return vps.DumpRemoto(
            slug_servidor="x", arquivo="x_banco_20260819_000000.dump",
            caminho_remoto="x/x_banco_20260819_000000.dump", bytes=1, sha256="a" * 64,
            carimbo="20260819_000000",
        )

    def test_sucesso(self) -> None:
        processo = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"apagado: x\n", stderr=b"")
        with patch.object(vps, "_ssh", return_value=processo):
            self.assertEqual(vps._apagar_remoto(ALVO, self._dump()), "apagado")

    def test_recusa_por_ser_o_mais_recente_e_mantido(self) -> None:
        processo = subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"",
            stderr="ERRO: recusado: é o dump mais recente de x\n".encode("utf-8"),
        )
        with patch.object(vps, "_ssh", return_value=processo):
            self.assertEqual(vps._apagar_remoto(ALVO, self._dump()), "mantido")

    def test_recusa_da_copia_de_volume_mais_recente_e_mantido(self) -> None:
        processo = subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"",
            stderr="ERRO: recusado: é a cópia de volume mais recente de x\n".encode("utf-8"),
        )
        with patch.object(vps, "_ssh", return_value=processo):
            self.assertEqual(vps._apagar_remoto(ALVO, self._dump()), "mantido")

    def test_outra_falha_vira_aviso_nao_erro(self) -> None:
        processo = subprocess.CompletedProcess(
            args=[], returncode=255, stdout=b"", stderr=b"Connection timed out\n"
        )
        with patch.object(vps, "_ssh", return_value=processo):
            marca = vps._apagar_remoto(ALVO, self._dump())
        self.assertTrue(marca.startswith("aviso:"))

    def test_estouro_de_tempo_vira_aviso_e_nao_levanta(self) -> None:
        """A travada de rede que custou a cópia local de três dias: o
        `apagar` não respondia e a exceção derrubava o projeto inteiro."""
        with patch.object(vps, "_ssh", side_effect=vps.FalhaDeSincronizacao("não respondeu")):
            marca = vps._apagar_remoto(ALVO, self._dump())
        self.assertTrue(marca.startswith("aviso:"))


class SshTests(unittest.TestCase):
    def test_estouro_de_tempo_vira_falha_de_sincronizacao(self) -> None:
        """`TimeoutExpired` cru sobe até `sincronizar_projeto` e aborta tudo;
        traduzido, cada chamador decide o que fazer com ele."""
        with patch.object(
            motor, "_rodar", side_effect=subprocess.TimeoutExpired(cmd="ssh", timeout=60)
        ):
            with self.assertRaises(vps.FalhaDeSincronizacao) as capturado:
                vps._ssh(ALVO, "apagar x/x_banco_20260819_000000.dump")
        self.assertIn("60s", str(capturado.exception))


class VerificarNoSandboxTests(unittest.TestCase):
    """Duas causas diferentes não podem virar a mesma recusa.

    `motor.estado_container` devolve (False, False) para contêiner ausente e
    para daemon que não responde. Em 09/11/2026 uma rodada de recuperação (a
    tarefa das 03:30 correndo no retorno da máquina, junto com a subida do
    Docker Desktop) reprovou um dump com "sandbox não existe" — e o mesmo
    sandbox releu outro dump com sucesso 18 s depois. A recusa mandava recriar
    um contêiner que estava no lugar, então o que estes testes protegem é
    *qual* causa é relatada, não a redação dela.
    """

    def test_recusa_se_sandbox_nao_existe(self) -> None:
        with (
            patch.object(motor, "docker_disponivel", return_value=True),
            patch.object(motor, "estado_container", return_value=(False, False)),
        ):
            with self.assertRaises(vps.FalhaDeSincronizacao) as contexto:
                vps.verificar_dump_no_sandbox("/tmp/algum.dump")
        self.assertIn("compose", str(contexto.exception), "não diz como criar o sandbox")

    def test_daemon_que_nao_responde_nao_e_relatado_como_sandbox_ausente(self) -> None:
        with (
            patch.object(motor, "docker_disponivel", return_value=False),
            patch.object(motor, "esperar_docker", return_value=False),
            patch.object(motor, "estado_container") as estado,
        ):
            with self.assertRaises(vps.FalhaDeSincronizacao) as contexto:
                vps.verificar_dump_no_sandbox("/tmp/algum.dump")
        mensagem = str(contexto.exception)
        self.assertIn("Docker", mensagem)
        self.assertNotIn("compose", mensagem, "mandou recriar um sandbox que pode existir")
        estado.assert_not_called()

    def test_espera_o_daemon_e_segue_quando_ele_sobe(self) -> None:
        """O caso de 09/11: o daemon ainda não respondia, mas respondeu."""
        with tempfile.TemporaryDirectory() as diretorio:
            caminho = Path(diretorio, "x.dump")
            caminho.write_bytes(b"conteudo")
            with (
                patch.object(motor, "docker_disponivel", return_value=False),
                patch.object(motor, "esperar_docker", return_value=True) as esperar,
                patch.object(motor, "estado_container", return_value=(True, True)),
                patch.object(motor, "_rodar") as rodar,
            ):
                rodar.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=b"", stderr=b""
                )
                vps.verificar_dump_no_sandbox(str(caminho))
            esperar.assert_called_once()

    def test_rele_todo_dump_sem_aplicar_sql_no_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as diretorio:
            caminho = Path(diretorio, "x.dump")
            caminho.write_bytes(b"conteudo")
            with (
                patch.object(motor, "docker_disponivel", return_value=True),
                patch.object(motor, "estado_container", return_value=(True, True)),
                patch.object(motor, "_rodar") as rodar,
            ):
                rodar.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=b"", stderr=b""
                )
                vps.verificar_dump_no_sandbox(str(caminho))
            comando = rodar.call_args.args[0]
        self.assertEqual(comando, ["docker", "exec", "-i", CONTAINER_SANDBOX, "pg_restore", "--file=/dev/null"])


class EsperarDockerTests(unittest.TestCase):
    def test_devolve_verdadeiro_assim_que_o_daemon_responde(self) -> None:
        respostas = [False, False, True]
        with (
            patch.object(motor, "docker_disponivel", side_effect=respostas),
            patch.object(motor.time, "sleep") as dormir,
        ):
            self.assertTrue(motor.esperar_docker(segundos=90))
        self.assertEqual(dormir.call_count, 2, "dormiu depois de o daemon já responder")

    def test_desiste_dentro_da_janela_em_vez_de_esperar_para_sempre(self) -> None:
        """O teto é tempo de parede: sondagem lenta não estica a espera."""
        agora = [0.0]

        def _monotonic() -> float:
            return agora[0]

        def _nunca() -> bool:
            agora[0] += 7.0  # sondagem lenta, como um `docker version` no limite
            return False

        with (
            patch.object(motor, "docker_disponivel", side_effect=_nunca),
            patch.object(motor.time, "monotonic", side_effect=_monotonic),
            patch.object(motor.time, "sleep"),
        ):
            self.assertFalse(motor.esperar_docker(segundos=30))
        self.assertLessEqual(agora[0], 37.0, "passou do teto de tempo pedido")


class BuscarECatalogarTests(unittest.TestCase):
    def test_sucesso_grava_artefato_com_carimbo_do_servidor(self) -> None:
        conteudo = b"conteudo-fake-do-dump"
        sha256 = hashlib.sha256(conteudo).hexdigest()
        nome = f"{PROJETO_VPS.slug_servidor}_banco_20260819_235959.dump"
        dump = vps.DumpRemoto(
            slug_servidor=PROJETO_VPS.slug_servidor, arquivo=nome,
            caminho_remoto=f"{PROJETO_VPS.slug_servidor}/{nome}",
            bytes=len(conteudo), sha256=sha256, carimbo="20260819_235959",
        )

        def _enviar_fake(alvo, dump_arg, destino):
            Path(destino).write_bytes(conteudo)

        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            with (
                patch.object(vps, "enviar_remoto", side_effect=_enviar_fake) as enviar,
                patch.object(vps, "verificar_dump_no_sandbox") as verificar,
                patch.object(banco, "registrar_artefato", return_value=1) as registrar,
                patch.object(banco, "registrar_evento"),
            ):
                ok = vps._buscar_e_catalogar(PROJETO_VPS, ALVO, dump, execucao_id=42)
            caminho_final = configuracao.caminho_sob_raiz("projects", PROJETO_VPS.slug, "banco", nome)

            self.assertTrue(ok)
            self.assertTrue(os.path.exists(caminho_final))
            self.assertFalse(os.path.exists(caminho_final + ".tmp"))

        enviar.assert_called_once()
        verificar.assert_called_once()
        registrar.assert_called_once()
        kwargs = registrar.call_args.kwargs
        self.assertEqual(kwargs["projeto"], PROJETO_VPS.slug)
        self.assertEqual(kwargs["sha256"], sha256)
        self.assertEqual(kwargs["bytes_"], len(conteudo))
        self.assertEqual(kwargs["criado_em"], vps._criado_em_do_carimbo("20260819_235959"))

    def test_sha256_incompativel_e_reprovado_sem_promover(self) -> None:
        dump = vps.DumpRemoto(
            slug_servidor=PROJETO_VPS.slug_servidor, arquivo="x_banco_20260819_000000.dump",
            caminho_remoto="x/x_banco_20260819_000000.dump", bytes=4, sha256="0" * 64,
            carimbo="20260819_000000",
        )

        def _enviar_fake(alvo, dump_arg, destino):
            Path(destino).write_bytes(b"nope")

        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            with (
                patch.object(vps, "enviar_remoto", side_effect=_enviar_fake),
                patch.object(vps, "verificar_dump_no_sandbox") as verificar,
                patch.object(banco, "registrar_artefato") as registrar,
                patch.object(banco, "registrar_evento") as evento,
            ):
                ok = vps._buscar_e_catalogar(PROJETO_VPS, ALVO, dump, execucao_id=42)
            caminho_final = configuracao.caminho_sob_raiz(
                "projects", PROJETO_VPS.slug, "banco", dump.arquivo
            )
            self.assertFalse(ok)
            self.assertFalse(os.path.exists(caminho_final))

        verificar.assert_not_called()
        registrar.assert_not_called()
        evento.assert_called_once()

    def test_reprovado_no_sandbox_nao_promove(self) -> None:
        conteudo = b"conteudo"
        sha256 = hashlib.sha256(conteudo).hexdigest()
        dump = vps.DumpRemoto(
            slug_servidor=PROJETO_VPS.slug_servidor, arquivo="y_banco_20260819_000000.dump",
            caminho_remoto="y/y_banco_20260819_000000.dump", bytes=len(conteudo), sha256=sha256,
            carimbo="20260819_000000",
        )

        def _enviar_fake(alvo, dump_arg, destino):
            Path(destino).write_bytes(conteudo)

        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            with (
                patch.object(vps, "enviar_remoto", side_effect=_enviar_fake),
                patch.object(
                    vps, "verificar_dump_no_sandbox",
                    side_effect=vps.FalhaDeSincronizacao("reprovado"),
                ),
                patch.object(banco, "registrar_artefato") as registrar,
                patch.object(banco, "registrar_evento") as evento,
            ):
                ok = vps._buscar_e_catalogar(PROJETO_VPS, ALVO, dump, execucao_id=42)
            caminho_final = configuracao.caminho_sob_raiz(
                "projects", PROJETO_VPS.slug, "banco", dump.arquivo
            )
            self.assertFalse(ok)
            self.assertFalse(os.path.exists(caminho_final))

        registrar.assert_not_called()
        evento.assert_called_once()


NOME_COPIA = "wealthfolio_teste_volume_20261002_060000.tar.gz"


class BuscarCopiaDeVolumeTests(unittest.TestCase):
    def _copia(self, conteudo: bytes) -> vps.DumpRemoto:
        return vps.DumpRemoto(
            slug_servidor="wealthfolio_teste", arquivo=NOME_COPIA,
            caminho_remoto=f"wealthfolio_teste/{NOME_COPIA}", bytes=len(conteudo),
            sha256=hashlib.sha256(conteudo).hexdigest(), carimbo="20261002_060000",
            tipo="volume",
        )

    def _buscar(self, diretorio: str, conteudo: bytes):
        copia = self._copia(conteudo)

        def _enviar_fake(alvo, dump_arg, destino):
            Path(destino).write_bytes(conteudo)

        with (
            patch.object(vps, "enviar_remoto", side_effect=_enviar_fake),
            patch.object(
                vps, "verificar_dump_no_sandbox",
                side_effect=AssertionError("cópia de volume não passa pelo pg_restore"),
            ),
            patch.object(banco, "registrar_artefato", return_value=1) as registrar,
            patch.object(banco, "registrar_evento") as evento,
        ):
            ok = vps._buscar_e_catalogar(WEALTHFOLIO, ALVO, copia, execucao_id=9)
        final = Path(diretorio, "backups", "projects", WEALTHFOLIO.slug, "volume", NOME_COPIA)
        return ok, final, registrar, evento

    def test_copia_integra_e_catalogada_como_volume_sem_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            ok, final, registrar, _ = self._buscar(diretorio, COPIA_BOA)
            self.assertTrue(ok)
            self.assertTrue(final.exists(), "fica em projects/<slug>/volume/")
            manifesto = json.loads(
                final.with_name(final.name + ".manifest.json").read_text(encoding="utf-8")
            )
        self.assertEqual(manifesto["tipo"], "volume")
        self.assertEqual(registrar.call_args.kwargs["tipo"], "volume")
        self.assertEqual(registrar.call_args.kwargs["projeto"], WEALTHFOLIO.slug)

    def test_nova_tentativa_ignora_manifesto_temporario_de_queda_anterior(self) -> None:
        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            pasta = Path(diretorio, "backups", "projects", WEALTHFOLIO.slug, "volume")
            pasta.mkdir(parents=True)
            sobra = pasta / (NOME_COPIA + ".manifest.json.tmp")
            sobra.write_text("manifesto interrompido", encoding="utf-8")
            ok, final, _registrar, _evento = self._buscar(diretorio, COPIA_BOA)
            self.assertTrue(ok)
            self.assertTrue(final.is_file())
            self.assertTrue(sobra.is_file())

    def test_copia_que_nao_se_le_ate_o_fim_nao_entra(self) -> None:
        cortada = COPIA_BOA[: len(COPIA_BOA) // 2]
        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            ok, final, registrar, evento = self._buscar(diretorio, cortada)
            self.assertFalse(ok)
            self.assertFalse(final.exists())
            self.assertEqual(list(Path(diretorio, "backups", "temp").glob("*.tmp")), [])
        registrar.assert_not_called()
        self.assertEqual(evento.call_args.args[0], "sincronizacao.reprovado")


class SincronizarProjetoTests(unittest.TestCase):
    def setUp(self) -> None:
        pasta = tempfile.TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        controle = patch.object(banco, "CAMINHO_CATALOGO", str(Path(pasta.name) / "catalogo.sqlite3"))
        controle.start()
        self.addCleanup(controle.stop)
        # Estes testes simulam o catálogo função a função. A retenção real leria
        # (e poderia alterar) o `catalogo.sqlite3` deste PC, ou falharia onde
        # ele não existe (CI); ela é coberta em RetencaoNaSincronizacaoTests.
        parada = patch.object(motor, "aplicar_retencao", return_value=0)
        parada.start()
        self.addCleanup(parada.stop)

    def test_recusa_projeto_local_e_fecha_execucao(self) -> None:
        with (
            patch.object(banco, "abrir_execucao", return_value=999) as abrir,
            patch.object(banco, "fechar_execucao") as fechar,
            patch.object(banco, "registrar_evento") as registrar,
            patch.object(vps, "_alvo_configurado") as alvo_configurado,
        ):
            with self.assertRaises(vps.FalhaDeSincronizacao):
                vps.sincronizar_projeto(PROJETO_LOCAL)
        abrir.assert_called_once_with(PROJETO_LOCAL.slug, "sincronizacao")
        fechar.assert_called_once()
        registrar.assert_called_once()
        alvo_configurado.assert_not_called()

    def test_vps_nao_configurado_fecha_execucao_como_falha(self) -> None:
        with (
            patch.object(banco, "abrir_execucao", return_value=999),
            patch.object(banco, "fechar_execucao") as fechar,
            patch.object(banco, "registrar_evento"),
            patch.object(
                vps, "_alvo_configurado",
                side_effect=vps.FalhaDeSincronizacao("VPS não configurado"),
            ),
        ):
            with self.assertRaises(vps.FalhaDeSincronizacao):
                vps.sincronizar_projeto(PROJETO_VPS)
        fechar.assert_called_once_with(999, "falha", "VPS não configurado")

    def test_cada_projeto_busca_no_proprio_servidor(self) -> None:
        # Um projeto pode vir de outro VPS: sincronizar tem de pedir o alvo do
        # servidor do projeto, e não sempre o principal.
        portal = dataclasses.replace(PROJETO_VPS, slug="outro_vps", servidor="portal")
        vazio = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")
        for projeto in (PROJETO_VPS, portal):
            with (
                self.subTest(projeto=projeto.slug),
                patch.object(banco, "abrir_execucao", return_value=999),
                patch.object(banco, "fechar_execucao"),
                patch.object(banco, "registrar_evento"),
                patch.object(banco, "marcar_fase"),
                patch.object(vps, "_alvo_configurado", return_value=ALVO) as alvo_configurado,
                patch.object(vps, "_ssh", return_value=vazio),
            ):
                vps.sincronizar_projeto(projeto)
                alvo_configurado.assert_called_once_with(projeto.servidor)
        self.assertEqual(PROJETO_VPS.servidor, "principal")
        self.assertEqual(portal.servidor, "portal")

    def test_servidor_nao_configurado_diz_como_configurar(self) -> None:
        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            with self.assertRaises(vps.FalhaDeSincronizacao) as contexto:
                vps._alvo_configurado("portal")
        self.assertIn("--servidor portal", str(contexto.exception))

    def test_dump_ja_existente_pula_busca_mas_tenta_apagar(self) -> None:
        nome = f"{PROJETO_VPS.slug_servidor}_banco_20260819_000000.dump"
        conteudo = b"ja-esta-aqui"
        digest = hashlib.sha256(conteudo).hexdigest()
        linha = f"{PROJETO_VPS.slug_servidor}/{nome} {len(conteudo)} {digest}"
        listar_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=(linha + "\n").encode(), stderr=b""
        )
        apagar_proc = subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"",
            stderr="ERRO: recusado: é o dump mais recente de x\n".encode("utf-8"),
        )

        def _ssh_fake(alvo, comando, **kwargs):
            if comando.split()[0] == "listar":  # o agente decide pelo verbo
                return listar_proc
            if comando.startswith("apagar "):
                return apagar_proc
            raise AssertionError(f"não deveria buscar — o dump já existe local: {comando!r}")

        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            caminho = configuracao.caminho_sob_raiz("projects", PROJETO_VPS.slug, "banco", nome)
            os.makedirs(os.path.dirname(caminho), exist_ok=True)
            Path(caminho).write_bytes(conteudo)
            banco.criar_tabelas()
            banco.registrar_artefato(projeto=PROJETO_VPS.slug, tipo="banco",
                caminho_relativo=motor._relativo(caminho), bytes_=len(conteudo),
                sha256=digest, duracao_ms=1, execucao_id=None)

            with (
                patch.object(vps, "_ssh", side_effect=_ssh_fake),
                patch.object(vps, "_alvo_configurado", return_value=ALVO),
                patch.object(banco, "abrir_execucao", return_value=1),
                patch.object(banco, "marcar_fase"),
                patch.object(banco, "fechar_execucao") as fechar,
                patch.object(banco, "registrar_evento"),
            ):
                resultado = vps.sincronizar_projeto(PROJETO_VPS)

        self.assertEqual(resultado.ja_existentes, 1)
        self.assertEqual(resultado.buscados, 0)
        self.assertEqual(resultado.mantidos, 1)
        fechar.assert_called_once_with(1, "sucesso")

    def test_copia_existente_sem_catalogo_ou_adulterada_nao_libera_apagar_remoto(self) -> None:
        nome = f"{PROJETO_VPS.slug_servidor}_banco_20260819_000000.dump"
        conteudo = b"dump original"
        digest = hashlib.sha256(conteudo).hexdigest()
        dump = vps.DumpRemoto(PROJETO_VPS.slug_servidor, nome,
            f"{PROJETO_VPS.slug_servidor}/{nome}", len(conteudo), digest, "20260819_000000")
        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            caminho = Path(configuracao.caminho_sob_raiz("projects", PROJETO_VPS.slug, "banco", nome))
            caminho.parent.mkdir(parents=True)
            caminho.write_bytes(conteudo)
            banco.criar_tabelas()
            with (
                patch.object(vps, "listar_remoto", return_value=[dump]),
                patch.object(vps, "_alvo_configurado", return_value=ALVO),
                patch.object(vps, "_apagar_remoto") as apagar,
            ):
                self.assertEqual(vps.sincronizar_projeto(PROJETO_VPS).reprovados, 1)
                apagar.assert_not_called()
                banco.registrar_artefato(projeto=PROJETO_VPS.slug, tipo="banco",
                    caminho_relativo=motor._relativo(str(caminho)), bytes_=len(conteudo),
                    sha256=digest, duracao_ms=1, execucao_id=None)
                caminho.write_bytes(b"dump alterado!")  # mesmo tamanho, hash diferente
                self.assertEqual(vps.sincronizar_projeto(PROJETO_VPS).reprovados, 1)
                apagar.assert_not_called()

    def test_apagar_que_nao_responde_nao_impede_os_dumps_seguintes(self) -> None:
        """A regressão que custou dados: a limpeza do servidor é higiene, a
        busca é a proteção. Uma falhando não pode levar a outra junto."""
        nomes = [
            f"{PROJETO_VPS.slug_servidor}_banco_2026081{n}_000000.dump" for n in (8, 9)
        ]
        conteudo = b"ja-esta-aqui"
        digest = hashlib.sha256(conteudo).hexdigest()
        linhas = "".join(
            f"{PROJETO_VPS.slug_servidor}/{nome} {len(conteudo)} {digest}\n" for nome in nomes
        )
        listar_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=linhas.encode(), stderr=b""
        )
        apagado_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"apagado: x\n", stderr=b""
        )
        pedidos: list[str] = []

        def _ssh_fake(alvo, comando, **kwargs):
            if comando.split()[0] == "listar":  # o agente decide pelo verbo
                return listar_proc
            if comando.startswith("apagar "):
                pedidos.append(comando)
                if nomes[0] in comando:
                    raise vps.FalhaDeSincronizacao("o servidor não respondeu")
                return apagado_proc
            raise AssertionError(f"não deveria buscar — os dumps já existem: {comando!r}")

        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            pasta_banco = Path(diretorio, "backups", "projects", PROJETO_VPS.slug, "banco")
            pasta_banco.mkdir(parents=True)
            banco.criar_tabelas()
            for nome in nomes:
                caminho = pasta_banco / nome
                caminho.write_bytes(conteudo)
                banco.registrar_artefato(projeto=PROJETO_VPS.slug, tipo="banco",
                    caminho_relativo=motor._relativo(str(caminho)), bytes_=len(conteudo),
                    sha256=digest, duracao_ms=1, execucao_id=None)

            with (
                patch.object(vps, "_ssh", side_effect=_ssh_fake),
                patch.object(vps, "_alvo_configurado", return_value=ALVO),
                patch.object(banco, "abrir_execucao", return_value=1),
                patch.object(banco, "marcar_fase"),
                patch.object(banco, "fechar_execucao") as fechar,
                patch.object(banco, "registrar_evento"),
            ):
                resultado = vps.sincronizar_projeto(PROJETO_VPS)

        self.assertEqual(len(pedidos), 2, "o segundo dump nem chegou a ser tentado")
        self.assertEqual(resultado.ja_existentes, 2)
        self.assertEqual(resultado.apagados, 1)
        self.assertEqual(len(resultado.avisos), 1)
        fechar.assert_called_once_with(1, "sucesso")

    def _sincronizar_com_listagem(self, listagem: str):
        """Roda `sincronizar_projeto` contra um agente que só responde `listar`."""
        listar_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=listagem.encode(), stderr=b""
        )

        def _ssh_fake(alvo, comando, **kwargs):
            if comando.split()[0] == "listar":
                return listar_proc
            raise AssertionError(f"nada deste projeto para buscar ou apagar: {comando!r}")

        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            with (
                patch.object(vps, "_ssh", side_effect=_ssh_fake),
                patch.object(vps, "_alvo_configurado", return_value=ALVO),
                patch.object(banco, "abrir_execucao", return_value=1),
                patch.object(banco, "marcar_fase"),
                patch.object(banco, "fechar_execucao") as fechar,
                patch.object(banco, "registrar_evento"),
            ):
                resultado = vps.sincronizar_projeto(PROJETO_VPS)
        return resultado, fechar

    def test_linha_estranha_de_outra_pasta_nao_derruba_este_projeto(self) -> None:
        """10/10/2026: a linha abaixo, de um dump manual, derrubou a
        sincronização dos seis projetos do VPS1 de uma vez."""
        resultado, fechar = self._sincronizar_com_listagem(
            "manual/crv_antes_excluir_simulada_20261009_165006.dump 1302390 sem-hash\n"
        )
        self.assertEqual(resultado.reprovados, 0)
        fechar.assert_called_once_with(1, "sucesso")

    def test_linha_estranha_na_pasta_do_proprio_projeto_continua_recusada(self) -> None:
        slug = PROJETO_VPS.slug_servidor
        with self.assertRaises(vps.FalhaDeSincronizacao):
            self._sincronizar_com_listagem(f"{slug}/{slug}_antes_de_mexer.dump 10 sem-hash\n")

    def test_linha_sem_pasta_continua_derrubando_todos(self) -> None:
        with self.assertRaises(vps.FalhaDeSincronizacao):
            self._sincronizar_com_listagem("isso nao e uma linha valida\n")

    def test_sem_hash_e_reprovado_sem_tentar_buscar_ou_apagar(self) -> None:
        nome = f"{PROJETO_VPS.slug_servidor}_banco_20260819_000000.dump"
        linha = f"{PROJETO_VPS.slug_servidor}/{nome} 10 sem-hash"
        listar_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=(linha + "\n").encode(), stderr=b""
        )

        def _ssh_fake(alvo, comando, **kwargs):
            if comando.split()[0] == "listar":  # o agente decide pelo verbo
                return listar_proc
            raise AssertionError(f"não deveria buscar nem apagar um dump sem hash: {comando!r}")

        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            with (
                patch.object(vps, "_ssh", side_effect=_ssh_fake),
                patch.object(vps, "_alvo_configurado", return_value=ALVO),
                patch.object(banco, "abrir_execucao", return_value=1),
                patch.object(banco, "marcar_fase"),
                patch.object(banco, "fechar_execucao") as fechar,
                patch.object(banco, "registrar_evento") as evento,
            ):
                resultado = vps.sincronizar_projeto(PROJETO_VPS)

        self.assertEqual(resultado.reprovados, 1)
        self.assertEqual(resultado.buscados, 0)
        self.assertEqual(resultado.mantidos, 0)
        fechar.assert_called_once_with(
            1,
            "falha",
            "Sincronização incompleta: 1 dump(s) remoto(s) reprovado(s).",
        )
        self.assertEqual(
            [chamada.args[0] for chamada in evento.call_args_list],
            ["sincronizacao.reprovado", "sincronizacao.falha"],
        )

    def test_mistura_sucesso_e_reprovacoes_preserva_contagens_e_fecha_uma_vez(self) -> None:
        dumps = [
            vps.DumpRemoto(
                slug_servidor=PROJETO_VPS.slug_servidor,
                arquivo=f"{PROJETO_VPS.slug_servidor}_banco_202608{dia:02d}_000000.dump",
                caminho_remoto=f"{PROJETO_VPS.slug_servidor}/dump-{dia}",
                bytes=10,
                sha256="a" * 64,
                carimbo=f"202608{dia:02d}_000000",
            )
            for dia in (18, 19, 20)
        ]

        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            with (
                patch.object(vps, "_alvo_configurado", return_value=ALVO),
                patch.object(vps, "listar_remoto", return_value=dumps),
                patch.object(vps, "_buscar_e_catalogar", side_effect=[True, False, False]),
                patch.object(vps, "_apagar_remoto", return_value="mantido") as apagar,
                patch.object(banco, "abrir_execucao", return_value=7),
                patch.object(banco, "marcar_fase"),
                patch.object(banco, "fechar_execucao") as fechar,
                patch.object(banco, "registrar_evento") as evento,
            ):
                resultado = vps.sincronizar_projeto(PROJETO_VPS)

        self.assertEqual(resultado.buscados, 1)
        self.assertEqual(resultado.reprovados, 2)
        self.assertEqual(resultado.mantidos, 1)
        apagar.assert_called_once_with(ALVO, dumps[0])
        fechar.assert_called_once_with(
            7,
            "falha",
            "Sincronização incompleta: 2 dump(s) remoto(s) reprovado(s).",
        )
        eventos_falha = [
            chamada for chamada in evento.call_args_list
            if chamada.args[0] == "sincronizacao.falha"
        ]
        self.assertEqual(len(eventos_falha), 1)


class SincronizarVpsCliTests(unittest.TestCase):
    def test_todos_retorna_um_se_um_projeto_tiver_dump_reprovado(self) -> None:
        projetos = [p for p in PROJETOS if p.ambiente == "vps"][:2]
        resultados = [
            vps.ResultadoSincronizacao(buscados=1),
            vps.ResultadoSincronizacao(buscados=1, reprovados=2),
        ]

        with (
            patch.object(cli, "PROJETOS", projetos),
            patch.object(vps, "sincronizar_projeto", side_effect=resultados),
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            codigo = cli.comando_sincronizar_vps(Namespace(todos=True, projeto=None))

        self.assertEqual(codigo, 1)
        self.assertIn("1 projeto(s) falharam", stderr.getvalue())
        self.assertIn("2 dump(s) remoto(s) reprovado(s)", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()


class TestArgumentoParaOShellRemoto(unittest.TestCase):
    """O `ssh` entrega a string ao shell do outro lado — o escape mora aqui.

    O ponto sensível não é escapar: é escapar **sem mudar o que vai na linha**
    para os nomes legítimos. O agente do VPS quebra `SSH_ORIGINAL_COMMAND` com
    `read -r -a`, que separa em palavras mas não remove aspas; se o escape
    aspasse um nome válido, o agente receberia `'x.dump'` com as aspas
    literais e recusaria todo dump.
    """

    def test_nome_legitimo_atravessa_sem_alteracao(self):
        for nome in (
            "mega_sena/mega_sena_banco_20260820_031500.dump",
            "conforto_termico/conforto_termico_banco_20260101_000000.dump",
            "controle_renda_variavel/controle_renda_variavel_banco_20261231_235959.dump",
        ):
            with self.subTest(nome=nome):
                self.assertEqual(vps._argumento(nome), nome)

    def test_todo_nome_aceito_pelo_padrao_atravessa_sem_alteracao(self):
        # Amarra o escape ao formato que `_PADRAO_LISTAGEM` aceita: enquanto os
        # dois combinarem, o escape é identidade e o agente nunca vê aspas.
        for linha in (
            "x_y/x_y_banco_20260820_031500.dump 123 " + "a" * 64,
            "x_y/x_y_volume_20261002_060000.tar.gz 123 " + "a" * 64,
        ):
            with self.subTest(linha=linha):
                m = vps._PADRAO_LISTAGEM.match(linha)
                self.assertIsNotNone(m)
                caminho = f"{m['slug']}/{m['arquivo']}"
                self.assertEqual(vps._argumento(caminho), caminho)

    def test_metacaractere_de_shell_vira_palavra_literal(self):
        # Nome que só existiria se o servidor tivesse sido comprometido: o
        # `;` não pode encerrar o comando do lado de lá.
        sujo = "mega_sena/x.dump; rm -rf /"
        escapado = vps._argumento(sujo)
        self.assertNotEqual(escapado, sujo)
        self.assertTrue(escapado.startswith("'"))
        self.assertTrue(escapado.endswith("'"))

    def test_aspa_simples_no_nome_nao_escapa_do_escape(self):
        escapado = vps._argumento("a'; rm -rf /; echo '")
        # Reabrir a string com uma aspa própria é o truque clássico; o
        # `shlex.quote` fecha, escapa a aspa e reabre.
        self.assertNotIn("'; rm", escapado.replace("'\"'\"'", ""))


class RetencaoNaSincronizacaoTests(unittest.TestCase):
    """O `retencao` de `projetos.py` precisa valer para projeto de VPS também.

    O defeito que motivou estes testes: `aplicar_retencao` só era chamada no
    backup por contêiner, que ambiente='vps' nunca executa. O limite aparecia
    no painel e não tinha efeito nenhum — em 04/10/2026 o acervo local tinha
    86 dumps de um projeto cujo limite é 14, e cada ciclo acrescentava mais.
    """

    @contextmanager
    def _isolado(self):
        """`_ambiente_raiz` isola a raiz de backup e a configuração, mas **não
        o catálogo**. Sem o patch de `CAMINHO_CATALOGO` abaixo estes testes
        gravam no `catalogo.sqlite3` real deste PC, e aí a retenção decide
        sobre o acervo de verdade — com os caminhos resolvidos sob a raiz
        temporária, ela não acha os arquivos e marca 'removido' artefato que
        continua no disco. Foi o que aconteceu uma vez; daí o patch explícito."""
        with tempfile.TemporaryDirectory() as diretorio, _ambiente_raiz(diretorio):
            with patch.object(
                banco, "CAMINHO_CATALOGO", str(Path(diretorio, "catalogo.sqlite3"))
            ):
                banco.criar_tabelas()
                yield diretorio

    def _cenario(self, diretorio: str, quantidade: int) -> list[str]:
        """Semeia `quantidade` dumps já buscados: em disco e no catálogo, do
        mais antigo para o mais novo, com o carimbo do servidor."""
        pasta = Path(diretorio, "backups", "projects", PROJETO_VPS.slug, "banco")
        pasta.mkdir(parents=True)
        nomes = []
        for dia in range(1, quantidade + 1):
            nome = f"{PROJETO_VPS.slug_servidor}_banco_202609{dia:02d}_000000.dump"
            (pasta / nome).write_bytes(b"dump ja buscado")
            banco.registrar_artefato(
                projeto=PROJETO_VPS.slug, tipo="banco",
                caminho_relativo=f"projects/{PROJETO_VPS.slug}/banco/{nome}",
                bytes_=15, sha256=hashlib.sha256(b"dump ja buscado").hexdigest(), duracao_ms=1, execucao_id=None,
                criado_em=f"2026-09-{dia:02d}T00:00:00",
            )
            nomes.append(nome)
        return nomes

    def _sincronizar(self, nome_remoto: str, *, sem_hash: bool = False):
        """Um ciclo em que o único dump do servidor já existe aqui: nada é
        buscado, então o que sobrar do acervo é efeito só da retenção."""
        sha = "sem-hash" if sem_hash else hashlib.sha256(b"dump ja buscado").hexdigest()
        linha = f"{PROJETO_VPS.slug_servidor}/{nome_remoto} 15 {sha}\n"
        listar_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=linha.encode(), stderr=b""
        )
        apagar_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"mantido: e o mais recente\n", stderr=b""
        )

        def _ssh_fake(alvo, comando, **kwargs):
            if comando.split()[0] == "listar":
                return listar_proc
            if comando.startswith("apagar "):
                return apagar_proc
            raise AssertionError(f"não deveria buscar: {comando!r}")

        with (
            patch.object(vps, "_ssh", side_effect=_ssh_fake),
            patch.object(vps, "_alvo_configurado", return_value=ALVO),
        ):
            return vps.sincronizar_projeto(PROJETO_VPS)

    def _validos(self) -> list[str]:
        return [
            os.path.basename(linha["caminho_relativo"])
            for linha in banco.artefatos_validos(PROJETO_VPS.slug, "banco")
        ]

    def test_excedente_sai_do_disco_e_do_catalogo_do_mais_antigo_para_o_novo(self) -> None:
        limite = PROJETO_VPS.retencao
        with self._isolado() as diretorio:
            nomes = self._cenario(diretorio, limite + 3)

            self._sincronizar(nomes[-1])

            restantes = self._validos()
            pasta = Path(diretorio, "backups", "projects", PROJETO_VPS.slug, "banco")
            em_disco = sorted(p.name for p in pasta.iterdir())

        self.assertEqual(len(restantes), limite, "a retenção não foi aplicada")
        self.assertEqual(sorted(restantes), sorted(nomes[3:]), "saíram os errados")
        self.assertEqual(em_disco, sorted(nomes[3:]), "o catálogo e o disco divergiram")

    def test_arquivo_confirmado_fora_da_janela_nao_autoriza_limpeza(self) -> None:
        with self._isolado() as diretorio:
            nomes = self._cenario(diretorio, PROJETO_VPS.retencao + 2)
            self._sincronizar(nomes[0])
            self.assertEqual(sorted(self._validos()), sorted(nomes))

    def test_acervo_dentro_do_limite_fica_intacto(self) -> None:
        limite = PROJETO_VPS.retencao
        with self._isolado() as diretorio:
            nomes = self._cenario(diretorio, limite)

            self._sincronizar(nomes[-1])

            restantes = self._validos()

        self.assertEqual(sorted(restantes), sorted(nomes))

    def test_dump_reprovado_suspende_a_limpeza(self) -> None:
        """Regra 3 atravessando a rede: sem substituto confiável, não se apaga.

        O servidor não informou SHA-256 do dump novo, então ele não foi
        buscado. Apagar o excedente aqui seria reduzir o acervo numa rodada em
        que a captura do dado falhou.
        """
        limite = PROJETO_VPS.retencao
        with self._isolado() as diretorio:
            self._cenario(diretorio, limite + 3)
            novo = f"{PROJETO_VPS.slug_servidor}_banco_20260930_000000.dump"

            resultado = self._sincronizar(novo, sem_hash=True)

            restantes = self._validos()

        self.assertEqual(resultado.reprovados, 1)
        self.assertEqual(len(restantes), limite + 3, "apagou numa rodada que falhou")
