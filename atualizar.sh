#!/usr/bin/env bash
# Atualiza a central: faz um backup, baixa o código novo e sobe de novo. Rode como root, na pasta do projeto.
set -euo pipefail
cd "$(dirname "$0")"
[[ $EUID -eq 0 ]] || { echo "Rode como root." >&2; exit 1; }
./backup.sh
# O clone pode estar sem token gravado. O token vem de GITHUB_TOKEN=... ou, se não vier, do que está guardado
# em Configuração no painel. Vai só no cabeçalho deste comando: não fica no .git/config nem aparece no log.
TOKEN="${GITHUB_TOKEN:-}"
if [[ -z "$TOKEN" ]]; then
  TOKEN="$(docker compose --project-directory deploy --env-file .env -f deploy/docker-compose.yml exec -T central central github-acesso 2>/dev/null | sed -n 3p)" || TOKEN=""
fi
CAB=()
[[ -n "$TOKEN" ]] && CAB=(-c "http.extraHeader=Authorization: Basic $(printf 'x-access-token:%s' "$TOKEN" | base64 -w0)")
GIT_TERMINAL_PROMPT=0 git "${CAB[@]}" pull --ff-only || {
  echo "Não deu para baixar o código novo. Se o token do painel não lê o repositório da central, rode:" >&2
  echo "  GITHUB_TOKEN=SEU_TOKEN ./atualizar.sh" >&2
  exit 1
}
unset TOKEN CAB
DOMINIO="$(sed -n 's/^CENTRAL_DOMINIO=//p' .env | head -1)"
CENTRAL_DOMINIO="$DOMINIO" ./instalar.sh < /dev/null
