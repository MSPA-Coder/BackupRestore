# Roteiro do ensaio completo de recuperação do VPS1 (custo zero)

Roteiro versionado, escrito como instrução para quem conduz o ensaio (uma pessoa ou uma IA).
Resolve o achado 3 do [ensaio parcial de 03/10/2026](ENSAIO_RTO_2026-10-03.md).
Use este roteiro quando o mantenedor solicitar o exercício de desastre e
autorizar os alvos e as leituras de produção. Para validar mudanças na
ferramenta, siga a seção “Verificação” do README e o ensaio sintético.

---

Você vai conduzir um **ensaio de recuperação de desastre do VPS1 sem nenhum custo**: reconstruir o servidor numa máquina descartável **dentro deste PC**, só com o que sobreviveria à perda do VPS (o catálogo de backups do BackupRestore, o kit externo de segredos e o GitHub), e **cronometrar cada fase**. Responda em português do Brasil, direto e sem enfeite.

## O que já se sabe (não refaça)

O ensaio parcial de 03/10/2026 está em `docs/ENSAIO_RTO_2026-10-03.md` (BackupRestore#33). Ele restaurou os quatro dumps no `backuprestore-sandbox` em 15 s no total, conferiu a produção em leitura e achou: RPO real de cerca de 11 h no catálogo local (cópias mais novas ficaram só no VPS), Wealthfolio com cópia de volume válida mas sem chave mestra para abrir, `media_volume` do CB sem backup verificado, e o plano `PLANO_BACKUPRESTORE_VPS.md` fora do caminho citado. **Faltou o essencial**: nunca se reconstruiu um servidor. Este ensaio cobre o que ficou de fora: provisionamento, segredos, clone, build, deploy, nginx e dados vivos.

## Regra de custo: ZERO

Proibido criar ou tocar em qualquer coisa que custe dinheiro ou crie recurso externo: instância Oracle ou de qualquer nuvem, registro de DNS, certificado Let's Encrypt (`certbot` real), Tailscale, domínio, e-mail ou Telegram reais. Se um passo exigir isso, **não o execute**: simule (abaixo) ou registre como "tempo externo estimado". Gasto de CPU, disco e banda local é livre.

## A máquina do ensaio: um "VPS1" descartável em WSL2

Este PC (Windows 11 Home, 15,6 GB de RAM, 739 GB livres, Docker Desktop com WSL2; Hyper-V não existe nesta edição) permite uma distro Ubuntu isolada. O VPS1 real é Ubuntu 24.04, então use a mesma versão.

- Crie a distro **com nome exato `rto-vps1`**, a partir de um rootfs do Ubuntu 24.04 (por exemplo `docker export` de um contêiner `ubuntu:24.04` seguido de `wsl --import rto-vps1 <pasta> <tar>`), com **systemd habilitado** (`/etc/wsl.conf`) e o seu **próprio `dockerd`** dentro dela. Isso importa por duas razões: isola o ensaio dos contêineres de desenvolvimento do mantenedor (os nomes dos contêineres do VPS são iguais aos locais de propósito) e deixa o `instalar.sh` e as units systemd rodarem de verdade.
- **Nunca** toque nas distros `docker-desktop` nem em qualquer contêiner, volume ou rede que não tenha sido criado dentro de `rto-vps1`. Antes de qualquer `wsl --terminate` ou `wsl --unregister`, confira que o nome é `rto-vps1`.
- Não altere `.wslconfig` nem a memória do Docker Desktop sem perguntar. Se faltar memória, suba os aplicativos um de cada vez e registre como achado.
- A prévia responde em loopback. No `curl --resolve`, use a porta do ensaio e o mesmo domínio da URL. Antes de instalar as unidades, restrinja também a saída da distro para os serviços de produção e de notificação. O instalador habilita e reinicia timers. Configure as integrações do ensaio com destinos locais de teste e mantenha disponíveis apenas as origens necessárias a clones, imagens e pacotes.

## O que o ensaio mede e o que NÃO mede (diga isso no relatório)

| Mede (tempo de máquina real) | Não mede (estimar com faixa e fonte) |
|---|---|
| Ubuntu base, Docker, nginx, systemd, instalar.sh | Criar a instância na nuvem e entrar nela |
| Clone dos repositórios, segredos do kit, build das imagens | Tailscale, firewall da nuvem, fail2ban |
| Restauração dos bancos, migrações, `deploy`, health | Emissão do certificado real e propagação de DNS |
| Volume do Wealthfolio com a chave mestra | Tempo humano de atenção, decisões e interrupções |
| Conferência de dados e do contrato v4 | |

Para a coluna da direita, procure no que já existe os tempos de quando o VPS1 foi criado (17-18/08/2026) e os da migração do VPS2 (criado em 13/09/2026, desativado em 05/11/2026) e cite a fonte; se não houver registro, pergunte ao mantenedor uma faixa (mínimo e máximo) e marque como **estimativa dele**, nunca como medida.

## Regras de segurança

1. **Consultas de produção autorizadas.** Use `estado`, `~/deploy.sh --status` e as consultas de leitura do MCP `financas` que o mantenedor autorizou. Deixe fora do ensaio o verbo remoto `listar`, que atualiza o marcador de busca, e a sincronização, que pode remover backups.
2. A restauração automática da ferramenta aceita somente o contêiner `backuprestore-sandbox` do projeto Compose esperado. A reconstrução dos bancos na distro `rto-vps1` usa o procedimento de recuperação manual da etapa 5, no Docker isolado e autorizado para o exercício.
3. **Segredos não entram na conversa nem no relatório**: mostre nome e tamanho, nunca valor. Copie o kit para dentro da distro por arquivo, sem imprimir. Não mova a pasta de chaves (`C:\Dev\OracleKeysMariano`, o BackupRestore aponta para o caminho absoluto).
4. **A reconstrução do Wealthfolio** (imagem com patches, 35 a 60 minutos de build) é CPU local e não custa dinheiro, mas é longa: **peça OK antes de iniciá-la**, uma vez, e diga a estimativa.
5. **Não escreva código para fazer o ensaio passar.** Falha é resultado: classifique de quem é o defeito (backup, documentação, script ou ambiente) antes de mexer. Mudança só em branch e PR; merge só com OK. Sem commit de segredo.

## Roteiro com cronômetro

Crie um arquivo `marcas.log` com um utilitário de uma linha (`marca FASE texto` grava `data-hora-UTC`, fase e texto). **Todo marcador sai desse arquivo**, não da memória. O relógio começa no T0 e **não conta** o preparo da distro (equivale a "a máquina já existe e eu estou nela").

0. **Preparo (fora do relógio):** distro `rto-vps1` criada, systemd e `dockerd` no ar. Anote o tempo à parte.
1. **T0, SO base:** `apt` com o mesmo conjunto do servidor real (Docker, nginx, git, curl, certbot **só instalado**, openssh-server). Existe um roteiro versionado para isso? Procure em `_manutencao/vps/` e nos READMEs. **Se não existir, é achado número um**: o servidor real foi montado à mão.
2. **Artefatos do servidor:** clone de `_manutencao` e `bash vps/instalar.sh` (as units systemd, `deploy.sh`, vigia, autocura, backup-agent). Marque o que falha por depender do ambiente real (Tailscale, Telegram, domínios).
3. **Clone dos aplicativos:** na VPS real os repositórios privados usam chaves de deploy próprias (`github-<repo>` no `~/.ssh/config`). Para o ensaio, use a autenticação `gh` deste PC e **registre como achado se as chaves de deploy não estiverem no kit**: sem elas, uma máquina nova não clona.
4. **Segredos e ambiente:** monte `.secrets/` e `.env.vps` **somente a partir do que `KIT_RECUPERACAO.md` e a pasta de chaves prometem**, sem espiar o VPS. Cada arquivo que o Compose exigir e o kit não tiver é achado. (O kit lista `.env.docker` dos ambientes locais; confira se o `.env.vps` de produção está coberto.)
5. **Bancos.** Para cada sistema, selecione o dump de origem VPS disponível no catálogo no instante do desastre simulado. Confira origem, tamanho e SHA-256 antes de usar a cópia. Dentro da distro de ensaio, confirme o daemon e o destino descartável e siga [Reconstrução completa, do zero](../RESTAURAR.md) para restaurar no PostgreSQL da pilha. Respeite a ordem de provisionamento e migração definida pelo Compose de cada aplicativo. Marque o tempo por sistema.
6. **Aplicativos:** `docker compose up` de Conforto, Bancário, MegaSena e Renda, na ordem do `deploy.sh` (leia-o; ele confere CI e `/health` público, que não existem no ensaio, então reproduza só o essencial e diga o que pulou). Critério: contêineres `healthy` e `/health` em 200 em `localhost`.
7. **nginx e TLS simulados:** instale os vhosts (`vps/nginx/`, `instalar-nginx.sh`) com **certificado autoassinado** gerado na hora para os domínios do ensaio e `curl --resolve`. Meça o tempo e registre o que o vhost real assume (certificados em `/etc/letsencrypt`) que o kit não entrega.
8. **Wealthfolio:** restaure o volume do catálogo (`volume/*.tar.gz`, SHA-256 conferido) com a **chave mestra** apontada por `WF_SECRET_KEY_HOST_PATH`. Se a imagem exigir build, peça o OK (regra 4) e meça. Verifique que o SQLite e o cofre de tokens abrem **sem imprimir nenhum token**.
9. **Contrato entre sistemas.** O verificador `_manutencao/docs/contratos/verificar.py` confere os schemas e o exemplo versionados. Para testar a recuperação, use as respostas v4 **das instâncias restauradas** como entrada da simulação do add-on, seguindo a seção “Addon simulation” do README do WealthfolioTeste. Registre separadamente os resultados de schema, de leitura pelo consumidor e de contagem. O modo `SIM_REAL=1` também exige as contagens de um retrato histórico fixado em `sim/run.mjs`. Uma diferença nessa asserção pede comparação com o dump restaurado. A simulação padrão com fixtures cobre apenas o contrato de teste.
10. **Dados.** No Bancário e no Renda, compare os mesmos indicadores nas cópias restauradas e nas views `leitura` de produção autorizadas para o MCP `financas`. O conector cobre somente esses dois sistemas. Para os demais, use a evidência disponível no dump e no sistema restaurado e registre o que ficou sem comparação independente. Relacione diferenças à idade do dump e investigue as que ela não explica.
11. **T-final:** todos os serviços `healthy`, contrato v4 ok, dados conferidos.

## RPO observado e cenário de sincronização imediata

Fixe um único instante para o desastre simulado. Para cada sistema, registre:

- **(a) Janela observada.** Calcule a distância até o ponto de recuperação do artefato mais recente que já estava no catálogo local naquele instante e cuja restauração foi verificada.
- **(b) Janela estimada com cópia imediata.** Use registros existentes do backup diário para identificar o ponto de recuperação mais recente disponível no servidor naquele mesmo instante. Ele pode coincidir com o da cópia local. Registre a fonte da estimativa. Sem evidência suficiente, informe “indeterminado”.

O comando `sincronizar-vps --todos` altera o acervo observado: pode pedir exclusões no servidor e aplicar retenção local. Ele fica fora desta medição.

## O que entregar

Um relatório Markdown em `docs/` do BackupRestore, em PR (merge só com OK), com:

- **RTO de máquina medido**, total e por fase (a partir de `marcas.log`), e o gargalo número um.
- **RTO estimado completo** = medido + faixas externas (instância, DNS/TLS, Tailscale), com mínimo, provável e máximo e a fonte de cada faixa. Deixe claro que é uma **estimativa composta**, não uma medida.
- **RPO** em (a) e (b), por sistema.
- **O que não voltou ou voltou degradado**: `media_volume` do CB, qualquer segredo ausente do kit, chaves de deploy, certificados.
- **Achados** com a classificação de quem é o defeito, cada um com a correção proposta, separando (i) o que se corrige já em documentação ou inventário, no mesmo PR, e (ii) mudança de desenho (por exemplo, roteiro de bootstrap versionado, sincronização da Camada 2 após cada backup, backup do `media_volume`), que vira proposta à parte e não se implementa.
- **Recomendação**: o RTO provável é aceitável para uso pessoal e familiar? O que reduziria mais o tempo?

Ao final, descarte **só** `rto-vps1` (`wsl --unregister rto-vps1`, depois de confirmar o nome e com o OK do mantenedor), e confirme que a produção não mudou comparando `~/deploy.sh --status` antes e depois. Se o ensaio não puder ser concluído, entregue o que mediu e diga exatamente onde e por que parou.

## Critério de pronto

Servidor reconstruído em `rto-vps1` com os quatro aplicativos `healthy`, o contrato v4 passando contra os dados restaurados, o Wealthfolio abrindo com a chave mestra, tempos por fase vindos de `marcas.log`, e o relatório em PR.
