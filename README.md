# BackupRestore

Backup dos projetos locais e ensaio de restauração em sandbox: dump PostgreSQL
e ZIP de código por projeto, com verificação de integridade. Também busca,
verifica e cataloga os dumps que os VPS de produção já produzem sozinhos
(Camada 2 do backup de produção), e a cópia do diretório de dados do
Wealthfolio, que não tem Postgres — nunca dispara `pg_dump` remoto nem toca em
contêiner de produção.

Roda no host com Python 3.15 e Flask no `.venv`. Não é
containerizado de propósito: é a ferramenta que gerencia os contêineres dos
outros projetos, e colocá-la dentro de um exigiria montar o socket do Docker.

## Ambiente oficial

| Atividade | Ambiente |
| --- | --- |
| Interface, CLI e Agendador de Tarefas | `.venv` local com Python 3.15 |
| Testes, auditoria e sandbox de restauração | Docker Compose |

A compatibilidade mínima fica declarada em `requirements.txt`; a resolução
exata validada (incluindo hashes) fica em `requirements.lock`. Assim, uma
instalação reproduz a versão testada em vez de aceitar silenciosamente uma
atualização nova dentro da faixa. Atualizações continuam deliberadas: altere a
faixa quando necessário, regenere o lock e valide os artefatos e o ensaio de
restauração.

**Dependência única: Flask.** Todo o resto é biblioteca padrão. A faixa
compatível está em `requirements.txt` e o lock instalado está em
`requirements.lock`; prepare o runtime explicitamente com:

```powershell
uv venv --python 3.15 .venv
uv pip install --python .venv\Scripts\python.exe --require-hashes -r requirements.lock
```

Para atualizar deliberadamente a resolução, com Python 3.15 e sem mudar a
faixa de compatibilidade por acidente:

```powershell
uv pip compile --generate-hashes --universal --python-version 3.15 requirements.txt --output-file requirements.lock
```

Revise o diff, sincronize a `.venv` pelo comando acima e execute a verificação
Docker e o ensaio aplicáveis antes de aceitar o novo lock.

---

## Uso

Para a interface, o caminho mais curto é **dar dois cliques em `iniciar.bat`** —
ele sobe o servidor e abre o navegador em http://127.0.0.1:5401. Feche a janela
para parar.

Pela linha de comando:

```powershell
& .\.venv\Scripts\python.exe cli.py backup --todos          # o que o Agendador chama (só os projetos locais)
& .\.venv\Scripts\python.exe cli.py sincronizar-vps --todos # Camada 2: cópia, verificação e retenção local/remota
& .\.venv\Scripts\python.exe cli.py listar                  # catálogo
& .\.venv\Scripts\python.exe cli.py verificar               # relê os arquivos e confere SHA-256
& .\.venv\Scripts\python.exe cli.py reconstruir-catalogo    # recria o catálogo dos manifestos (simula; --aplicar grava)
& .\.venv\Scripts\python.exe cli.py ensaio --projeto mega_sena   # restaura no sandbox e compara com a origem
scripts\\ensaio-mensal.ps1                 # verifica e ensaia todos os bancos, local + VPS
& .\.venv\Scripts\python.exe web.py # interface em http://127.0.0.1:5401
```

Os projetos locais produzem o próprio backup (contêiner Docker). Os
projetos `_vps` não — a produção acontece sozinha em cada servidor
(`_manutencao/vps/backup-db.sh`, systemd timer). O `sincronizar-vps` busca
os artefatos, verifica a cópia local e a registra no catálogo. Depois de
confirmar a cópia, pode pedir ao agente remoto que apague o artefato de origem.
O agente preserva o mais recente do tipo. O ciclo também aplica a retenção local.

Backup, sincronização VPS, verificação, reconstrução do catálogo, fixação,
restauração e mudanças de configuração usam uma trava compartilhada do acervo,
inclusive entre processos.
Assim, a retenção aguarda a leitura ou restauração terminar. O ensaio mantém a
trava até concluir a comparação, e o mesmo contêiner de origem também é
protegido durante backup e comparação. Operações diferentes aguardam umas às
outras, inclusive durante transferência remota; a interface continua mostrando
os pedidos em fila. As travas ficam em `.backuprestore-locks/` ao lado do
catálogo e são liberadas pelo sistema operacional se o processo terminar.
Ao atualizar o programa, encerre processos da versão anterior antes de iniciar
as operações: uma versão antiga não conhece essa trava compartilhada.
Se um contêiner de origem estava parado e não for possível pará-lo novamente,
o backup ou a comparação informa falha; o artefato já verificado é preservado.

