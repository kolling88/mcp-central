"""Aplicação da central: a API que o agente do cliente chama (só ele chama a central; a central nunca chama o
cliente) e o painel do administrador."""

from __future__ import annotations

import contextlib
import hmac
import secrets
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from sqlalchemy import func, select
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__, alerts, hostinfo, licensing, releases, service
from .config import Settings
from .db import Admin, AiCost, Client, Event, Heartbeat, Release, aware, log_event, make_session_factory, utcnow
from .passwords import hash_password, password_problem, verify_password
from .service import ServiceError, Vault

HERE = Path(__file__).parent
TZ = ZoneInfo("America/Sao_Paulo")
MAX_BODY = 256 * 1024
MODULES = ["Chat IA", "Painéis de BI", "Claude Desktop", "ChatGPT", "Banco local"]


class Throttle:
    """Limite simples por chave (IP), na memória: N tentativas por janela."""

    def __init__(self, limit: int, window_s: int):
        self.limit, self.window, self.hits = limit, window_s, defaultdict(deque)

    def blocked(self, key: str) -> bool:
        q, now = self.hits[key], time.monotonic()
        while q and now - q[0] > self.window:
            q.popleft()
        return len(q) >= self.limit

    def hit(self, key: str) -> None:
        self.hits[key].append(time.monotonic())


def _local(d: datetime | str | None, fmt: str = "%d/%m/%Y %H:%M") -> str:
    if isinstance(d, str):
        try:
            d = datetime.fromisoformat(d)
        except ValueError:
            return "—"
    d = aware(d)
    return d.astimezone(TZ).strftime(fmt) if d else "—"


def _ago(d: datetime | None) -> str:
    d = aware(d)
    if d is None:
        return "nunca"
    s = int((utcnow() - d).total_seconds())
    if s < 90:
        return "agora"
    if s < 3600:
        return f"há {s // 60} min"
    if s < 172800:
        return f"há {s // 3600} h"
    return f"há {s // 86400} dias"


def _size(n: float | None) -> str:
    """Tamanho para gente ler: 1,5 GB, 320 MB."""
    if n is None:
        return "—"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return (f"{n:.0f} {unit}" if unit in ("B", "KB", "MB") or n >= 100 else f"{n:.1f} {unit}").replace(".", ",")
        n /= 1024
    return "—"


def _usd(v: float | None) -> str:
    """Valor em dólar no formato daqui: US$ 1.234,56."""
    if v is None:
        return "—"
    return "US$ " + f"{float(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _month(m: str | None) -> str:
    """2026-12 vira 12/2026."""
    return f"{m[5:7]}/{m[:4]}" if m and len(m) == 7 else "—"


def _span(seconds: float | None) -> str:
    """Há quanto tempo: 3 dias e 4 h, 2 h e 10 min, 40 s."""
    if seconds is None:
        return "—"
    s = int(seconds)
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    if d:
        return f"{d} dia{'s' if d > 1 else ''} e {h} h"
    if h:
        return f"{h} h e {m} min"
    return f"{m} min" if m else f"{s} s"


def _br(d: date | None) -> str:
    return d.strftime("%d/%m/%Y") if d else "—"


