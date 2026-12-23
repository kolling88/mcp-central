"""Regras da central: chave de assinatura, ativação do servidor do cliente, contato do agente, emissão da licença e
leitura do status recebido."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, select

from . import licensing
from .db import AiCost, Client, Heartbeat, aware, get_setting, log_event, set_setting, utcnow

KEY_SETTING = "assinatura.chave"
ACTIVATION_HOURS = 72
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sem 0/O e 1/I: o código é digitado à mão


@dataclass
class Rules:
    """Limites que decidem a situação de cada cliente. Editáveis em Configuração (ver central.alerts)."""

    disk_warn: float = 75.0
    disk_bad: float = 85.0
    silent_warn_h: int = 6
    silent_bad_h: int = 72
    license_warn_days: int = 10


RULES = Rules()  # um processo só: Configuração troca os valores aqui e grava no banco


class ServiceError(Exception):
    """Mensagem pronta para a tela ou para a resposta da API."""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Vault:
    """Cifra o que a central guarda em segredo (a chave que assina as licenças) com a CENTRAL_SECRET_KEY."""

    def __init__(self, secret: str):
        if not secret:
            raise ServiceError("Defina CENTRAL_SECRET_KEY no .env: ela protege a chave que assina as licenças.")
        self._f = Fernet(base64.urlsafe_b64encode(hashlib.sha256(("central:" + secret).encode()).digest()))

    def encrypt(self, text: str) -> str:
        return self._f.encrypt(text.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._f.decrypt(token.encode()).decode()
        except InvalidToken:
            raise ServiceError("A CENTRAL_SECRET_KEY mudou: a chave de assinatura guardada não abre mais. "
                               "Restaure a chave antiga do backup.") from None


def signing_key(db, vault: Vault) -> str:
    """Chave privada (PEM) que assina as licenças; criada na primeira vez."""
    stored = get_setting(db, KEY_SETTING)
    if stored:
        return vault.decrypt(stored)
    pem, _ = licensing.generate_key()
    set_setting(db, KEY_SETTING, vault.encrypt(pem))
    log_event(db, "chave.criada", "Chave de assinatura das licenças criada")
    db.commit()
    return pem


def public_key(db, vault: Vault) -> str:
    return licensing.public_of(signing_key(db, vault))


def fingerprint(public_b64: str) -> str:
    raw = licensing._unb64(public_b64)
    hexa = licensing.key_id(raw)
    return " ".join(hexa[i:i + 4] for i in range(0, 16, 4))


# ---------------------------------------------------------------- ativação -------------------------------------------


def new_activation_code(db, client: Client, actor: str = "") -> str:
    """Gera o código que o admin do cliente digita uma vez no painel dele. O código antigo e o token antigo param de
    valer: uma instalação copiada deixa de falar com a central."""
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
    code = "-".join(raw[i:i + 4] for i in range(0, 12, 4))
    client.activation_hash = _digest(raw)
    client.activation_expires_at = utcnow() + timedelta(hours=ACTIVATION_HOURS)
    client.token_hash = ""
    log_event(db, "ativacao.codigo", "Código de ativação gerado", client=client, actor=actor)
    return code


def _normalize_code(code: str) -> str:
    return "".join(ch for ch in str(code).upper() if ch.isalnum())


def activate(db, vault: Vault, code: str, info: dict, ip: str = "") -> dict:
    raw = _normalize_code(code)
    client = db.scalar(select(Client).where(Client.activation_hash == _digest(raw))) if len(raw) == 12 else None
    if client is None or not client.activation_hash:
        raise ServiceError("Código de ativação não encontrado. Confira o código ou gere outro na central.")
    if aware(client.activation_expires_at) is None or aware(client.activation_expires_at) < utcnow():
        raise ServiceError("Este código de ativação venceu. Gere outro na central.")
    token = secrets.token_urlsafe(32)
    client.token_hash, client.activation_hash, client.activation_expires_at = _digest(token), "", None
    client.install_id = secrets.token_hex(8)
    client.activated_at = client.last_seen_at = utcnow()
    client.mode, client.last_ip = "online", ip
    client.version = str(info.get("versao", ""))[:40]
    log_event(db, "ativacao.feita", f"Servidor ativado (versão {client.version or 'desconhecida'})", client=client,
              level="ok", detail=f"IP {ip}" if ip else "")
    return {"instalacao": client.install_id, "token": token, "chave_publica": public_key(db, vault),
            "cliente": client.name, "licenca": license_for(db, vault, client, how="ativacao")}


def client_by_token(db, token: str) -> Client | None:
    if not token:
        return None
    return db.scalar(select(Client).where(Client.token_hash == _digest(token)))


# ---------------------------------------------------------------- licença --------------------------------------------


def license_for(db, vault: Vault, client: Client, how: str = "contato", today: date | None = None,
                force: bool = False) -> str | None:
    """Licença atual do cliente, renovada quando preciso. Suspenso ou com o contrato vencido: não emite outra (o
    servidor do cliente segue com a que tem, até a carência acabar)."""
    today = today or utcnow().date()
    if client.suspended:
        return None
    until = today + timedelta(days=max(client.renew_days, 1))
    if client.contract_until:
        until = min(until, client.contract_until)
        if client.contract_until < today:
            return None
    fresh = (client.license_text and client.license_until == until and not force)
    if fresh:
        return client.license_text
    text = licensing.issue(signing_key(db, vault), cliente=client.name, max_usuarios=client.max_users,
                           valida_ate=until.isoformat(), carencia_dias=client.grace_days, plano=client.plan,
                           modulos=list(client.modules or []), instalacao=client.install_id)
    client.license_text, client.license_until, client.license_issued_at = text, until, utcnow()
    if how != "contato":
        log_event(db, "licenca.emitida", f"Licença emitida até {until.strftime('%d/%m/%Y')} ({client.max_users or 'sem limite de'} usuários)",
                  client=client, detail=how)
    return text


# ---------------------------------------------------------------- status ---------------------------------------------


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


MONTH_RE = re.compile(r"^20\d\d-(0[1-9]|1[0-2])$")


def clean_ai(raw: Any) -> dict | None:
    """Gasto de IA que o agente informa (mês atual e anterior). None = o servidor do cliente ainda não envia
    (versão anterior à 0.52.0) ou mandou algo que não dá para ler."""
    if not isinstance(raw, dict):
        return None

    def money(v: Any) -> float:
        n = _num(v)
        return round(n, 4) if n is not None and 0 <= n < 1e9 else 0.0

    def month(m: Any) -> dict | None:
        if not isinstance(m, dict) or not MONTH_RE.match(str(m.get("mes", ""))):
            return None
        keys = []
        for k in (m.get("chaves") if isinstance(m.get("chaves"), list) else [])[:30]:
            if isinstance(k, dict):
                medido = _num(k.get("medido"))
                keys.append({"provedor": str(k.get("provedor") or "")[:20], "nome": str(k.get("nome") or "")[:120],
                             "usd": money(k.get("usd")), "tokens": int(money(k.get("tokens"))),
                             "origem": str(k.get("origem") or "")[:12], "calculado": money(k.get("calculado")),
                             "medido": money(medido) if medido is not None else None})
        proj = _num(m.get("projetado"))
        return {"mes": str(m["mes"]), "usd": money(m.get("usd")), "tokens": int(money(m.get("tokens"))), "chaves": keys,
                "projetado": money(proj) if proj is not None else None}

    atual, anterior = month(raw.get("atual")), month(raw.get("anterior"))
    if atual is None:
        return None
    return {"moeda": "USD", "atual": atual, "anterior": anterior}


def save_ai(db, client: Client, ai: dict | None) -> None:
    """Guarda o gasto de cada mês informado (o do mês fechado fica para a cobrança mesmo depois de sair do status)."""
    for m in ((ai or {}).get("atual"), (ai or {}).get("anterior")):
        if not m:
            continue
        row = db.scalar(select(AiCost).where(AiCost.client_id == client.id, AiCost.month == m["mes"]))
        if row is None:
            row = AiCost(client_id=client.id, month=m["mes"])
            db.add(row)
        row.usd, row.tokens, row.keys, row.updated_at = m["usd"], m["tokens"], m["chaves"], utcnow()


def ai_columns(client: Client, now: datetime | None = None) -> dict[str, Any]:
    """As duas colunas da lista de clientes: gasto do mês atual e do mês anterior (UTC). Se o último status é de
    outro mês (o cliente parou de chamar), o que ele chamava de "atual" passa para a coluna certa."""
    today = (now or utcnow()).date()
    cur = today.strftime("%Y-%m")
    prev = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    ai = (client.status or {}).get("ia") or {}
    by_month = {m["mes"]: m for m in (ai.get("anterior"), ai.get("atual")) if m}
    return {"envia": bool(ai), "atual": by_month.get(cur), "anterior": by_month.get(prev), "mes_atual": cur, "mes_anterior": prev}


def ai_totals(clients: list[Client], now: datetime | None = None) -> dict[str, Any]:
    cols = [ai_columns(c, now) for c in clients]
    return {"atual": round(sum((c["atual"] or {}).get("usd", 0) for c in cols), 2),
            "anterior": round(sum((c["anterior"] or {}).get("usd", 0) for c in cols), 2),
            "projetado": round(sum(((c["atual"] or {}).get("projetado") or (c["atual"] or {}).get("usd", 0)) for c in cols), 2),
            "enviam": sum(1 for c in cols if c["envia"])}


def clean_status(raw: Any) -> dict:
    """Só o que a central espera do agente, com tamanhos limitados (o que vem do cliente não é confiável)."""
    raw = raw if isinstance(raw, dict) else {}

    def text(v: Any, n: int = 200) -> str:
        return str(v if v is not None else "")[:n]

    def items(v: Any, keys: tuple[str, ...], cap: int = 40) -> list[dict]:
        out = []
        for it in (v if isinstance(v, list) else [])[:cap]:
            if isinstance(it, dict):
                out.append({k: (it.get(k) if isinstance(it.get(k), (bool, int, float)) or it.get(k) is None
                                else text(it.get(k))) for k in keys})
        return out

    users = raw.get("usuarios") if isinstance(raw.get("usuarios"), dict) else {}
    backup = raw.get("backup") if isinstance(raw.get("backup"), dict) else {}
    lic = raw.get("licenca") if isinstance(raw.get("licenca"), dict) else {}
    return {
        "versao": text(raw.get("versao"), 40), "commit": text(raw.get("commit"), 40),
        "atualizado_em": text(raw.get("atualizado_em"), 40), "ligado_desde": text(raw.get("ligado_desde"), 40),
        "usuarios": {k: int(_num(users.get(k)) or 0) for k in ("ativos", "inativos", "admins", "limite")},
        "discos": items(raw.get("discos"), ("nome", "pct", "total", "usado")),
        "memoria_pct": _num(raw.get("memoria_pct")), "carga_pct": _num(raw.get("carga_pct")),
        "servicos": items(raw.get("servicos"), ("nome", "ok", "detalhe")),
        "conexoes": items(raw.get("conexoes"), ("nome", "banco", "ok", "ms", "detalhe")),
        "backup": {"ultimo": text(backup.get("ultimo"), 40), "ok": bool(backup.get("ok", True)),
                   "agendado": bool(backup.get("agendado", False))},
        "licenca": {"situacao": text(lic.get("situacao"), 20), "valida_ate": text(lic.get("valida_ate"), 20)},
        "incidentes": items(raw.get("incidentes"), ("quando", "texto", "nivel"), cap=20),
        "ia": clean_ai(raw.get("ia")),
    }


@dataclass
class Health:
    level: str = "ok"  # ok | warn | bad | off
    reasons: list[tuple[str, str]] = field(default_factory=list)  # (nível, texto)
    keys: list[str] = field(default_factory=list)  # o assunto de cada motivo (disco, contato...), na mesma ordem
    # marcados como resolvidos pelo administrador e que continuam acontecendo: (assunto, nível, texto, marcação)
    resolved: list[tuple[str, str, str, dict]] = field(default_factory=list)

    def add(self, level: str, text: str, key: str = "") -> None:
        self.reasons.append((level, text))
        self.keys.append(key or text)
        if _LEVELS[level] > _LEVELS[self.level]:
            self.level = level

    @property
    def label(self) -> str:
        return {"ok": "Tudo certo", "warn": "Atenção", "bad": "Crítico", "off": "Aguardando"}[self.level]

    @property
    def reason(self) -> str:
        worst = [t for lv, t in self.reasons if lv == self.level]
        return worst[0] if worst else ""


def main_disk(status: dict) -> float | None:
    pcts = [p for p in (_num(d.get("pct")) for d in (status or {}).get("discos", [])) if p is not None]
    return max(pcts) if pcts else None


_LEVELS = {"ok": 0, "off": 1, "warn": 2, "bad": 3}


def health(client: Client, now: datetime | None = None) -> Health:
    """Situação do cliente como o painel mostra: o que foi marcado como resolvido sai da conta enquanto a falha for a
    mesma. Se piorar (atenção para crítico), volta a aparecer."""
    full, marks = current_health(client, now), client.resolved_problems or {}
    if not marks:
        return full
    shown = Health()
    for key, (level, text) in zip(full.keys, full.reasons, strict=True):
        mark = marks.get(key)
        if mark and level in ("warn", "bad") and _LEVELS[level] <= _LEVELS.get(mark.get("nivel"), 0):
            shown.resolved.append((key, level, text, mark))
        else:
            shown.add(level, text, key)
    return shown


def current_health(client: Client, now: datetime | None = None) -> Health:
    """Situação do cliente pelo último status e pelo tempo sem contato, marcado como resolvido ou não."""
    now = now or utcnow()
    h, r = Health(), RULES
    st = client.status or {}
    seen = aware(client.last_seen_at)
    if client.suspended:
        h.add("warn", "Licença suspensa", "suspensa")
    if not client.token_hash and client.mode == "online":
        h.add("off", "Aguardando a ativação no servidor do cliente" if client.activation_hash else "Sem código de ativação", "ativacao")
        return h
    if client.mode == "online" and seen is not None:
        silent = now - seen
        hours = int(silent.total_seconds() // 3600)
        if hours >= r.silent_bad_h:
            h.add("bad", f"Sem contato há {silent.days} dias" if silent.days >= 2 else f"Sem contato há {hours} horas", "contato")
        elif hours >= r.silent_warn_h:
            h.add("warn", f"Sem contato há {hours} horas", "contato")
    disk = main_disk(st)
    if disk is not None and disk >= r.disk_bad:
        h.add("bad", f"Disco em {disk:.0f}%", "disco")
    elif disk is not None and disk >= r.disk_warn:
        h.add("warn", f"Disco em {disk:.0f}%", "disco")
    for c in st.get("conexoes", []):
        if c.get("ok") is False:
            h.add("bad", f"Conexão com o banco \"{c.get('nome')}\" falhando", f"conexao:{c.get('nome')}")
    for s in st.get("servicos", []):
        if s.get("ok") is False:
            h.add("bad", f"{s.get('nome')} fora do ar", f"servico:{s.get('nome')}")
    if st.get("backup", {}).get("agendado") and not st.get("backup", {}).get("ok", True):
        h.add("warn", "Backup atrasado ou com falha", "backup")
    if client.max_users and client.users is not None and client.users >= client.max_users:
        h.add("warn", f"No limite de usuários ({client.users} de {client.max_users})", "limite")
    if client.license_until:
        left = (client.license_until - now.date()).days
        if left < 0:
            h.add("bad" if left < -client.grace_days else "warn", f"Licença vencida há {-left} dia(s)", "licenca")
        elif client.mode == "arquivo" and left <= r.license_warn_days:
            h.add("warn", f"Licença por arquivo vence em {left} dia(s)", "licenca")
    return h


def sync_problems(db, client: Client, now: datetime | None = None) -> Health:
    """Compara o que pede atenção agora com o que já estava aberto para este cliente e registra só as mudanças:
    problema novo (ou que piorou) e problema resolvido. Cada registro novo fica marcado para o aviso por e-mail.
    Chamado a cada contato do agente e, de tempos em tempos, pelo vigia da central (cliente que parou de chamar)."""
    h = current_health(client, now)
    current = {k: [lv, t] for k, (lv, t) in zip(h.keys, h.reasons, strict=True) if lv in ("warn", "bad")}
    known = {k: (v if isinstance(v, list) else [v, k]) for k, v in (client.open_problems or {}).items()}
    for key, (level, text) in current.items():
        if key not in known or (known[key][0] == "warn" and level == "bad"):
            log_event(db, "status.problema", text, client=client, level=level, notify=True)
    marks = dict(client.resolved_problems or {})
    for key in marks:  # marcado e ainda não confirmado como normal: segue aberto, sem novo registro nem aviso
        if key not in current and key in known and not _confirmed_gone(client, key):
            current[key] = known[key]
    for key, (level, text) in known.items():
        if key not in current:
            title = "Voltou a fazer contato" if key == "contato" else (
                f"Voltou ao normal: {text}" if key in marks else f"Resolvido: {text}")
            log_event(db, "contato.voltou" if key == "contato" else "status.resolvido", title, client=client, level="ok",
                      notify=level == "bad" and key not in marks)
    # a marcação vale só para aquela ocorrência: some quando a falha acaba (ou piora), e a próxima abre de novo
    for key, mark in list(marks.items()):
        if key not in current or (
                key in current and _LEVELS[current[key][0]] > _LEVELS.get(mark.get("nivel"), 0)):
            del marks[key]
    client.resolved_problems, client.open_problems = marks, current
    return h


def _confirmed_gone(client: Client, key: str) -> bool:
    """Logo depois de reiniciar, o servidor do cliente ainda não testou as conexões e não as informa: isso não é a
    falha ter passado. Conexão e serviço só contam como normais quando o status diz que estão no ar."""
    kind, _, name = key.partition(":")
    field_name = {"conexao": "conexoes", "servico": "servicos"}.get(kind)
    if not field_name:
        return True
    return any(str(i.get("nome")) == name and i.get("ok") is True for i in (client.status or {}).get(field_name, []))


def resolve_problem(db, client: Client, key: str, actor: str = "") -> str:
    """Marca como resolvido um incidente aberto deste cliente. Devolve o texto dele."""
    h = health(client)
    for k, (level, text) in zip(h.keys, h.reasons, strict=True):
        if k == key and level in ("warn", "bad"):
            client.resolved_problems = {**(client.resolved_problems or {}),
                                        key: {"nivel": level, "por": actor, "em": utcnow().isoformat()}}
            log_event(db, "incidente.resolvido", f"Marcado como resolvido: {text}", client=client, level="ok", actor=actor)
            return text
    raise ServiceError("Esse incidente já não está aberto.")


def reopen_problem(db, client: Client, key: str, actor: str = "") -> None:
    marks = dict(client.resolved_problems or {})
    if marks.pop(key, None) is None:
        raise ServiceError("Esse incidente não está marcado como resolvido.")
    client.resolved_problems = marks
    h = health(client)
    text = next((t for k, (_lv, t) in zip(h.keys, h.reasons, strict=True) if k == key), key)
    log_event(db, "incidente.reaberto", f"Reaberto: {text}", client=client, actor=actor)


def contact(db, vault: Vault, client: Client, raw_status: Any, ip: str = "", history_days: int = 90) -> dict:
    """Um contato do agente: guarda o status, registra o que mudou e devolve a licença atual."""
    st = clean_status(raw_status)
    old_version = client.version
    client.status, client.last_seen_at, client.last_ip = st, utcnow(), ip
    client.version = st["versao"] or client.version
    client.users = st["usuarios"]["ativos"]
    if old_version and client.version != old_version:
        log_event(db, "versao.mudou", f"Atualizou de {old_version} para {client.version}", client=client, level="ok")
    save_ai(db, client, st["ia"])
    after = sync_problems(db, client)
    db.add(Heartbeat(client_id=client.id, version=client.version, users=client.users, disk_pct=main_disk(st),
                     level=after.level))
    db.execute(delete(Heartbeat).where(Heartbeat.client_id == client.id,
                                       Heartbeat.at < utcnow() - timedelta(days=history_days)))
    return {"licenca": license_for(db, vault, client), "suspensa": client.suspended, "cliente": client.name}
