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
# cópia para fora do servidor (pasta de rede, disco externo): CENTRAL_BACKUP_COPIA no .env
COPIA="$(sed -n 's/^CENTRAL_BACKUP_COPIA=//p' .env | head -1 | tr -d '\r"')"
FEITO=1
if [[ -n "$COPIA" ]]; then
  if mkdir -p "$COPIA" 2>/dev/null && cp "backups/central-$QUANDO.db" "backups/env-$QUANDO" "$COPIA/" 2>/dev/null; then
    { ls -1t "$COPIA"/central-*.db 2>/dev/null | tail -n +31 | xargs -r rm -f &&
      ls -1t "$COPIA"/env-* 2>/dev/null | tail -n +31 | xargs -r rm -f; } ||
      echo "  ! a cópia foi feita, mas a limpeza das antigas em $COPIA falhou" >&2
    echo "  ✓ cópia em $COPIA"
  else
    FEITO=0
    echo "  ! a cópia externa para $COPIA falhou e o sucesso não foi registrado: há só a cópia local em backups/" >&2
  fi
fi
# o painel lê esta data para dizer se o backup está em dia: só grava depois da cópia externa, quando há uma
if ((FEITO)); then
  date -u +%Y-%m-%dT%H:%M:%S+00:00 > data/.ultimo-backup; chmod 644 data/.ultimo-backup
fi
if [[ "${1:-}" == --agendar ]]; then
  # Debian mínimo vem sem o cron: sem ele o arquivo em /etc/cron.d nunca roda.
  if ! command -v cron >/dev/null 2>&1 && [[ ! -x /usr/sbin/cron ]]; then
    if command -v apt-get >/dev/null 2>&1; then
      DEBIAN_FRONTEND=noninteractive apt-get install -y cron >/dev/null 2>&1 || true
    fi
  fi
  if [[ -x /usr/sbin/cron ]] || command -v cron >/dev/null 2>&1; then
    systemctl enable --now cron >/dev/null 2>&1 || true
  else
    echo "  ! o cron não está instalado: instale (apt install cron) e rode ./backup.sh --agendar" >&2
    exit 1
  fi
  printf 'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n40 2 * * * root %s/backup.sh >> %s/backups/backup.log 2>&1\n' "$(pwd)" "$(pwd)" > /etc/cron.d/mcp-central-backup
  chmod 644 /etc/cron.d/mcp-central-backup
  echo "  ✓ backup diário agendado (02:40)"
fi
if ((FEITO)); then
  echo "  ✓ backup em backups/central-$QUANDO.db e backups/env-$QUANDO"
fi