def _last_backup(data_dir: str) -> dict[str, Any]:
    """O backup.sh deixa a data do último backup em <dados>/.ultimo-backup."""
    try:
        when = datetime.fromisoformat((Path(data_dir) / ".ultimo-backup").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return {"quando": None, "atrasado": True}
    return {"quando": when, "atrasado": utcnow() - aware(when) > timedelta(hours=50)}


def create_app(settings: Settings) -> Starlette:
    sf = make_session_factory(settings.database_url)
    vault = Vault(settings.secret_key)
    with sf() as db:
        service.signing_key(db, vault)  # cria na primeira subida; falha cedo se a chave mestra mudou
        alerts.load_rules(db)
    watcher = alerts.Watcher(sf, vault, settings.public_url)
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape(["html"]))
    env.filters.update(local=_local, ago=_ago, br=_br, size=_size, span=_span, usd=_usd, month=_month)
    login_throttle, api_throttle = Throttle(8, 600), Throttle(20, 600)

    def ip_of(request: Request) -> str:
        return request.client.host if request.client else ""

    def csrf_of(request: Request) -> str:
        if "csrf" not in request.session:
            request.session["csrf"] = secrets.token_urlsafe(24)
        return request.session["csrf"]

    def flash(request: Request, text: str, kind: str = "ok") -> None:
        request.session["flash"] = [*request.session.get("flash", []), [kind, text]]

    def render(request: Request, template: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
        with sf() as db:
            attention = sum(1 for c in db.scalars(select(Client)) if service.health(c).level in ("warn", "bad"))
        html = env.get_template(template).render(
            request=request, path=request.url.path, admin=request.session.get("admin"), version=__version__,
            messages=request.session.pop("flash", []), attention=attention, health=service.health,
            ai_of=service.ai_columns, ai_totals=service.ai_totals,
            csrf=Markup(f'<input type="hidden" name="csrf" value="{csrf_of(request)}">'), **ctx)
        return HTMLResponse(html, status_code=status_code, headers={"Cache-Control": "private, no-store"})

    def go(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def panel(handler):
        """Exige login; nos POST, confere o CSRF."""
        async def wrapped(request: Request) -> Response:
            if not request.session.get("admin"):
                return go("/entrar")
            if request.method == "POST":
                form = await request.form()
                if not hmac.compare_digest(str(form.get("csrf", "")), csrf_of(request)):
                    return PlainTextResponse("Sessão vencida. Volte e tente de novo.", status_code=403)
            return await handler(request)
        return wrapped

    def actor(request: Request) -> str:
        return str(request.session.get("admin") or "")

    # ------------------------------------------------------------ API do agente --------------------------------------

    async def _json(request: Request) -> dict:
        body = await request.body()
        if len(body) > MAX_BODY:
            raise ServiceError("Pedido grande demais.")
        try:
            import json

            data = json.loads(body or b"{}")
        except ValueError:
            raise ServiceError("Pedido inválido.") from None
        if not isinstance(data, dict):
            raise ServiceError("Pedido inválido.")
        return data

    async def api_activate(request: Request) -> Response:
        ip = ip_of(request)
        if api_throttle.blocked(ip):
            return JSONResponse({"erro": "Muitas tentativas. Espere alguns minutos."}, status_code=429)
        api_throttle.hit(ip)
        try:
            data = await _json(request)
            with sf() as db:
                out = service.activate(db, vault, str(data.get("codigo", "")), data, ip)
                db.commit()
        except ServiceError as e:
            return JSONResponse({"erro": str(e)}, status_code=400)
        return JSONResponse({**out, "intervalo_s": settings.contact_minutes * 60})

    async def api_contact(request: Request) -> Response:
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        try:
            data = await _json(request)
        except ServiceError as e:
            return JSONResponse({"erro": str(e)}, status_code=400)
        with sf() as db:
            client = service.client_by_token(db, token)
            if client is None:
                # token trocado (novo código de ativação gerado) ou cliente removido: o agente avisa o admin de lá
                return JSONResponse({"erro": "Esta instalação não está mais ativada na central."}, status_code=401)
            out = service.contact(db, vault, client, data.get("status"), ip_of(request), settings.history_days)
            offer = releases.offer(db, client)
            db.commit()
        return JSONResponse({**out, "intervalo_s": settings.contact_minutes * 60, "versao_liberada": offer})

    async def api_release(request: Request) -> Response:
        """Manifesto assinado de uma versão, ou um arquivo do pacote. Só para instalação ativada, e só de versão
        publicada (ou fixada para este cliente)."""
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        name = request.path_params.get("arquivo", "")
        with sf() as db:
            client = service.client_by_token(db, token)
            if client is None:
                return JSONResponse({"erro": "Esta instalação não está mais ativada na central."}, status_code=401)
            row = db.scalar(select(Release).where(Release.version == request.path_params["versao"]))
            if not releases.may_download(db, client, row):
                return JSONResponse({"erro": "Esta versão não está liberada para este cliente."}, status_code=404)
            if not name:
                return JSONResponse({"manifesto": row.manifest})
            path = releases.file_path(settings.data_dir, row, name)
            if path is None:
                return JSONResponse({"erro": "Arquivo não encontrado no pacote."}, status_code=404)
            if not request.headers.get("range"):
                log_event(db, "versao.baixada", f"Baixou {name} da versão {row.version}", client=client)
                db.commit()
        return FileResponse(path, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})

    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": True, "versao": __version__})

    # ------------------------------------------------------------ login -----------------------------------------------

    async def login(request: Request) -> Response:
        if request.method == "POST":
            form = await request.form()
            ip = ip_of(request)
            if not hmac.compare_digest(str(form.get("csrf", "")), csrf_of(request)):
                return go("/entrar")
            if login_throttle.blocked(ip):
                flash(request, "Muitas tentativas. Espere 10 minutos.", "erro")
                return go("/entrar")
            with sf() as db:
                row = db.scalar(select(Admin).where(Admin.username == str(form.get("usuario", "")).strip().lower()))
                ok = verify_password(str(form.get("senha", "")), row.password_hash if row else "scrypt$1$1$1$AA==$AA==")
                if row is not None and ok:
                    row.last_login_at = utcnow()
                    db.commit()
                    request.session.clear()
                    request.session["admin"] = row.username
                    return go("/")
            login_throttle.hit(ip)
            flash(request, "Usuário ou senha incorretos.", "erro")
            return go("/entrar")
        html = env.get_template("login.html").render(
            messages=request.session.pop("flash", []), version=__version__,
            csrf=Markup(f'<input type="hidden" name="csrf" value="{csrf_of(request)}">'))
        return HTMLResponse(html)

    async def logout(request: Request) -> Response:
        request.session.clear()
        return go("/entrar")

    # ------------------------------------------------------------ painel ----------------------------------------------

    @panel
    async def overview(request: Request) -> Response:
        with sf() as db:
            clients = db.scalars(select(Client).order_by(Client.name)).all()
            events = db.scalars(select(Event).where(Event.client_id.is_not(None)).order_by(Event.at.desc()).limit(8)).all()
            names = {c.id: c.name for c in clients}
        hs = {c.id: service.health(c) for c in clients}
        versions: dict[str, int] = {}
        for c in clients:
            if c.version:
                versions[c.version] = versions.get(c.version, 0) + 1
        att = [c for c in clients if hs[c.id].level in ("warn", "bad")]
        return render(request, "overview.html", clients=clients, hs=hs, att=att, events=events, names=names,
                      versions=sorted(versions.items(), key=lambda kv: [int(p) if p.isdigit() else 0 for p in kv[0].split(".")], reverse=True),
                      totals={"usados": sum(c.users or 0 for c in clients), "limite": sum(c.max_users for c in clients)},
                      **_server())

    def _server() -> dict[str, Any]:
        """O servidor da própria central e o que ele guarda para distribuir (bloco da Visão geral, lido de novo a
        cada poucos segundos pela página)."""
        with sf() as db:
            rows = sorted(db.scalars(select(Release)).all(), key=lambda r: releases.version_key(r.version), reverse=True)
            installed: dict[str, int] = defaultdict(int)
            for v in db.scalars(select(Client.version).where(Client.version != "")):
                installed[v] += 1
            latest = releases.latest_published(db)
            dist = {"linhas": [{"versao": r.version, "commit": r.commit[:7], "situacao": r.status, "publicada": r.published,
                                "tamanho": r.size, "pronta_em": r.ready_at, "clientes": installed.get(r.version, 0)} for r in rows],
                    "publicada": latest.version if latest else "", "conferido": releases.last_seen(db),
                    "montando": (releases.building(db) or Release(version="")).version,
                    "ocupado": sum(r.size or 0 for r in rows if r.status == "pronta")}
            last_contact = db.scalar(select(func.max(Client.last_seen_at)))
        srv = hostinfo.snapshot(settings.data_dir)
        rules = service.RULES

        def level(pct: float | None, warn: float, bad: float) -> str:
            return "" if pct is None else "bad" if pct >= bad else "warn" if pct >= warn else ""

        for d in srv["discos"]:
            d["nivel"] = level(d["pct"], rules.disk_warn, rules.disk_bad)
        srv["cpu"]["nivel"] = level(srv["cpu"]["pct"], 80, 95)
        srv["memoria"]["nivel"] = level(srv["memoria"]["pct"], 85, 95)
        return {"srv": srv, "dist": dist, "now": utcnow(), "backup": _last_backup(settings.data_dir),
                "build": releases.build_state(settings.data_dir), "watching": settings.watcher_enabled,
                "disk_warn": int(rules.disk_warn), "disk_bad": int(rules.disk_bad),
                "last_contact": last_contact}

    @panel
    async def overview_server(request: Request) -> Response:
        html = env.get_template("_server.html").render(**_server())
        return HTMLResponse(html, headers={"Cache-Control": "private, no-store"})

    @panel
    async def clients_page(request: Request) -> Response:
        if request.method == "POST":
            form = await request.form()
            name = str(form.get("nome", "")).strip()
            if not name:
                flash(request, "Informe o nome do cliente.", "erro")
                return go("/clientes")
            with sf() as db:
                if db.scalar(select(Client.id).where(func.lower(Client.name) == name.lower())):
                    flash(request, f"Já existe um cliente chamado {name}.", "erro")
                    return go("/clientes")
                c = Client(name=name, city=str(form.get("cidade", "")).strip(), erp=str(form.get("erp", "")).strip(),
                           plan=str(form.get("plano", "")).strip(), max_users=max(0, int(form.get("usuarios") or 0)),
                           mode="arquivo" if form.get("modo") == "arquivo" else "online", modules=list(MODULES[:3]))
                db.add(c)
                db.flush()
                log_event(db, "cliente.criado", "Cliente criado", client=c, actor=actor(request))
                code = service.new_activation_code(db, c, actor(request)) if c.mode == "online" else ""
                db.commit()
                cid = c.id
            if code:
                request.session["codigo"] = [cid, code]
            flash(request, f"Cliente {name} criado.")
            return go(f"/clientes/{cid}?aba=licenca")
        with sf() as db:
            clients = db.scalars(select(Client).order_by(Client.name)).all()
        q, sit = request.query_params.get("q", "").strip().lower(), request.query_params.get("situacao", "")
        hs = {c.id: service.health(c) for c in clients}
        shown = [c for c in clients if (not q or q in (c.name + " " + c.city).lower()) and (not sit or hs[c.id].level == sit)]
        return render(request, "clients.html", clients=shown, hs=hs, q=q, sit=sit, total=len(clients))

    def _client(db, request: Request) -> Client | None:
        return db.get(Client, int(request.path_params["id"]))

    @panel
    async def client_page(request: Request) -> Response:
        with sf() as db:
            c = _client(db, request)
            if c is None:
                return render(request, "error.html", status_code=404, message="Cliente não encontrado.")
            events = db.scalars(select(Event).where(Event.client_id == c.id).order_by(Event.at.desc()).limit(60)).all()
            since = utcnow() - timedelta(days=30)
            beats = db.execute(select(Heartbeat.at, Heartbeat.disk_pct, Heartbeat.users).where(
                Heartbeat.client_id == c.id, Heartbeat.at >= since).order_by(Heartbeat.at)).all()
            ai_hist = db.scalars(select(AiCost).where(AiCost.client_id == c.id).order_by(AiCost.month.desc()).limit(24)).all()
            target = releases.target_for(db, c)
            versions = sorted(db.scalars(select(Release.version).where(Release.status == "pronta")),
                              key=releases.version_key, reverse=True)
        shown = request.session.pop("codigo", None)
        code = shown[1] if shown and shown[0] == c.id else ""
        disk = [(aware(at), p) for at, p, _ in beats if p is not None]
        return render(request, "client.html", c=c, h=service.health(c), events=events, code=code, modules=MODULES,
                      aba=request.query_params.get("aba", "status"), disk=_spark(disk), public_url=settings.public_url,
                      today=utcnow().date(), code_hours=service.ACTIVATION_HOURS, target=target, versions=versions,
                      policies=releases.POLICIES, ai=service.ai_columns(c), ai_hist=ai_hist)

    def _spark(points: list[tuple[datetime, float]]) -> dict | None:
        """Pontos do gráfico de disco (um por dia, o último de cada dia), já em coordenadas do SVG 300x110."""
        by_day: dict[date, float] = {}
        for at, pct in points:
            by_day[at.astimezone(TZ).date()] = pct
        days = sorted(by_day)
        if len(days) < 2:
            return None
        span = (days[-1] - days[0]).days or 1
        pts = [(4 + (d - days[0]).days * 292 / span, 96 - min(by_day[d], 100) * 0.9) for d in days]
        return {"line": " ".join(f"{x:.1f},{y:.1f}" for x, y in pts), "last": pts[-1], "first_pct": by_day[days[0]],
                "last_pct": by_day[days[-1]], "days": span, "alert_y": 96 - service.RULES.disk_bad * 0.9,
                "level": "bad" if by_day[days[-1]] >= service.RULES.disk_bad else "warn" if by_day[days[-1]] >= service.RULES.disk_warn else "ok"}

    @panel
    async def client_contract(request: Request) -> Response:
        form = await request.form()
        with sf() as db:
            c = _client(db, request)
            if c is None:
                return go("/clientes")
            try:
                until = str(form.get("contrato_ate", "")).strip()
                c.contract_until = date.fromisoformat(until) if until else None
                c.max_users = max(0, int(form.get("usuarios") or 0))
                c.renew_days = min(max(int(form.get("validade") or 30), 1), 366)
                c.grace_days = min(max(int(form.get("carencia") or 0), 0), 90)
            except ValueError:
                flash(request, "Confira os números e a data do contrato.", "erro")
                return go(f"/clientes/{c.id}?aba=licenca")
            c.plan, c.city, c.erp = (str(form.get(k, "")).strip() for k in ("plano", "cidade", "erp"))
            c.modules = [m for m in MODULES if form.get("mod_" + m)]
            c.mode = "arquivo" if form.get("modo") == "arquivo" else "online"
            c.notes = str(form.get("notas", "")).strip()
            policy = str(form.get("atualizacao", "ultima"))
            c.update_policy = policy if policy in releases.POLICIES else "ultima"
            c.pinned_version = str(form.get("versao_fixa", "")).strip() if c.update_policy == "fixa" else ""
            if c.update_policy == "fixa" and db.scalar(select(Release.id).where(
                    Release.version == c.pinned_version, Release.status == "pronta")) is None:
                db.rollback()
                flash(request, "Escolha uma das versões guardadas na central para fixar.", "erro")
                return go(f"/clientes/{c.id}?aba=licenca")
            service.license_for(db, vault, c, how="contrato alterado", force=True)
            log_event(db, "contrato.alterado", f"Contrato alterado: {c.max_users or 'sem limite de'} usuários", client=c,
                      actor=actor(request))
            db.commit()
        flash(request, "Contrato salvo. O servidor do cliente recebe a licença nova no próximo contato."
              if c.mode == "online" else "Contrato salvo. Baixe o arquivo de licença e leve ao cliente.")
        return go(f"/clientes/{c.id}?aba=licenca")

    @panel
    async def client_action(request: Request) -> Response:
        action = request.path_params["acao"]
        with sf() as db:
            c = _client(db, request)
            if c is None:
                return go("/clientes")
            cid, who = c.id, actor(request)
            if action == "codigo":
                request.session["codigo"] = [cid, service.new_activation_code(db, c, who)]
                flash(request, "Código de ativação gerado. A ligação antiga deste cliente parou de valer.")
            elif action == "suspender":
                c.suspended = not c.suspended
                log_event(db, "licenca.suspensa" if c.suspended else "licenca.reativada",
                          "Licença suspensa" if c.suspended else "Licença reativada", client=c, actor=who,
                          level="warn" if c.suspended else "ok")
                flash(request, "Licença suspensa: a central para de renovar. O servidor do cliente segue até o fim da carência."
                      if c.suspended else "Licença reativada.")
            elif action == "incidente":
                form = await request.form()
                back = "/incidentes" if form.get("voltar") == "incidentes" else f"/clientes/{cid}"
                try:
                    if form.get("acao") == "reabrir":
                        service.reopen_problem(db, c, str(form.get("chave", "")), who)
                        flash(request, "Incidente reaberto.")
                    else:
                        service.resolve_problem(db, c, str(form.get("chave", "")), who)
                        flash(request, "Incidente marcado como resolvido. Se a falha passar e voltar, abre um novo.")
                except ServiceError as e:
                    flash(request, str(e), "erro")
                db.commit()
                return go(back)
            elif action == "licenca":
                text = service.license_for(db, vault, c, how="arquivo baixado", force=True)
                db.commit()
                if not text:
                    flash(request, "Não há licença para baixar: o cliente está suspenso ou o contrato venceu.", "erro")
                    return go(f"/clientes/{cid}?aba=licenca")
                slug = "".join(ch if ch.isalnum() else "-" for ch in c.name.lower()).strip("-")[:40] or "cliente"
                # a chave pública vai junto: o painel do cliente passa a conferir as licenças sem mexer no .env
                text = f"{licensing.KEY_PREFIX}.{service.public_key(db, vault)}\n{text}"
                return PlainTextResponse(text + "\n", headers={
                    "Content-Disposition": f'attachment; filename="licenca-{slug}.lic"', "Cache-Control": "no-store"})
            elif action == "excluir":
                if str((await request.form()).get("confirmar", "")).strip() != c.name:
                    flash(request, "Para excluir, digite o nome do cliente exatamente como aparece.", "erro")
                    return go(f"/clientes/{cid}?aba=licenca")
                log_event(db, "cliente.excluido", f"Cliente {c.name} excluído", actor=who, level="warn")
                db.delete(c)
                db.commit()
                flash(request, "Cliente excluído.")
                return go("/clientes")
            db.commit()
        return go(f"/clientes/{cid}?aba=licenca")

    @panel
    async def licenses_page(request: Request) -> Response:
        with sf() as db:
            clients = db.scalars(select(Client).order_by(Client.name)).all()
        return render(request, "licenses.html", clients=clients, today=utcnow().date())

    @panel
    async def events_page(request: Request) -> Response:
        level = request.query_params.get("nivel", "")
        with sf() as db:
            q = select(Event).order_by(Event.at.desc()).limit(200)
            if level in ("warn", "bad", "ok", "info"):
                q = q.where(Event.level == level)
            events = db.scalars(q).all()
            clients = db.scalars(select(Client).order_by(Client.name)).all()
        hs = {c.id: service.health(c) for c in clients}
        open_now = [(c, k, lv, t) for c in clients for k, (lv, t) in zip(hs[c.id].keys, hs[c.id].reasons, strict=True)
                    if lv in ("warn", "bad")]
        open_now.sort(key=lambda x: x[2] != "bad")
        resolved = [(c, k, t, mark) for c in clients for k, _lv, t, mark in hs[c.id].resolved]
        return render(request, "events.html", events=events, names={c.id: c.name for c in clients}, level=level,
                      open_now=open_now, resolved=resolved, rules=service.RULES)

    @panel
    async def releases_page(request: Request) -> Response:
        with sf() as db:
            rows = sorted(db.scalars(select(Release)).all(), key=lambda r: releases.version_key(r.version), reverse=True)
            gh = releases.github_config(db, vault)
            installed: dict[str, int] = defaultdict(int)
            for v in db.scalars(select(Client.version).where(Client.version != "")):
                installed[v] += 1
            pinned = {v for v in db.scalars(select(Client.pinned_version).where(Client.update_policy == "fixa"))}
            latest = releases.latest_published(db)
            seen = releases.last_seen(db)
            busy = releases.building(db)
        known = {r.version: r for r in rows}
        return render(request, "releases.html", rows=rows, gh={**gh, "token": bool(gh["token"])}, installed=installed,
                      pinned=pinned, latest=latest, seen=seen, seen_row=known.get(seen.get("versao", "")),
                      busy=busy, state=releases.build_state(settings.data_dir) if busy else {},
                      installed_total=sum(installed.values()))

    @panel
    async def releases_download(request: Request) -> Response:
        """Arquivos do pacote para levar a um cliente sem internet (manifesto, codigo.bundle, imagem.tar.gz)."""
        name = request.path_params["arquivo"]
        with sf() as db:
            row = db.get(Release, request.path_params["id"])
            if row is None or row.status != "pronta":
                return render(request, "error.html", status_code=404, message="Versão não encontrada.")
            if name == "manifesto.txt":
                return PlainTextResponse(row.manifest + "\n", headers={
                    "Content-Disposition": f'attachment; filename="manifesto-{row.version}.txt"', "Cache-Control": "no-store"})
            path = releases.file_path(settings.data_dir, row, name)
            if path is None:
                return render(request, "error.html", status_code=404, message="Arquivo não encontrado.")
            log_event(db, "versao.baixada", f"Baixou {name} da versão {row.version} pelo painel", actor=actor(request))
            db.commit()
        return FileResponse(path, media_type="application/octet-stream", filename=name, headers={"Cache-Control": "no-store"})

    @panel
    async def releases_action(request: Request) -> Response:
        action, who = request.path_params["acao"], actor(request)
        form = await request.form()
        try:
            with sf() as db:
                if action == "conferir":
                    gh = releases.github_config(db, vault)
                    if not gh["repo"]:
                        raise ServiceError("Informe o repositório do GitHub em Configuração.")
                    releases.remember_seen(db, await (request.app.state.github_latest or releases.github_latest)(gh["repo"], gh["ramo"], gh["token"]))
                    flash(request, "GitHub conferido.")
                elif action == "montar":
                    seen = releases.last_seen(db)
                    releases.request_build(db, settings.data_dir, seen.get("versao", ""), seen.get("commit", ""),
                                           seen.get("titulo", ""), who)
                    flash(request, f"Montagem da versão {seen.get('versao')} pedida. Leva alguns minutos; a página mostra o andamento.")
                else:
                    row = db.get(Release, int(form.get("id") or 0))
                    if row is None:
                        raise ServiceError("Versão não encontrada.")
                    if action in ("publicar", "retirar"):
                        releases.set_published(db, row, action == "publicar", who)
                        flash(request, f"Versão {row.version} publicada: os clientes na política \"última versão\" passam a vê-la no próximo contato."
                              if action == "publicar" else f"Versão {row.version} retirada: nenhum cliente novo é avisado dela.")
                    elif action == "excluir":
                        releases.remove(db, settings.data_dir, row, who)
                        flash(request, "Versão excluída da central.")
                db.commit()
        except (ServiceError, ValueError) as e:
            flash(request, str(e) or "Pedido inválido.", "erro")
        return go("/versoes")

    @panel
    async def password_page(request: Request) -> Response:
        """O administrador logado troca a própria senha: senha atual, a nova e a nova de novo."""
        if request.method == "POST":
            form = await request.form()
            new, ip = str(form.get("nova", "")), ip_of(request)
            if login_throttle.blocked(ip):
                flash(request, "Muitas tentativas. Espere 10 minutos.", "erro")
                return go("/senha")
            with sf() as db:
                row = db.scalar(select(Admin).where(Admin.username == actor(request)))
                if row is None or not verify_password(str(form.get("atual", "")), row.password_hash):
                    login_throttle.hit(ip)
                    flash(request, "A senha atual não confere.", "erro")
                elif new != str(form.get("confirma", "")):
                    flash(request, "A senha nova e a confirmação não são iguais.", "erro")
                elif password_problem(new):
                    flash(request, password_problem(new), "erro")
                elif verify_password(new, row.password_hash):
                    flash(request, "A senha nova é igual à atual. Escolha outra.", "erro")
                else:
                    row.password_hash = hash_password(new)
                    log_event(db, "conta.senha", "Senha da central trocada", actor=row.username)
                    db.commit()
                    flash(request, "Senha trocada. Use a senha nova no próximo acesso.")
            return go("/senha")
        return render(request, "password.html")

    @panel
    async def settings_page(request: Request) -> Response:
        if request.method == "POST":
            form = await request.form()
            if form.get("acao") in ("regras", "email", "email-teste"):
                try:
                    with sf() as db:
                        if form.get("acao") == "regras":
                            alerts.save_rules(db, form, actor(request))
                            flash(request, "Regras de alerta salvas. Já valem para todos os clientes.")
                        elif form.get("acao") == "email":
                            alerts.save_mail(db, vault, form, actor(request))
                            flash(request, "Avisos por e-mail salvos.")
                        else:
                            await alerts.send(db, vault, "[Central MCP] E-mail de teste",
                                              "Este é um teste dos avisos da central do MCP Server. Se chegou, está tudo certo.",
                                              request.app.state.mail_sender)
                            flash(request, "E-mail de teste enviado. Confira a caixa de entrada dos destinatários.")
                        db.commit()
                except ServiceError as e:
                    flash(request, str(e), "erro")
                return go("/configuracao#alertas")
            if form.get("acao") == "github":
                try:
                    with sf() as db:
                        releases.save_github(db, vault, str(form.get("repo", "")), str(form.get("ramo", "")),
                                             str(form.get("token", "")), actor(request))
                        db.commit()
                    flash(request, "GitHub salvo.")
                except ServiceError as e:
                    flash(request, str(e), "erro")
                return go("/configuracao")
            return go("/configuracao")
        with sf() as db:
            pub = service.public_key(db, vault)
            admins = db.scalars(select(Admin).order_by(Admin.username)).all()
            gh = releases.github_config(db, vault)
            mail, mail_state = alerts.mail_config(db), alerts.mail_state(db)
        return render(request, "settings.html", rules=service.RULES, mail=mail, mail_state=mail_state,
                      backup=_last_backup(settings.data_dir), gh={**gh, "token": bool(gh["token"])}, public_key=pub, fingerprint=service.fingerprint(pub), admins=admins,
                      s=settings, limits=service)

    routes = [
        Route("/api/v1/ativar", api_activate, methods=["POST"]),
        Route("/api/v1/contato", api_contact, methods=["POST"]),
        Route("/api/v1/versoes/{versao:str}", api_release),
        Route("/api/v1/versoes/{versao:str}/{arquivo:str}", api_release),
        Route("/saude", healthz),
        Route("/entrar", login, methods=["GET", "POST"]),
        Route("/sair", logout, methods=["POST"]),
        Route("/", overview),
        Route("/visao-geral/servidor", overview_server),
        Route("/clientes", clients_page, methods=["GET", "POST"]),
        Route("/clientes/{id:int}", client_page),
        Route("/clientes/{id:int}/contrato", client_contract, methods=["POST"]),
        Route("/clientes/{id:int}/{acao:str}", client_action, methods=["POST"]),
        Route("/licencas", licenses_page),
        Route("/versoes", releases_page),
        Route("/versoes/{id:int}/{arquivo:str}", releases_download),
        Route("/versoes/{acao:str}", releases_action, methods=["POST"]),
        Route("/incidentes", events_page),
        Route("/configuracao", settings_page, methods=["GET", "POST"]),
        Route("/senha", password_page, methods=["GET", "POST"]),
        Mount("/static", StaticFiles(directory=HERE / "static"), name="static"),
    ]
    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        if settings.watcher_enabled:
            watcher.start()
        yield
        await watcher.stop()

    session_secret = service._digest("sessao:" + settings.secret_key)
    app = Starlette(routes=routes, lifespan=lifespan, middleware=[Middleware(
        SessionMiddleware, secret_key=session_secret, session_cookie="central", https_only=settings.https_only,
        same_site="lax", max_age=12 * 3600)])
    app.state.sf, app.state.vault, app.state.settings = sf, vault, settings
    app.state.watcher, app.state.mail_sender = watcher, None  # mail_sender: os testes trocam o SMTP por um de mentira
    app.state.github_latest = None  # os testes trocam a consulta ao GitHub por uma de mentira
    return app
