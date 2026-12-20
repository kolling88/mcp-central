"""Regras de alerta, vigia e avisos por e-mail.

- As regras (limites de disco, horas sem contato, dias de aviso da licença) ficam no banco e valem para todos os
  clientes; ``service.RULES`` é a cópia em uso.
- O vigia roda dentro da central, a cada minuto: confere os clientes que pararam de chamar (quem não chama não
  dispara nada sozinho), registra o que mudou e envia os e-mails pendentes.
- E-mail: um por acontecimento marcado (problema novo, problema que piorou, crítico resolvido), para os destinatários
  de Configuração. A senha do SMTP fica cifrada. Falha de envio aparece em Configuração e não trava o vigia."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import smtplib
import ssl
from dataclasses import asdict
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any

from sqlalchemy import select

from . import service
from .db import Client, Event, get_setting, log_event, set_setting, utcnow
from .service import Rules, ServiceError, Vault

log = logging.getLogger("central.alertas")
RULES, MAIL, MAIL_PASSWORD, MAIL_STATE = "alertas.regras", "alertas.email", "alertas.email_senha", "alertas.email_estado"
WATCH_EVERY_S = 60
MAIL_TIMEOUT_S = 20
MAX_AGE = timedelta(hours=24)  # aviso mais velho que isso não é mais enviado (central parada, SMTP fora)
MAIL_DEFAULTS: dict[str, Any] = {"ligado": False, "host": "", "porta": 587, "seguranca": "starttls", "usuario": "",
                                 "de": "", "para": "", "nivel": "bad"}
LIMITS = {"disk_warn": (1, 99), "disk_bad": (1, 100), "silent_warn_h": (1, 24 * 30), "silent_bad_h": (1, 24 * 90),
          "license_warn_days": (1, 90)}


# ---------------------------------------------------------------- regras ---------------------------------------------


def load_rules(db) -> Rules:
    """Lê as regras do banco para ``service.RULES`` (na subida da central e depois de salvar)."""
    try:
        data = json.loads(get_setting(db, RULES) or "{}")
    except ValueError:
        data = {}
    fresh = Rules()
    for name, (low, high) in LIMITS.items():
        with contextlib.suppress(TypeError, ValueError, KeyError):
            setattr(fresh, name, type(getattr(fresh, name))(min(max(float(data[name]), low), high)))
    service.RULES.__dict__.update(asdict(fresh))
    return service.RULES


def save_rules(db, form: Any, actor: str = "") -> None:
    values: dict[str, float] = {}
    for name, (low, high) in LIMITS.items():
        try:
            v = float(str(form.get(name, "")).replace(",", "."))
        except ValueError:
            raise ServiceError("Confira os números das regras de alerta.") from None
        if not low <= v <= high:
            raise ServiceError(f"Valor fora do aceito nas regras de alerta (entre {low} e {high}).")
        values[name] = v
    if values["disk_warn"] >= values["disk_bad"]:
        raise ServiceError("No disco, o limite de atenção precisa ser menor que o crítico.")
    if values["silent_warn_h"] >= values["silent_bad_h"]:
        raise ServiceError("Sem contato: as horas de atenção precisam ser menos que as do crítico.")
    set_setting(db, RULES, json.dumps(values))
    log_event(db, "alertas.regras", "Regras de alerta alteradas", actor=actor)
    load_rules(db)


# ---------------------------------------------------------------- e-mail ---------------------------------------------


def mail_config(db) -> dict[str, Any]:
    try:
        data = json.loads(get_setting(db, MAIL) or "{}")
    except ValueError:
        data = {}
    cfg = {**MAIL_DEFAULTS, **{k: v for k, v in (data if isinstance(data, dict) else {}).items() if k in MAIL_DEFAULTS}}
    cfg["tem_senha"] = bool(get_setting(db, MAIL_PASSWORD))
    return cfg


def mail_state(db) -> dict[str, Any]:
    try:
        data = json.loads(get_setting(db, MAIL_STATE) or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def recipients(cfg: dict) -> list[str]:
    return [a.strip() for a in str(cfg.get("para", "")).replace(";", ",").split(",") if a.strip()]


def save_mail(db, vault: Vault, form: Any, actor: str = "") -> None:
    """Guarda o SMTP e os destinatários. Senha vazia mantém a guardada."""
    try:
        port = int(form.get("porta") or 587)
    except ValueError:
        raise ServiceError("Porta do SMTP inválida.") from None
    cfg = {"ligado": bool(form.get("ligado")), "host": str(form.get("host", "")).strip()[:200], "porta": port,
           "seguranca": str(form.get("seguranca", "starttls")), "usuario": str(form.get("usuario", "")).strip()[:200],
           "de": str(form.get("de", "")).strip()[:200], "para": str(form.get("para", "")).strip()[:1000],
           "nivel": "warn" if form.get("nivel") == "warn" else "bad"}
    if cfg["seguranca"] not in ("starttls", "ssl", "nenhuma") or not 1 <= port <= 65535:
        raise ServiceError("Confira a porta e o tipo de segurança do SMTP.")
    bad = [a for a in [*recipients(cfg), *( [cfg["de"]] if cfg["de"] else [])] if "@" not in a or " " in a or "\n" in a]
    if bad:
        raise ServiceError(f"Endereço de e-mail inválido: {bad[0]}")
    if cfg["ligado"] and not (cfg["host"] and cfg["de"] and recipients(cfg)):
        raise ServiceError("Para ligar os avisos, informe o servidor SMTP, o remetente e pelo menos um destinatário.")
    set_setting(db, MAIL, json.dumps(cfg))
    if str(form.get("senha", "")):
        set_setting(db, MAIL_PASSWORD, vault.encrypt(str(form.get("senha"))))
    elif form.get("apagar_senha"):
        set_setting(db, MAIL_PASSWORD, "")
    log_event(db, "alertas.email", "Avisos por e-mail " + ("ligados" if cfg["ligado"] else "desligados"), actor=actor)


def _smtp_send(cfg: dict, password: str, subject: str, body: str) -> None:
    """Envio em si (bloqueante: roda numa thread). Levanta ServiceError com a causa em uma linha."""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg["de"], ", ".join(recipients(cfg)), subject
    msg["Date"], msg["Message-ID"] = formatdate(localtime=False), make_msgid(domain="central.mcp")
    msg.set_content(body)
    try:
        ctx = ssl.create_default_context()
        if cfg["seguranca"] == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(cfg["host"], cfg["porta"], timeout=MAIL_TIMEOUT_S, context=ctx)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["porta"], timeout=MAIL_TIMEOUT_S)
        with server:
            if cfg["seguranca"] == "starttls":
                server.starttls(context=ctx)
            if cfg["usuario"]:
                server.login(cfg["usuario"], password)
            server.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        raise ServiceError(f"O servidor de e-mail recusou ou não respondeu: {(str(e).splitlines() or [type(e).__name__])[0][:200]}") from None


async def send(db, vault: Vault, subject: str, body: str, sender: Any = None) -> None:
    cfg = mail_config(db)
    if not (cfg["host"] and cfg["de"] and recipients(cfg)):
        raise ServiceError("Informe o servidor SMTP, o remetente e pelo menos um destinatário.")
    enc = get_setting(db, MAIL_PASSWORD)
    await asyncio.to_thread(sender or _smtp_send, cfg, vault.decrypt(enc) if enc else "", subject, body)


def _subject(e: Event, name: str) -> str:
    tag = {"bad": "Crítico", "warn": "Atenção", "ok": "Resolvido"}.get(e.level, "Aviso")
    return f"[Central MCP] {tag}: {name}: {e.title}"[:200]


def _body(e: Event, client: Client | None, public_url: str) -> str:
    lines = [e.title, "", f"Cliente: {client.name if client else '-'}"]
    if client is not None:
        seen = service.aware(client.last_seen_at)
        lines += [f"Versão instalada: {client.version or '-'}",
                  f"Último contato: {seen.strftime('%d/%m/%Y %H:%M UTC') if seen else 'nunca'}"]
        if public_url:
            lines += ["", f"Ficha do cliente: {public_url.rstrip('/')}/clientes/{client.id}"]
    lines += ["", "Aviso automático da central do MCP Server. Para mudar quem recebe: Configuração › Avisos por e-mail."]
    return "\n".join(lines)


async def deliver(sf: Any, vault: Vault, public_url: str = "", sender: Any = None) -> int:
    """Envia os avisos pendentes. Devolve quantos saíram. Com os avisos desligados, só dá baixa nos pendentes."""
    sent = 0
    with sf() as db:
        cfg = mail_config(db)
        pending = db.scalars(select(Event).where(Event.notify.is_(True), Event.notified_at.is_(None)).order_by(Event.id).limit(30)).all()
        for e in pending:
            wanted = cfg["ligado"] and (e.level == "bad" or cfg["nivel"] == "warn" or (e.level == "ok")) \
                and service.aware(e.at) > utcnow() - MAX_AGE
            if wanted:
                client = db.get(Client, e.client_id) if e.client_id else None
                try:
                    await send(db, vault, _subject(e, client.name if client else "central"), _body(e, client, public_url), sender)
                except ServiceError as err:
                    state = mail_state(db)
                    if state.get("erro") != str(err):
                        log_event(db, "alertas.falha", "Não consegui enviar o aviso por e-mail", level="warn", detail=str(err))
                    set_setting(db, MAIL_STATE, json.dumps({**state, "erro": str(err), "erro_em": utcnow().isoformat()}))
                    db.commit()
                    return sent  # tenta de novo na próxima volta, sem perder os pendentes
                sent += 1
                set_setting(db, MAIL_STATE, json.dumps({"ultimo_envio": utcnow().isoformat(), "erro": ""}))
            e.notified_at = utcnow()
            db.commit()
    return sent


# ---------------------------------------------------------------- vigia ----------------------------------------------


def sweep(sf: Any) -> None:
    """Confere todos os clientes pelo relógio: quem parou de chamar, licença que venceu no meio do silêncio."""
    with sf() as db:
        for client in db.scalars(select(Client)).all():
            service.sync_problems(db, client)
        db.commit()


class Watcher:
    def __init__(self, sf: Any, vault: Vault, public_url: str = "") -> None:
        self.sf, self.vault, self.public_url = sf, vault, public_url
        self._task: asyncio.Task | None = None

    async def once(self, sender: Any = None) -> int:
        await asyncio.to_thread(sweep, self.sf)
        return await deliver(self.sf, self.vault, self.public_url, sender)

    async def _loop(self) -> None:
        while True:
            try:
                await self.once()
            except asyncio.CancelledError:
                raise
            except Exception:  # o vigia nunca derruba a central
                log.exception("vigia da central falhou")
            await asyncio.sleep(WATCH_EVERY_S)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
