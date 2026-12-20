#!/usr/bin/env bash
# Montador de versões da central. Roda no servidor da central, como root, fora do contêiner (a central não recebe o
# Docker). O painel grava o pedido em data/montagem/pedido.json; o systemd (central-montador.path) chama este script.
#
#   deploy/montador.sh --instalar   instala o vigia do systemd
#   deploy/montador.sh --rodar      atende o pedido que estiver esperando (é o que o systemd chama)
#
# Para cada pedido: busca o código no GitHub com o token guardado na central, monta a imagem do MCP Server, guarda
# em data/pacotes/<versão>/ o codigo.bundle e a imagem.tar.gz e pede à central para conferir e assinar o pacote.
set -euo pipefail
export PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin"
RAIZ="$(cd "$(dirname "$0")/.." && pwd)"
DADOS="$RAIZ/data"; MONT="$DADOS/montagem"; PEDIDO="$MONT/pedido.json"; ESTADO="$MONT/estado.json"; LOG="$MONT/log.txt"
dc() { docker compose --project-directory "$RAIZ/deploy" --env-file "$RAIZ/.env" -f "$RAIZ/deploy/docker-compose.yml" "$@"; }

instalar() {
  [[ $EUID -eq 0 ]] || { echo "Rode como root." >&2; exit 1; }
  command -v git >/dev/null || { echo "Instale o git (apt install -y git)." >&2; exit 1; }
  mkdir -p "$MONT" "$DADOS/pacotes"; chown 10001 "$MONT" "$DADOS/pacotes"
  cat > /etc/systemd/system/central-montador.service <<UNIT
[Unit]
Description=Central do MCP Server: monta o pacote de uma versão
[Service]
Type=oneshot
ExecStart=$RAIZ/deploy/montador.sh --rodar
UNIT
  cat > /etc/systemd/system/central-montador.path <<UNIT
[Unit]
Description=Central do MCP Server: vigia os pedidos de montagem de versão
[Path]
PathExists=$PEDIDO
Unit=central-montador.service
[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now central-montador.path >/dev/null
  echo "montador instalado"
}

json() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' "$1" "$2"; }
fase() { # andamento que o painel mostra: fase atual + fim do log, sem o token
  python3 - "$ESTADO" "$1" "$LOG" <<'PY'
import json, os, sys, datetime
estado, fase, log = sys.argv[1:4]
try:
    fim = open(log, encoding="utf-8", errors="replace").read()[-3000:]
except OSError:
    fim = ""
tmp = estado + ".tmp"
json.dump({"fase": fase, "em": datetime.datetime.now(datetime.timezone.utc).isoformat(), "log": fim}, open(tmp, "w"))
os.chmod(tmp, 0o644)
os.replace(tmp, estado)
PY
}

rodar() {
  [[ -f "$PEDIDO" ]] || exit 0
  exec 9>"$MONT/.trava"; flock -n 9 || exit 0
  local versao commit
  versao="$(json "$PEDIDO" versao)"; commit="$(json "$PEDIDO" commit)"
  rm -f "$PEDIDO"   # pedido atendido (com sucesso ou não): o vigia do systemd para de disparar
  [[ "$versao" =~ ^[0-9]+(\.[0-9]+){1,3}$ && "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo "pedido inválido" >&2; exit 1; }
  : > "$LOG"; FONTE=""
  trap '[[ -n "${FONTE:-}" ]] && rm -rf "$FONTE"' EXIT
  if montar "$versao" "$commit" >>"$LOG" 2>&1; then
    fase "Versão $versao guardada."
  else
    fase "A montagem falhou."
    tail -c 1500 "$LOG" | dc exec -T central central versao-falhou "$versao" || true
    rm -rf "$DADOS/pacotes/$versao.montando"
  fi
}

montar() {
  local versao="$1" commit="$2" acesso repo ramo token espelho destino imagem
  fase "Buscando o código no GitHub"
  acesso="$(dc exec -T central central github-acesso)" || { echo "A central não respondeu (o contêiner está no ar?)."; return 1; }
  repo="$(sed -n 1p <<<"$acesso")"; ramo="$(sed -n 2p <<<"$acesso")"; token="$(sed -n 3p <<<"$acesso")"
  [[ -n "$repo" ]] || { echo "Sem repositório configurado na central."; return 1; }
  espelho="$MONT/repo.git"
  [[ -d "$espelho" ]] || git init -q --bare "$espelho"
  # o token vai só no cabeçalho deste comando: não fica gravado na pasta nem aparece no log
  local cab=()
  [[ -n "$token" ]] && cab=(-c "http.extraHeader=Authorization: Basic $(printf 'x-access-token:%s' "$token" | base64 -w0)")
  GIT_TERMINAL_PROMPT=0 git -C "$espelho" "${cab[@]}" fetch -q --force "${CENTRAL_MONTADOR_ORIGEM:-https://github.com/$repo.git}" "+refs/heads/$ramo:refs/heads/$ramo" \
    || { echo "O GitHub recusou a busca do código (token sem acesso ao repositório, ou sem internet)."; return 1; }
  git -C "$espelho" cat-file -e "$commit^{commit}" || { echo "O commit ${commit:0:12} não está no ramo $ramo."; return 1; }
  git -C "$espelho" merge-base --is-ancestor "$commit" "refs/heads/$ramo" || { echo "O commit ${commit:0:12} não faz parte do ramo $ramo."; return 1; }
  git -C "$espelho" show "$commit:pyproject.toml" | grep -qE "^version *= *\"$versao\"" \
    || { echo "O pyproject.toml desse commit não é da versão $versao."; return 1; }

  # (dentro de um "if" o bash não para no primeiro erro: cada passo confere o próprio resultado)
  destino="$DADOS/pacotes/$versao.montando"; rm -rf "$destino"; mkdir -p "$destino" || return 1
  fase "Guardando o código"
  git -C "$espelho" branch -q -f central-pacote "$commit" || return 1
  git -C "$espelho" bundle create -q "$destino/codigo.bundle" central-pacote || return 1
  git -C "$espelho" bundle verify -q "$destino/codigo.bundle" >/dev/null 2>&1 || { echo "O codigo.bundle saiu inválido."; return 1; }

  fase "Montando a imagem do MCP Server (a parte demorada)"
  FONTE="$(mktemp -d)" || return 1
  git -C "$espelho" archive "$commit" | tar -x -C "$FONTE" || return 1
  imagem="mcpserver:pacote-${commit:0:12}"
  docker build -q -f "$FONTE/deploy/Dockerfile" -t "$imagem" "$FONTE" >/dev/null || { echo "A montagem da imagem falhou."; return 1; }
  fase "Guardando a imagem"
  docker save "$imagem" | gzip -6 > "$destino/imagem.tar.gz" || { echo "Não deu para guardar a imagem."; return 1; }
  docker image rm "$imagem" >/dev/null 2>&1 || true

  fase "Conferindo e assinando o pacote"
  chown -R 10001 "$destino"; chmod -R a+rX "$destino"
  rm -rf "$DADOS/pacotes/$versao"; mv "$destino" "$DADOS/pacotes/$versao" || return 1
  dc exec -T central central versao-registrar "$versao" "$commit"
}

case "${1:-}" in
  --instalar) instalar ;;
  --rodar) rodar ;;
  *) echo "Uso: $0 --instalar | --rodar" >&2; exit 1 ;;
esac
