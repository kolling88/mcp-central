#!/usr/bin/env bash
# Instala (ou reinstala sem perder dados) a central do MCP Server neste servidor. Rode como root, na pasta do projeto.
#   sudo ./instalar.sh                          a central fica em 127.0.0.1:10094, atrás do proxy HTTPS que você já tem
#   sudo CENTRAL_DOMINIO=central.suaempresa.com.br ./instalar.sh   sobe também um Caddy com HTTPS automático (portas 80 e 443)
set -euo pipefail
cd "$(dirname "$0")"
ok() { printf '\033[1;32m  ✓ %s\033[0m\n' "$*"; }
erro() { printf '\033[1;31m  ✗ %s\033[0m\n' "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || erro "Rode como root (sudo ./instalar.sh)."
command -v docker >/dev/null || erro "Instale o Docker antes: https://docs.docker.com/engine/install/debian/"
docker compose version >/dev/null 2>&1 || erro "Falta o plugin docker compose."

DOMINIO="${CENTRAL_DOMINIO:-}"
if [[ ! -f .env ]]; then
  umask 077
  {
    echo "# Chave mestra: protege a chave que assina as licenças. Guarde uma cópia deste arquivo fora do servidor."
    echo "CENTRAL_SECRET_KEY=$(head -c 48 /dev/urandom | base64 | tr -d '/+=\n' | head -c 48)"
    echo "CENTRAL_PUBLIC_URL=${CENTRAL_PUBLIC_URL:-${DOMINIO:+https://$DOMINIO}}"
    echo "CENTRAL_DOMINIO=$DOMINIO"
  } > .env
  ok ".env criado com a chave mestra"
else
  ok ".env já existe: mantido"
fi
mkdir -p data backups
chown 10001 data
PERFIL=(); [[ -n "$DOMINIO" ]] && PERFIL=(--profile https)
dc() { docker compose --project-directory deploy --env-file .env -f deploy/docker-compose.yml "${PERFIL[@]}" "$@"; }
dc build central
dc up -d
for _ in $(seq 1 30); do
  dc exec -T central python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:10094/saude', timeout=3)" 2>/dev/null && break
  sleep 2
done
dc exec -T central python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:10094/saude', timeout=3)" || erro "A central não respondeu. Veja: docker compose --project-directory deploy logs central"
ok "central no ar"
./backup.sh --agendar >/dev/null 2>&1 && ok "backup diário agendado (02:40, pasta backups/)" || echo "  ! não deu para agendar o backup diário: rode ./backup.sh --agendar"
# montador de versões: busca o código no GitHub e monta os pacotes que os clientes baixam (menu Versões)
if command -v systemctl >/dev/null && [[ -d /run/systemd/system ]]; then
  ./deploy/montador.sh --instalar >/dev/null && ok "montador de versões instalado" || echo "  ! montador de versões não instalado (precisa do git): o menu Versões não monta pacotes"
else
  echo "  ! sem systemd: o montador de versões não foi instalado"
fi

if [[ -n "${CENTRAL_ADMIN:-}" && -n "${CENTRAL_SENHA:-}" ]]; then
  printf '%s\n' "$CENTRAL_SENHA" | dc exec -T central central criar-admin "$CENTRAL_ADMIN" --senha-stdin
elif [[ -t 0 ]]; then
  read -rp "  Login do administrador da central (vazio = não criar agora): " ADMIN
  if [[ -n "$ADMIN" ]]; then
    read -rsp "  Senha (10 caracteres ou mais): " SENHA; echo
    printf '%s\n' "$SENHA" | dc exec -T central central criar-admin "$ADMIN" --senha-stdin
  fi
fi
echo
echo "  Painel: ${DOMINIO:+https://$DOMINIO}${DOMINIO:-http://127.0.0.1:${CENTRAL_PORTA:-10094} (publique por HTTPS com o seu proxy)}"
echo "  Criar outra conta: docker compose --project-directory deploy --env-file .env -f deploy/docker-compose.yml exec central central criar-admin LOGIN"
echo "  Backup: ./backup.sh   Atualizar: ./atualizar.sh"