Ao fim do ciclo de cada projeto, a sincronização aplica a retenção local dele
— o mesmo limite de `projetos.py` que o backup dos projetos locais respeita. É
a regra 3 deste lado: se algum dump da rodada reprovou, a limpeza é suspensa,
porque reduzir o acervo numa rodada em que a captura falhou seria apagar sem
ter o substituto.

Hoje há um servidor só: o VPS1 (os aplicativos, o Wealthfolio e os sites
estáticos). O VPS2 foi desativado em 05/11/2026 e `mp_portal_vps` deixou o
catálogo em 19/10/2026 (os dumps já catalogados, inclusive os `_vps2`, ficam no
disco). O campo `servidor` de cada projeto em `projetos.py` continua existindo
para um servidor futuro.

**Sites e configuração entram sozinhos (desde 25/10/2026).** O `backup-db.sh`
de cada servidor copia tudo o que o nginx publica (`site_<pasta>`) e a
configuração da máquina (`configuracao_servidor`, com um `INVENTARIO.txt` que
diz domínio, pasta, repositório, commit e segredos de cada site, e um roteiro de
reconstrução), só quando algo muda. O `sincronizar-vps --todos` pergunta a cada
servidor configurado quais pastas ele tem e registra as novas em
`projetos-descobertos.local.json` (local, fora do Git) antes de buscar: um site
novo aparece como "Site <nome> (VPS1)" sem ninguém editar `projetos.py`. Só
cópias de arquivos entram sozinhas; banco novo é avisado e cadastrado à mão em
`PROJETOS_FIXOS`. Configure cada alvo uma vez:

```powershell
& .\.venv\Scripts\python.exe cli.py configurar-vps <host> --usuario ubuntu --chave 'C:\caminho\da\chave-dedicada'
& .\.venv\Scripts\python.exe cli.py configurar-vps <host-de-outro-servidor> --servidor <nome> --chave 'C:\caminho\da\chave-dedicada'
```

A mesma chave dedicada pode servir a mais de um servidor: em cada um ela entra no
`authorized_keys` presa por `command=` ao agente.

O agente do servidor só sabe quatro verbos (`listar`, `enviar`, `apagar`,
`estado`) — este cliente nunca dispara `pg_dump` remoto nem toca em contêiner
de produção. A listagem é pedida como `listar tudo`, que inclui as cópias de
volume; o agente anterior ignora o argumento e devolve só os dumps, então o
servidor e esta máquina podem ser atualizados em qualquer ordem.

Se qualquer dump remoto reprovar o SHA-256, a releitura ou outro requisito de
integridade, os demais projetos e dumps ainda são processados, mas a execução
daquele projeto fica registrada como falha e `sincronizar-vps` termina com
código diferente de zero. As contagens exibidas indicam o resultado parcial.

> **Atenção ao interpretador.** `iniciar.bat` usa primeiro o executável indicado
> por `BACKUPRESTORE_PYTHON`; sem essa variável, usa `.venv\Scripts\python.exe`.
> Essa venv deve ser criada com Python 3.15 e importar Flask. Tarefas agendadas
> usam o mesmo executável do projeto, sem depender de uma instalação Python
> removível.

Para restaurar de verdade, veja [RESTAURAR.md](RESTAURAR.md). A lista dos
arquivos confidenciais que precisam de protecao independente esta em
[KIT_RECUPERACAO.md](KIT_RECUPERACAO.md).

---

## Destino dos backups

Sem configuração, o programa procura `Backups\BackupRestore` ao lado de
`VSCodeProjects`. Para este checkout em `C:\Dev\VSCodeProjects\BackupRestore`,
o padrão calculado é `C:\Dev\Backups\BackupRestore`.
Para fixar outro destino antes do primeiro backup, o operador executa localmente:

```powershell
& .\.venv\Scripts\python.exe cli.py configurar-raiz 'C:\caminho\dos\backups'
```

O comando grava a raiz e, por padrão, torna essa própria pasta o único limite
permitido. Se o operador precisar manter vários destinos sob uma pasta pai,
define o limite explicitamente:

