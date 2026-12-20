"""Versões do MCP Server guardadas e entregues pela central.

A central busca o código no GitHub (só ela tem o token), monta o pacote da versão e guarda. O servidor de cada cliente
baixa o pacote daqui: não precisa de GitHub, Docker Hub nem PyPI.

Um pacote é uma pasta ``<dados>/pacotes/<versão>/`` com:

- ``codigo.bundle``: o histórico do git até o commit da versão (o cliente avança o clone dele com ``git fetch``);
- ``imagem.tar.gz``: a imagem do app já montada (``docker load``);
- o manifesto assinado (guardado no banco), com o tamanho e o SHA-256 de cada arquivo. O cliente confere a assinatura
  com a mesma chave das licenças e só então usa os arquivos.

Quem monta é o ``deploy/montador.sh``, no servidor da central (fora do contêiner, que não recebe o Docker). A central
grava o pedido em ``<dados>/montagem/pedido.json``; o montador escreve o andamento em ``estado.json`` e, ao fim, chama
``central versao-registrar``."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

from sqlalchemy import select

from . import licensing
from .db import Client, Release, get_setting, log_event, set_setting, utcnow
from .service import ServiceError, Vault, signing_key

PREFIX = "MCPPKG1"
FILES = ("codigo.bundle", "imagem.tar.gz")
BRANCH = "central-pacote"  # nome do ramo dentro do codigo.bundle
REPO, TOKEN, REF = "github.repo", "github.token", "github.ramo"
SEEN = "github.visto"  # JSON do último "Conferir GitHub"
POLICIES = {"ultima": "Última versão publicada", "fixa": "Versão fixa", "parada": "Não atualizar"}
VERSION_RE = re.compile(r"^\d+(\.\d+){1,3}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split(".")) if VERSION_RE.match(version or "") else (0,)


def packages_dir(data_dir: str) -> Path:
    return Path(data_dir) / "pacotes"


def build_dir(data_dir: str) -> Path:
    return Path(data_dir) / "montagem"


# ---------------------------------------------------------------- GitHub ---------------------------------------------


def github_config(db, vault: Vault) -> dict[str, str]:
    enc = get_setting(db, TOKEN)
    return {"repo": get_setting(db, REPO), "ramo": get_setting(db, REF) or "main", "token": vault.decrypt(enc) if enc else ""}


def save_github(db, vault: Vault, repo: str, ramo: str, token: str, actor: str = "") -> None:
    """Guarda repositório e ramo; o token só muda quando vem um novo (campo vazio mantém o que está guardado)."""
    repo = repo.strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if repo and not REPO_RE.match(repo):
        raise ServiceError("Repositório inválido. Use dono/nome, por exemplo: suaempresa/mcp-server")
    ramo = ramo.strip() or "main"
    if not re.match(r"^[A-Za-z0-9_./-]{1,100}$", ramo) or ".." in ramo:
        raise ServiceError("Nome de ramo inválido.")
    set_setting(db, REPO, repo)
    set_setting(db, REF, ramo)
    if token.strip():
        set_setting(db, TOKEN, vault.encrypt(token.strip()))
    log_event(db, "github.configurado", f"GitHub configurado: {repo or 'sem repositório'} ({ramo})", actor=actor)


async def github_latest(repo: str, ramo: str, token: str) -> dict[str, str]:
    """Commit na ponta do ramo e a versão que está no pyproject.toml dele. Só leitura."""
    import httpx2 as httpx

    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "mcp-central"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=20, headers=headers, base_url="https://api.github.com") as c:
            r = await c.get(f"/repos/{repo}/commits/{ramo}")
            if r.status_code in (401, 403):
                raise ServiceError("O GitHub recusou o token. Confira se ele vale e se lê este repositório.")
            if r.status_code in (404, 422):
                raise ServiceError(f"O GitHub não achou {repo} no ramo {ramo} (ou o token não enxerga o repositório).")
            if r.status_code != 200:
                raise ServiceError(f"O GitHub respondeu {r.status_code}.")
            data = r.json()
            sha = str(data.get("sha", ""))
            raw = await c.get(f"/repos/{repo}/contents/pyproject.toml", params={"ref": sha},
                              headers={"Accept": "application/vnd.github.raw+json"})
    except httpx.HTTPError as e:
        raise ServiceError(f"Sem resposta do GitHub: {(str(e).splitlines() or [type(e).__name__])[0][:200]}") from None
    found = re.search(r'^version\s*=\s*"([^"]+)"', raw.text if raw.status_code == 200 else "", re.MULTILINE)
    if not COMMIT_RE.match(sha) or not found or not VERSION_RE.match(found.group(1)):
        raise ServiceError("Não consegui ler a versão no pyproject.toml desse ramo.")
    commit = data.get("commit") or {}
    return {"versao": found.group(1), "commit": sha, "quando": str((commit.get("committer") or {}).get("date", "")),
            "titulo": str(commit.get("message", "")).splitlines()[0][:200] if commit.get("message") else ""}


def remember_seen(db, seen: dict[str, str]) -> None:
    set_setting(db, SEEN, json.dumps({**seen, "conferido_em": utcnow().isoformat()}))


def last_seen(db) -> dict[str, str]:
    try:
        data = json.loads(get_setting(db, SEEN) or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------- montagem -------------------------------------------


def build_state(data_dir: str) -> dict[str, Any]:
    """Andamento que o montador escreve (fase, quando, fim do log)."""
    try:
        data = json.loads((build_dir(data_dir) / "estado.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def building(db) -> Release | None:
    return db.scalar(select(Release).where(Release.status.in_(("pedido", "montando"))))


def request_build(db, data_dir: str, version: str, commit: str, title: str = "", actor: str = "") -> Release:
    """Pede ao montador o pacote de um commit. Uma montagem por vez."""
    if not VERSION_RE.match(version) or not COMMIT_RE.match(commit):
        raise ServiceError("Versão ou commit inválido. Confira o GitHub de novo.")
    if building(db) is not None:
        raise ServiceError("Já há uma versão sendo montada. Espere terminar.")
    row = db.scalar(select(Release).where(Release.version == version))
    if row is not None and row.status == "pronta":
        if row.commit == commit:
            raise ServiceError(f"A versão {version} já está guardada.")
        raise ServiceError(f"A versão {version} já está guardada com outro commit. Suba o número da versão no "
                           "repositório ou exclua a guardada antes.")
    if row is None:
        row = Release(version=version)
        db.add(row)
    row.commit, row.status, row.error, row.title, row.created_by = commit, "pedido", "", title[:200], actor
    row.created_at, row.published = utcnow(), False
    db.flush()
    folder = build_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "estado.json").unlink(missing_ok=True)
    tmp = folder / "pedido.tmp"
    tmp.write_text(json.dumps({"id": row.id, "versao": version, "commit": commit}), encoding="utf-8")
    tmp.replace(folder / "pedido.json")  # o montador vigia este arquivo
    log_event(db, "versao.pedida", f"Montagem da versão {version} pedida", detail=commit[:12], actor=actor)
    return row


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sign_manifest(private_pem: str, payload: dict) -> str:
    key = licensing._private(private_pem)
    raw = key.public_key().public_bytes_raw()
    body = json.dumps({**payload, "chave": licensing.key_id(raw)}, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode()
    return f"{PREFIX}.{licensing._b64(body)}.{licensing._b64(key.sign(body))}"


def read_manifest(text: str) -> dict:
    """O conteúdo de um manifesto, sem conferir a assinatura (quem confere é o servidor do cliente)."""
    parts = "".join(str(text).split()).split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        raise ServiceError("Manifesto inválido.")
    return json.loads(licensing._unb64(parts[1]))


def register(db, vault: Vault, data_dir: str, version: str, commit: str) -> Release:
    """Fim da montagem: confere os arquivos do pacote, calcula os SHA-256 e assina o manifesto."""
    row = db.scalar(select(Release).where(Release.version == version))
    if row is None or row.commit != commit:
        raise ServiceError(f"A central não pediu a montagem da versão {version} com esse commit.")
    folder = packages_dir(data_dir) / version
    files = []
    for name in FILES:
        path = folder / name
        if not path.is_file() or path.stat().st_size == 0:
            raise ServiceError(f"Falta o arquivo {name} no pacote da versão {version}.")
        files.append({"nome": name, "tamanho": path.stat().st_size, "sha256": _sha256(path)})
    row.manifest = sign_manifest(signing_key(db, vault), {
        "v": 1, "versao": version, "commit": commit, "criado_em": utcnow().replace(microsecond=0).isoformat(),
        "ramo": BRANCH, "imagem": f"mcpserver:pacote-{commit[:12]}", "arquivos": files})
    row.files, row.size = files, sum(f["tamanho"] for f in files)
    row.status, row.error, row.ready_at = "pronta", "", utcnow()
    log_event(db, "versao.pronta", f"Versão {version} guardada na central", level="ok",
              detail=f"{row.size / 1048576:.0f} MB")
    return row


def fail(db, version: str, message: str) -> None:
    row = db.scalar(select(Release).where(Release.version == version))
    if row is None or row.status == "pronta":
        return
    row.status, row.error = "falhou", message.strip()[:2000] or "A montagem falhou."
    log_event(db, "versao.falhou", f"A montagem da versão {version} falhou", level="bad", detail=row.error[:300])


def set_published(db, row: Release, published: bool, actor: str = "") -> None:
    if row.status != "pronta":
        raise ServiceError("Só dá para publicar uma versão que terminou de montar.")
    row.published = published
    log_event(db, "versao.publicada" if published else "versao.retirada",
              f"Versão {row.version} {'publicada para os clientes' if published else 'retirada'}", actor=actor,
              level="ok" if published else "warn")


def remove(db, data_dir: str, row: Release, actor: str = "") -> None:
    if row.status in ("pedido", "montando"):
        raise ServiceError("Esta versão está sendo montada. Espere terminar.")
    pinned = db.scalar(select(Client.name).where(Client.update_policy == "fixa", Client.pinned_version == row.version))
    if pinned:
        raise ServiceError(f"O cliente {pinned} está fixado nesta versão. Troque a versão dele antes.")
    shutil.rmtree(packages_dir(data_dir) / row.version, ignore_errors=True)
    log_event(db, "versao.excluida", f"Versão {row.version} excluída da central", actor=actor, level="warn")
    db.delete(row)


# ---------------------------------------------------------------- o que cada cliente recebe --------------------------


def latest_published(db) -> Release | None:
    rows = db.scalars(select(Release).where(Release.status == "pronta", Release.published.is_(True))).all()
    return max(rows, key=lambda r: version_key(r.version), default=None)


def target_for(db, client: Client) -> Release | None:
    """A versão que este cliente deve ter, conforme a política dele. None = a central não manda atualizar."""
    if client.suspended or client.update_policy == "parada":
        return None
    if client.update_policy == "fixa":
        return db.scalar(select(Release).where(Release.version == client.pinned_version, Release.status == "pronta"))
    return latest_published(db)


def offer(db, client: Client) -> dict | None:
    """O que vai na resposta do contato: a versão liberada, quando é outra que não a instalada. Nunca manda voltar
    para uma versão mais antiga, a não ser que o cliente esteja fixado nela."""
    row = target_for(db, client)
    if row is None or row.version == client.version:
        return None
    if client.update_policy != "fixa" and version_key(row.version) <= version_key(client.version):
        return None
    return {"versao": row.version, "commit": row.commit, "tamanho": row.size, "titulo": row.title}


def may_download(db, client: Client, row: Release | None) -> bool:
    if row is None or row.status != "pronta" or client.suspended:
        return False
    return row.published or (client.update_policy == "fixa" and client.pinned_version == row.version)


def file_path(data_dir: str, row: Release, name: str) -> Path | None:
    if name not in FILES:
        return None
    path = packages_dir(data_dir) / row.version / name
    return path if path.is_file() else None
