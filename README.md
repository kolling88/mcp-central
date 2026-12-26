# Central do MCP Server

Serviço separado do MCP Server, do fornecedor: cadastra os clientes, assina as licenças (limite de usuários, validade
e carência) e acompanha o servidor de cada cliente pelo status que o agente dele envia.

**Só o cliente chama a central.** O MCP Server do cliente faz chamadas de saída por HTTPS; a central nunca abre conexão
com o cliente. Nada precisa ser liberado na rede dele. Cliente sem saída para a internet recebe a licença por arquivo.

## O que tem

| Tela | O que mostra |
|---|---|
| Visão geral | Frota: quem está crítico ou em atenção, versões instaladas, últimos acontecimentos |
| Clientes | Lista com busca e a ficha de cada um: status do servidor (disco, memória, serviços, conexões de banco, backup), licença e contrato, histórico |
| Incidentes | O que pede atenção agora e o histórico do que mudou |
| Licenças | Limite, uso, validade e renovação de cada cliente |
| Configuração | Endereço da central, chave de assinatura, troca de senha |

O que o agente envia: versão, contagem de usuários, disco, memória, processador, serviços no ar, se cada conexão de
banco responde, data do último backup e avisos do próprio servidor. Nunca envia dados dos bancos do cliente, conversas,
nomes de usuários, senhas ou chaves de IA.

## Instalar (Debian, como root)

```bash
git clone https://github.com/kolling88/mcp-central.git /opt/mcp-central && cd /opt/mcp-central
sudo ./instalar.sh                                               # atrás do proxy HTTPS que o servidor já tem
sudo CENTRAL_DOMINIO=central.suaempresa.com.br ./instalar.sh     # ou com o Caddy daqui (HTTPS automático, portas 80/443)
```

O instalador cria o `.env` com a chave mestra, sobe o contêiner em `127.0.0.1:10094` e pergunta o login e a senha do
administrador. Os clientes precisam alcançar a central por HTTPS: publique a porta com o seu proxy (nginx, Caddy,
túnel) ou use `CENTRAL_DOMINIO`. Defina `CENTRAL_PUBLIC_URL` no `.env` com o endereço que os clientes usam.

- Atualizar: `sudo ./atualizar.sh` (faz backup antes)
- Backup: `sudo ./backup.sh` (banco + `.env` em `backups/`; leve uma cópia para fora do servidor)

## Ligar um cliente

1. Em **Clientes › Novo cliente**, informe o nome e o limite de usuários. A central mostra um **código de ativação**
   (vale 72 horas, funciona uma vez).
2. No painel do MCP Server do cliente, em **Configuração › Licença**, informe o endereço da central e o código.
3. O servidor dele recebe a licença, passa a enviar o status a cada 15 minutos e renova a licença sozinho.

Cliente sem internet: crie com "Por arquivo", baixe o arquivo de licença na ficha e envie em Configuração › Licença
no painel dele. A chave pública (tela Configuração) vai em `MCPSERVER_LICENSE_PUBLIC_KEYS` no `.env` do cliente.

## Licença e carência

Cada licença vale `validade` dias (30 por padrão) e é renovada a cada contato. Se a central ou a internet do cliente
caírem, o servidor dele segue normal até o vencimento e por mais os dias de carência (15 por padrão). Depois disso só
a criação e a reativação de usuários ficam bloqueadas; ninguém que já usa é parado. Suspender um cliente faz a central
parar de renovar.

## Versões

Menu **Versões**. A central busca o código do MCP Server no GitHub (repositório, ramo e token em **Configuração**; o
token fica cifrado e nunca vai para os clientes), monta o pacote e guarda em `data/pacotes/<versão>/`:

- `codigo.bundle`: o histórico do git até o commit da versão;
- `imagem.tar.gz`: a imagem do app já montada;
- manifesto assinado com a mesma chave das licenças, com tamanho e SHA-256 de cada arquivo.

Passos: **Conferir GitHub** mostra a versão que está no ramo; **Buscar e montar** pede o pacote; **Publicar** libera
para os clientes. Quem monta é o `deploy/montador.sh`, no servidor da central (systemd, fora do contêiner, que não
recebe o Docker); o `instalar.sh` instala o vigia. Precisa de `git` no servidor e saída para GitHub, Docker Hub e PyPI.