```powershell
& .\.venv\Scripts\python.exe cli.py configurar-raiz 'C:\backups\BackupRestore' --permitida 'C:\backups'
```

`BACKUPRESTORE_RAIZ_PERMITIDA`, definido no ambiente do processo que executa a
aplicação ou tarefa agendada, prevalece sobre o arquivo local e pode restringir
ainda mais esse limite. A tela **Configurações** só exibe o destino e o limite
efetivos. A raiz e o limite ficam em `configuracao.local.json`, que não entra no
Git. Instalações anteriores continuam válidas: a raiz já gravada passa a ser seu
limite até o operador executar o comando acima.

A precedência do destino é: `raiz_backup` em `configuracao.local.json`, depois
`BACKUPRESTORE_RAIZ_BACKUP`, depois o padrão portátil. Sem limite explícito, o
próprio destino efetivo é o limite permitido. A variável
`BACKUPRESTORE_RAIZ_PERMITIDA` sempre prevalece como fronteira de segurança.

Os projetos locais são procurados no diretório pai deste repositório. Se os
checkouts estiverem em outro lugar, defina `BACKUPRESTORE_RAIZ_PROJETOS` antes
de iniciar a CLI, a interface ou a tarefa agendada.

Para evitar que o catálogo passe a apontar para arquivos inexistentes, a troca
de destino é bloqueada depois que há artefatos catalogados; nesse caso, migre os
arquivos e o catálogo de forma consciente. Referências do catálogo que tentem
sair da raiz são recusadas e marcadas como corrompidas, nunca abertas ou
removidas.

Para contar com uma cópia fora da máquina, confira o destino efetivo em
**Configurações** e o estado de sincronização desse destino. Na instalação
anterior, o Dropbox sincronizava a pasta de backups. A decisão de 11/2026
aceitava dumps sem cifra do lado do cliente sob a proteção daquela conta.
O `.dropignore` do checkout se aplica à pasta de código.

### Rollback do tipo `volume` (02/10/2026)

