#!/usr/bin/env bash
# Cópia do banco da central e do .env (a chave mestra) em backups/. Sem os dois não há como emitir licenças que os
# clientes aceitem: leve a cópia para fora deste servidor. Guarda as últimas 30.
set -euo pipefail
cd "$(dirname "$0")"
QUANDO="$(date +%Y%m%d-%H%M%S)"
mkdir -p backups
umask 077
if [[ -f data/central.db ]]; then
  docker compose --project-directory deploy --env-file .env -f deploy/docker-compose.yml exec -T central \
    python -c "import sqlite3; s=sqlite3.connect('/data/central.db'); d=sqlite3.connect('/data/.backup.db'); s.backup(d); d.close()" \
    && mv data/.backup.db "backups/central-$QUANDO.db" || cp data/central.db "backups/central-$QUANDO.db"
fi
cp .env "backups/env-$QUANDO"
ls -1t backups/central-*.db 2>/dev/null | tail -n +31 | xargs -r rm -f
ls -1t backups/env-* 2>/dev/null | tail -n +31 | xargs -r rm -f
echo "  ✓ backup em backups/central-$QUANDO.db e backups/env-$QUANDO"