Por cliente (aba Licença e contrato): **Última versão publicada**, **Versão fixa** ou **Não atualizar**. No contato
seguinte o servidor do cliente fica sabendo da versão liberada; o administrador dele clica em Atualizar, o servidor
baixa o pacote da central, confere a assinatura e o conteúdo e troca a versão, sem GitHub, Docker Hub ou PyPI. A
central nunca manda voltar para versão mais antiga, a não ser por versão fixa.

## Alertas, avisos por e-mail e backup

- **Regras de alerta** (Configuração): limites de disco, horas sem contato e dias de aviso da licença por arquivo.
  Valem para todos os clientes.
- **Vigia**: a cada minuto a central confere os clientes pelo relógio. É ele que percebe quem parou de chamar.
  Problema novo, problema que piorou e problema resolvido entram no histórico (menu Incidentes).
- **Marcar como resolvido** (menu Incidentes e ficha do cliente): o incidente sai da contagem e não gera novos avisos
  enquanto for a mesma falha. Ele fica na lista "Marcados como resolvidos, mas a falha continua", com o botão Reabrir.
  Quando o servidor do cliente informar que voltou ao normal, a marcação some; se falhar de novo, abre um incidente
  novo. Se piorar (atenção para crítico), reabre sozinho.
- **Avisos por e-mail** (Configuração): SMTP, remetente e destinatários; "só os críticos" ou "críticos e de
  atenção". Um e-mail quando o problema aparece, outro se piora e outro quando um crítico é resolvido. O mesmo
  problema não é avisado duas vezes. A senha do SMTP fica cifrada.
- **Backup**: o `instalar.sh` agenda o `./backup.sh` todo dia às 02:40 (banco e `.env` em `backups/`, últimas 30
  cópias). `CENTRAL_BACKUP_COPIA=/pasta/de/rede` no `.env` copia também para fora do servidor; se essa
  cópia falhar, o backup não é registrado como feito e o painel continua com a data anterior. Os pacotes das
  versões não entram no backup: a central monta de novo a partir do GitHub.

## Cliente sem internet

Marque o cliente como **Por arquivo**. A licença baixada na ficha dele já leva a chave pública: basta enviar o arquivo
em Configuração › Licença no painel do cliente. Para atualizar, em Versões use "levar por arquivo" (manifesto, código e
imagem), copie os três para uma pasta no servidor do cliente e rode `sudo ./atualizar.sh --pacote PASTA`.

## Gasto de IA dos clientes (0.4.0)

O servidor do cliente (MCP Server 0.52.0 em diante) envia no status o gasto de IA do mês atual e do mês anterior,
somando todas as chaves dele (Anthropic, OpenRouter, OpenAI). A Visão geral e a lista Clientes mostram as duas
colunas em dólar, com o total a cobrar no rodapé; a ficha do cliente tem a aba **Gasto com IA** com o valor por
chave, a origem (medido pelo provedor, medição parcial ou calculado pelo MCP), a projeção do mês e os meses
guardados (tabela `ai_costs`, um registro por cliente e mês). O mês segue o dia UTC. Cliente em versão anterior
aparece como "sem dado".

## API do agente

| Chamada | Para quê |
|---|---|
| `POST /api/v1/ativar` `{codigo, versao}` | Troca o código por `token`, `chave_publica` e a primeira `licenca` |
| `POST /api/v1/contato` (Bearer token) `{status}` | Envia o status; recebe `licenca`, `suspensa`, `intervalo_s`, `versao_liberada` |
| `GET /api/v1/versoes/{versao}` (Bearer token) | Manifesto assinado do pacote da versão |
| `GET /api/v1/versoes/{versao}/{arquivo}` (Bearer token) | `codigo.bundle` ou `imagem.tar.gz` |
| `GET /saude` | Conferência de que a central está no ar |

## Desenvolvimento

```bash
uv venv && uv pip install -e ".[dev]"
uv run pytest -q && uv run ruff check src tests
CENTRAL_SECRET_KEY=dev CENTRAL_HTTPS_ONLY=false uv run central serve
```

Variáveis (`.env`, prefixo `CENTRAL_`): `SECRET_KEY` (obrigatória), `PUBLIC_URL`, `DATABASE_URL`, `PORT` (10094),
`CONTACT_MINUTES` (15), `HISTORY_DAYS` (90), `HTTPS_ONLY`, `TRUSTED_PROXIES`.