A primeira partida desta versão migra o catálogo: o `CHECK` da coluna `tipo`
passa a aceitar `volume`, com as mesmas linhas e os mesmos ids. A versão
anterior lê o catálogo migrado sem diferença, então o rollback é só voltar o
código; as linhas de volume ficam no catálogo, e ela não as mostra nem relê
além do SHA-256. Não apague a pasta `volume\` como parte do rollback.

### Rollback da configuração

O formato do catálogo e dos artefatos não mudou. Para reverter somente o código,
pare a interface, mantenha `configuracao.local.json` e use a versão anterior;
ela ignora o campo adicional de limite permitido. Não mova nem apague artefatos
como parte do rollback. Antes de retomar a rotina, rode
`.venv\Scripts\python.exe cli.py verificar` e um
`.venv\Scripts\python.exe cli.py ensaio --projeto <slug>` no sandbox.

## O que é gravado

Os artefatos de cada projeto ficam em `<raiz-configurada>\projects\<projeto>\`, uma
pasta por tipo:

| Tipo | Ferramenta | Por quê |
|---|---|---|
| `banco/*.dump` | `pg_dump --format=custom` | formato comprimido que aceita `pg_restore` seletivo |
| `codigo/*.zip` | Git + ZIP do aplicativo | arquivos rastreados e não ignorados, incluindo trabalho local permitido |
| `volume/*.tar.gz` | `docker cp` no VPS, com o contêiner pausado | o diretório de dados de quem não tem Postgres (o SQLite do Wealthfolio); relido aqui com `gzip` e `tarfile`, sem Docker |

Cada um com `.manifest.json` ao lado (SHA-256, tamanho, origem, e para código o
`HEAD` e se havia trabalho não commitado).

Nos backups locais, o manifesto completo é publicado antes do artefato
verificado. Se o processo parar depois da publicação e antes do registro no
catálogo, `reconstruir-catalogo` pode recuperar o artefato após nova releitura.
Um manifesto isolado, deixado por interrupção anterior, não entra no catálogo.
Isso também vale para os arquivos baixados dos VPS. Ao reencontrar uma cópia
local, a sincronização só pede a remoção remota quando catálogo, tamanho e
SHA-256 coincidem com o arquivo local e a listagem do servidor. Se a cópia
não estiver catalogada ou divergir, ela informa falha e mantém a cópia remota;
verifique o acervo e use a reconstrução do catálogo quando apropriado.

**Os projetos `_vps` só têm `banco/*.dump`**, ou `volume/*.tar.gz` no caso do
Wealthfolio — sem `codigo/`, porque o código de produção não é um artefato
deste sistema (ver seção "Agendamento" e [RESTAURAR.md](RESTAURAR.md)). O
`.manifest.json` desses artefatos registra o servidor de origem em vez de um
contêiner local, e o carimbo de tempo é sempre o momento em que o servidor
capturou o dado — não o do download. A cópia de volume só volta com a chave
mestra do Wealthfolio, que fica no [kit](KIT_RECUPERACAO.md), nunca aqui.

---

## As sete regras

O que este projeto é, na prática. Estão em `motor.py` e `restaurar.py`.

1. **Escrita atômica.** Tudo nasce em `temp/` e só vira nome final por
   `os.replace`. Um dump interrompido nunca vira arquivo truncado com nome bom.
2. **Verificar antes de confiar.** Código de saída zero não prova nada: todo
   artefato é relido (`pg_restore --file=/dev/null` para o dump inteiro, SHA-256 por arquivo no ZIP, e o `.tar.gz` de volume
   por inteiro) antes de entrar no catálogo.
3. **Nunca apagar antes de ter o substituto.** A retenção roda depois da
   verificação do artefato novo, e nunca remove o último válido de um tipo.
4. **Devolver o contêiner ao estado em que estava**, em `finally`, inclusive
   quando o backup falha.
5. **Toda restauração começa por um dump de segurança** do destino, verificado.
   No sandbox, a restauração usa um banco temporário e confere suas tabelas antes
   de trocar os nomes em uma transação. Reserve espaço para os dois bancos
   durante o ensaio e para o dump de segurança na raiz dos backups.
6. **Restauração exige o nome do banco digitado**, e aceita exclusivamente o
   contêiner `backuprestore-sandbox` — não há flag que libere outro destino.
   A allowlist exata barra também nomes novos, renomeados ou informados por
   engano, antes de consultar o Docker ou criar o dump de segurança.
7. **SHA-256 gravado e reconferível** por `.venv\Scripts\python.exe cli.py verificar`.

E a que valida as outras: **um artefato só serve se você já restaurou a partir
dele.** É o `cli.py ensaio`.

---

## Sandbox

`compose.yaml` sobe um PostgreSQL descartável na porta 5439. É o único
destino de restauração que a ferramenta aceita. O `cli.py ensaio` descarta o
banco `ensaio_<slug>` ao fim, depois do relatório; a restauração pela interface
web o mantém, para inspeção, até a próxima restauração do mesmo projeto.

O processo do sandbox roda como `postgres`, sem capabilities e com filesystem
raiz somente leitura; apenas o volume descartável de dados e os diretórios
transitórios em `tmpfs` permanecem graváveis. Isso não altera o procedimento de
descarte nem os artefatos de backup.

`docker compose build` refaz a imagem, mas o contêiner em execução só a troca
quando é recriado. Depois de reconstruir, rode
`docker compose -f compose.yaml up -d --force-recreate sandbox`: o volume de
dados fica, e o `sandbox` volta a receber as correções de pacote.

O sandbox também fica limitado a 2 vCPU, para que um dump defeituoso não
monopolize o host.

```bash
docker compose -f compose.yaml up -d
docker compose -f compose.yaml down -v    # descarta
```

## Verificação

As travas puras de restauração, catálogo e ZIP rodam no contêiner Python 3.15.
O ensaio real continua obrigatório quando a mudança toca backup ou restauração:

```powershell
docker compose --profile quality run --build --rm --no-deps quality
docker compose --profile quality run --rm --no-deps audit
& .\.venv\Scripts\python.exe cli.py verificar
& .\.venv\Scripts\python.exe cli.py ensaio --projeto <slug>
```

Para conferir o fluxo completo com dados exclusivamente sintéticos, sem abrir
o catálogo ou os backups do operador, há um ensaio separado:

```powershell
& .\.venv\Scripts\python.exe tests\ensaio_sintetico.py
```

Ele exige o `backuprestore-sandbox` já disponível, recusa nomes de banco que
já existam, usa um catálogo temporário e executa o motor e a restauração reais.
Confere precisão decimal, Unicode, tabela vazia, dump de segurança e reexecução;
ao concluir remove somente os dois bancos que acabou de criar no sandbox.

---

## CI

O workflow em GitHub Actions roda em push para `main`, em pull requests para
qualquer branch de destino, por disparo manual e semanalmente. Ele testa Python
3.15, instala `requirements.lock` com hashes na imagem Docker Python 3.15,
executa os testes unitários, compila as fontes e audita as dependências instaladas. Também analisa
as imagens PostgreSQL do sandbox e quality com Trivy, reprovando CVEs corrigíveis
de severidade HIGH ou CRITICAL. Não roda `verificar` ou `ensaio`, pois esses
comandos dependem dos artefatos e do sandbox locais. Depois de cada push, a CI
é só aviso: a verificação que vale é a suíte completa na máquina antes do
commit, que vai direto ao `main`, sem PR. O Dependabot acompanha pip,
a imagem PostgreSQL do sandbox, o Compose e GitHub Actions semanalmente, agrupando
atualizações minor/patch, por PR com merge manual. A
série principal do PostgreSQL fica em 17 para não trocar o formato do volume
sem migração.

---

## Agendamento

O backup só vale se rodar sozinho. Registre uma única tarefa diária às 03:30,
usando o caminho absoluto do Python validado e `agendamento.py`. O
orquestrador sincroniza o VPS todos os dias e, aos domingos, executa o backup
local depois das 04:00. Se o domingo for perdido, a próxima execução diária
faz o backup local pendente depois da sincronização do VPS.

Habilite a opção **Executar a tarefa assim que possível após perder um início
agendado** e mantenha a política de instâncias como **Não iniciar uma nova
instância**. Isso elimina concorrência pelo catálogo e pelos recursos Docker.

Passe `--janela` nos argumentos da tarefa (`"...\agendamento.py" --janela`):
no fim, o resumo abre numa janela do PowerShell à parte, verde quando deu tudo
certo e amarela quando algo falhou, que fica aberta até ser fechada. A janela
é outro processo de propósito: esperar uma tecla na janela da própria tarefa a
deixaria "em execução" e o Agendador pularia a rodada do dia seguinte.

### Como saber se a execução agendada falhou

A tarefa sai com código 1 quando qualquer sub-operação falha, mas esse código
só aparece na coluna "Resultado da última execução" do Agendador. Há dois
canais legíveis, e nenhum deles exige abrir o `catalogo.sqlite3`:

- **`ultima-execucao.txt`**, na pasta do BackupRestore. Reescrito ao fim de
  cada execução agendada, com início, fim, veredito e — para cada projeto que
  falhou — a operação e o motivo inteiro, sem truncar. O mesmo texto vai para
  a saída padrão, então uma execução manual já o mostra no terminal.
- **O painel da interface web**, que destaca no topo as operações que estão
  falhando *agora*: a tentativa mais recente de cada projeto, quando ela
  falhou. Cada linha sai do destaque sozinha assim que aquela operação volta a
  ter sucesso — não é o histórico, é o estado atual. O painel também alerta
  quando o catálogo fica dois dias sem nenhuma execução, que é o sintoma de
  uma tarefa desabilitada ou de um host que ficou fora do ar.

O destaque cobre apenas o que a tarefa diária repete (sincronização dos
projetos de origem VPS e backup dos locais). Uma falha vinda de chamada manual
— por exemplo `backup` num projeto de origem VPS, que o motor recusa por
projeto — fica no histórico, e não no destaque: nada a repetiria, então ela
nunca sairia de lá e esvaziaria o alerta de sentido.

Duas causas já vistas, ambas fora do BackupRestore: Tailscale fora do ar no
host (`ssh: connect to host ... Permission denied` nas quatro sincronizações)
e as stacks Docker locais paradas (`contêiner ... não existe` nos backups
locais). Nos dois casos o catálogo e os artefatos anteriores continuam
íntegros — o que faltou foi a captura do dia.

Depois da primeira execução, confira o resultado com
`.venv\Scripts\python.exe cli.py listar`.

### Vigia do backup do VPS

Os dois canais acima só relatam uma tarefa que rodou. A tarefa desabilitada
não roda e não relata nada (cinco vezes entre 02/09 e 20/09/2026), e o alerta
de silêncio do painel só aparece para quem o abre. O `vigia.py` cobre esse
caso: lista, pelo agente do VPS, os dumps que continuam no servidor e avisa
quando algum tem mais de 30 horas e não está no catálogo local. Como a
sincronização apaga do servidor o que já baixou, um dump antigo lá é prova de
que nada está chegando aqui. Servidor que não responde também vira aviso.

O aviso é uma notificação do Windows que fica na tela até ser fechada; se o
Windows a recusar, o relatório abre numa janela do PowerShell, como o resumo
do backup. Com ou sem aviso, o veredito fica em `vigia-ultimo.txt`. O vigia só
lê: não busca, não apaga e não escreve no catálogo.

```powershell
.\scripts\registrar-vigia.ps1                               # registra a tarefa "BackupRestore Vigia"
& .\.venv\Scripts\python.exe vigia.py                       # roda agora e mostra o veredito
& .\.venv\Scripts\python.exe vigia.py --testar-notificacao  # confere o canal, sem consultar o VPS
```

A tarefa roda às 12:00 e uma hora depois de cada logon, na sessão do usuário
(a notificação precisa dela), e abre um console por alguns segundos enquanto
consulta o VPS. Ela é uma segunda tarefa agendada e pode ser desligada pelo
mesmo agente que desliga a `BackupRestore`; a auditoria do Agendador registra
quem desligar qualquer uma das duas.

### Ensaio mensal

O script `scripts\\ensaio-mensal.ps1` encadeia `verificar` e `ensaio --todos`,
que restaura o último dump válido de cada projeto com banco em `projetos.py`,
local e VPS, e mostra o tempo de cada um (em 10/10/2026, nove projetos em cerca
de 32 s). Um projeto que falha não impede os seguintes. A cópia de volume do
Wealthfolio não entra: abrir o SQLite exige a chave mestra, e esse ensaio é o
de RTO (`docs/ROTEIRO_ENSAIO_RTO.md`). O script grava
`ensaio-mensal-ultimo.txt` por troca atômica, retorna código diferente de zero
quando qualquer restauração falha e nunca restaura em contêiner operacional — o
`cli.py` mantém a allowlist do `backuprestore-sandbox`.

Registre-o no Agendador de Tarefas para o primeiro dia de cada mês, depois da
sincronização diária (por exemplo, 04:30), com a opção de executar assim que
possível após perder o início e sem iniciar uma segunda instância. O histórico
legível fica no arquivo acima; o mesmo runtime Python validado pelo
`BACKUPRESTORE_PYTHON` é usado pela tarefa.

**A tarefa do VPS precisa do sandbox de pé** (`docker compose -f
compose.yaml up -d`, uma vez — o script deixa o contêiner parado entre
usos, e a sincronização o liga sozinha quando precisa). Sem ele,
`sincronizar-vps` recusa com uma mensagem clara em vez de travar.

**Se `sincronizar-vps` falhar com `Permission denied (publickey)` mesmo com a
chave certa em `configuracao.local.json`**, o motivo quase sempre é a ACL do
arquivo da chave: o cliente OpenSSH do Windows recusa uma chave privada legível
por mais de um principal. Restrinja com:

```powershell
icacls "C:\caminho\da\chave-dedicada" /inheritance:r /grant:r "$env:USERDOMAIN\$env:USERNAME:R"
```

Uma chave criada por `ssh-keygen` num terminal Git Bash herda ACLs abertas da
pasta — funciona rodando à mão nesse mesmo terminal, mas falha em silêncio
quando o Agendador de Tarefas chama o `ssh.exe` real do Windows.

---

## Arquivos

```
projetos.py     os projetos (locais e de origem VPS, em um servidor) e o sandbox autorizado
banco.py        catálogo SQLite (3 tabelas, sem ORM; uma migração, a do tipo volume)
motor.py        produção e verificação dos artefatos locais — o núcleo
restaurar.py    travas, dump de segurança e pg_restore
vps.py          Camada 2: busca, verifica e cataloga os dumps e cópias de volume que o VPS produziu sozinho
cli.py          linha de comando
web.py          interface Flask
agendamento.py  orquestra a execução diária e escreve `ultima-execucao.txt`
catalogo.sqlite3  fica fora da pasta de backup de propósito
ultima-execucao.txt  resumo legível da última execução agendada (não versionado)
```
