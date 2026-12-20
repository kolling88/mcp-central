#!/usr/bin/env bash
# Atualiza a central: faz um backup, baixa o código novo e sobe de novo. Rode como root, na pasta do projeto.
set -euo pipefail
cd "$(dirname "$0")"
[[ $EUID -eq 0 ]] || { echo "Rode como root." >&2; exit 1; }
./backup.sh
GIT_TERMINAL_PROMPT=0 git pull --ff-only
DOMINIO="$(sed -n 's/^CENTRAL_DOMINIO=//p' .env | head -1)"
CENTRAL_DOMINIO="$DOMINIO" ./instalar.sh < /dev/null
