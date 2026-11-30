# BackupRestore — guia de trabalho

<!-- comum: início. Cópia de _manutencao/compartilhados/AGENTS-comum.md; mude lá e rode sincronizar.py --aplicar. -->
## Regras comuns aos repositórios

**Escopo.** Confirme o checkout e leia a seção de validação deste projeto.
Em tarefas que cruzam repositórios, confira o guia de cada lado do contrato.
Use a documentação do assunto e o código que implementa a regra para resolver
divergências. Relatórios datados registram o estado observado naquela data.

**Autorização.** Deploy, publicação, qualquer ação no VPS e exclusão de dados,
volumes ou backups (inclusive `docker compose down -v`) exigem o sim do
mantenedor. Decida os detalhes técnicos reversíveis dentro do pedido.

**Entrega.** Valide o bloco de trabalho pela seção “Validação”. O fluxo habitual
é commit no `main` e push direto quando o repositório tem remoto autorizado.
Respeite pedidos de revisão local e a distribuição definida pelo projeto.
Preserve o histórico publicado, sem push forçado nem rebase do `main` publicado.
Onde houver CI, ela informa o resultado após o push. Investigue falhas.
Onde houver Dependabot, as propostas seguem por PR com
merge manual. Informe o comando executado, o resultado e o que ficou sem validar.

**Dados e dependências.** Identifique a origem dos dados e o alvo da operação.
Só trate como descartável o ambiente de teste identificado pelo projeto.
Guarde segredos fora do Git. Preserve o sigilo em documentos, código, imagens,
logs, diffs e relatórios.
Ao ampliar a faixa de uma dependência, preserve o piso verificado até haver
evidência de incompatibilidade.
Diante de alerta, confira a versão efetivamente resolvida no lock ou nas
constraints. Atualize e valide no ambiente do projeto. Registre motivo e data
de qualquer exceção.

**Testes.** Consulte `docs/TESTES.md` onde existir. Se um teste falhar, confronte
o resultado com o contrato e corrija o código, o teste ou o ambiente conforme a
causa. Execute em sequência as verificações que recriam o mesmo banco ou serviço.

**Manutenção dos guias.** Edite a fonte canônica dos arquivos compartilhados e
use o procedimento de conferência e aplicação em
`_manutencao/compartilhados/README.md`. No guia local, registre limites,
armadilhas, comandos e decisões próprias. Uma decisão com alternativas cabe
em ADR com a linha `Estado:`. O sincronizador limita a parte local a 900 palavras.
<!-- comum: fim -->

## O sistema

Roda no host Windows e coordena backup e ensaio de restauração dos projetos
web locais, além de buscar e catalogar os dumps que o VPS produz sozinho
(Camada 2). Não é containerizado porque isso exigiria dar a um
contêiner acesso privilegiado ao daemon Docker.

- `README.md`: instalação, operação e formato dos artefatos;
- `RESTAURAR.md`: recuperação manual e limites do backup;
- `projetos.py`: os projetos (locais e de origem VPS, campos `ambiente` e
  `servidor`) e os contêineres protegidos;
- `motor.py` e `restaurar.py`: contratos de integridade e restauração locais;
- `reconstruir.py`: recria o catálogo a partir dos manifestos, relendo cada
  artefato; simula por padrão;
- `vps.py`: busca, verifica e cataloga dumps e cópias de volume dos VPS por
  SSH, através de um agente restrito no servidor
  (`listar`/`enviar`/`apagar`/`estado`). Nunca dispara `pg_dump` remoto nem
  toca em contêiner de produção.

O runtime é Python 3.15 no `.venv`; `iniciar.bat` escolhe, nesta ordem,
`BACKUPRESTORE_PYTHON`, `.venv\Scripts\python.exe` e o wrapper
`%LOCALAPPDATA%\Python\bin\python.cmd` (nunca o alias da Microsoft Store). Se o
runtime faltar, diagnostique e proponha instalação reproduzível; não instale
nada em silêncio no host.

## Validação

```powershell
.\scripts\quality.ps1
& .\.venv\Scripts\python.exe cli.py verificar
& .\.venv\Scripts\python.exe cli.py ensaio --projeto <slug>
```

O script (suíte `quality` e `audit`, passos em `scripts/quality.passos`) roda
antes de todo commit de código; `verificar` e `ensaio`, conforme a mudança:

- Catálogo e regras puras: a suíte basta.
- Testes de interface que gravam usam catálogo, configuração e artefatos
  sintéticos isolados. Para exercitar o motor e restaurar com dados de teste,
  use o ensaio `tests/ensaio_sintetico.py` do README no `backuprestore-sandbox`.
- Backup, retenção, restauração ou seleção de alvo: a suíte, `verificar` e ao
  menos um `ensaio` real no sandbox. Mock não substitui o ensaio; testes
  pequenos protegem seleção de alvo, bloqueios, retenção e falhas antes dele.
- Sandbox: `docker compose -f compose.yaml config --quiet`, subir, esperar o
  health check e descartar só o volume do sandbox.
- Só documentação: confira links, comandos e o fluxo afetado, e rode
  a conferência em Docker do guia de arquivos compartilhados.

## Contratos que toda mudança preserva

Em `motor.py`, `restaurar.py`, `banco.py`, `projetos.py` e `vps.py`:

1. Artefato nasce em diretório temporário e só ganha o nome final por troca
   atômica, depois de verificado.
2. Dump, ZIP e cópia de volume são relidos; código de saída zero não basta.
3. Retenção só depois de existir substituto válido, e nunca remove o último
   artefato válido de um tipo.
4. O estado original do contêiner volta em `finally`, inclusive em falha.
5. Restauração começa por dump de segurança verificado do destino.
6. O nome do banco é confirmado, e só `backuprestore-sandbox` pode ser destino
   de restauração automática, sem flag de bypass.
7. SHA-256, tamanho e origem continuam verificáveis pelo catálogo.

A raiz de backup e o seu limite são definidos só pelo operador no host
(`cli.py configurar-raiz` ou `BACKUPRESTORE_RAIZ_PERMITIDA`); a interface em
`127.0.0.1` só os lê. Caminho relativo do catálogo se resolve e se confirma sob
a raiz antes de ler, remover ou restaurar. `down -v` só no Compose descartável
`compose.yaml`, depois de confirmar o nome do projeto Compose.

Segredos, certificados e arquivos ignorados não entram no ZIP de código sem
uma estratégia aprovada de cifra, acesso e recuperação. Mudança de formato do
catálogo ou do artefato precisa de compatibilidade, migração ou rollback
explícito, e README/RESTAURAR acompanham quando operação ou recuperação mudam.
