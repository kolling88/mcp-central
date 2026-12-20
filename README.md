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

## API do agente

| Chamada | Para quê |
|---|---|
| `POST /api/v1/ativar` `{codigo, versao}` | Troca o código por `token`, `chave_publica` e a primeira `licenca` |
| `POST /api/v1/contato` (Bearer token) `{status}` | Envia o status; recebe `licenca`, `suspensa`, `intervalo_s` |
| `GET /saude` | Conferência de que a central está no ar |

## Desenvolvimento

```bash
uv venv && uv pip install -e ".[dev]"
uv run pytest -q && uv run ruff check src tests
CENTRAL_SECRET_KEY=dev CENTRAL_HTTPS_ONLY=false uv run central serve
```

Variáveis (`.env`, prefixo `CENTRAL_`): `SECRET_KEY` (obrigatória), `PUBLIC_URL`, `DATABASE_URL`, `PORT` (10094),
`CONTACT_MINUTES` (15), `HISTORY_DAYS` (90), `HTTPS_ONLY`, `TRUSTED_PROXIES`.
