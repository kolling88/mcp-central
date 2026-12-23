"""Banco da central (SQLite por padrão): contas, clientes, histórico de status e acontecimentos."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


def utcnow() -> datetime:
    return datetime.now(UTC)


def aware(d: datetime | None) -> datetime | None:
    """O SQLite devolve datas sem fuso: tudo aqui é UTC."""
    return d.replace(tzinfo=UTC) if d is not None and d.tzinfo is None else d


class Base(DeclarativeBase):
    pass


class Admin(Base):
    __tablename__ = "admins"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True)
    password_hash: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Client(Base):
    """Um cliente = uma instalação do MCP Server. Guarda o contrato (limite, validade), a ligação com o servidor dele
    (token do agente) e o último status recebido."""

    __tablename__ = "clients"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    city: Mapped[str] = mapped_column(String(120), default="")
    erp: Mapped[str] = mapped_column(String(120), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # contrato
    plan: Mapped[str] = mapped_column(String(80), default="")
    max_users: Mapped[int] = mapped_column(Integer, default=10)  # 0 = sem limite
    modules: Mapped[list] = mapped_column(JSON, default=list)
    renew_days: Mapped[int] = mapped_column(Integer, default=30)  # validade de cada licença emitida
    grace_days: Mapped[int] = mapped_column(Integer, default=15)
    contract_until: Mapped[date | None] = mapped_column(Date, nullable=True)  # vazio = renova enquanto não suspender
    suspended: Mapped[bool] = mapped_column(Boolean, default=False)
    mode: Mapped[str] = mapped_column(String(20), default="online")  # online | arquivo
    # atualização: ultima (última versão publicada) | fixa (pinned_version) | parada
    update_policy: Mapped[str] = mapped_column(String(20), default="ultima")
    pinned_version: Mapped[str] = mapped_column(String(40), default="")
    # ligação com o servidor do cliente
    install_id: Mapped[str] = mapped_column(String(40), default="", index=True)
    token_hash: Mapped[str] = mapped_column(String(80), default="", index=True)
    activation_hash: Mapped[str] = mapped_column(String(80), default="", index=True)
    activation_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # último status
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_ip: Mapped[str] = mapped_column(String(80), default="")
    version: Mapped[str] = mapped_column(String(40), default="")
    users: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[dict] = mapped_column(JSON, default=dict)
    # o que pedia atenção na última conferência: {assunto: nível} (ver service.sync_problems)
    open_problems: Mapped[dict] = mapped_column(JSON, default=dict)
    # incidentes que o administrador marcou como resolvidos: {assunto: {nivel, por, em}} (ver service.health)
    resolved_problems: Mapped[dict] = mapped_column(JSON, default=dict)
    # última licença emitida
    license_text: Mapped[str] = mapped_column(Text, default="")
    license_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    license_issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    events: Mapped[list[Event]] = relationship(back_populates="client", cascade="all, delete-orphan")
    heartbeats: Mapped[list[Heartbeat]] = relationship(back_populates="client", cascade="all, delete-orphan")


class Heartbeat(Base):
    """Um contato do agente: o resumo que vira gráfico e histórico."""

    __tablename__ = "heartbeats"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    version: Mapped[str] = mapped_column(String(40), default="")
    users: Mapped[int | None] = mapped_column(Integer, nullable=True)
    disk_pct: Mapped[float | None] = mapped_column(nullable=True)
    level: Mapped[str] = mapped_column(String(10), default="ok")
    client: Mapped[Client] = relationship(back_populates="heartbeats")


class Event(Base):
    """Acontecimento na central: ações do administrador e mudanças vistas no status de um cliente."""

    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), nullable=True, index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(60))
    level: Mapped[str] = mapped_column(String(10), default="info")  # info | ok | warn | bad
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(80), default="")
    # aviso por e-mail: notify marca que este acontecimento deve ser avisado; notified_at, quando o vigia tratou
    notify: Mapped[bool] = mapped_column(Boolean, default=False)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    client: Mapped[Client | None] = relationship(back_populates="events")


class AiCost(Base):
    """Gasto de IA de um cliente em um mês (UTC), como o agente informou no último contato daquele mês.

    O status do cliente só traz o mês atual e o anterior; esta tabela guarda cada mês fechado para a cobrança."""

    __tablename__ = "ai_costs"
    __table_args__ = (UniqueConstraint("client_id", "month", name="uq_ai_costs_client_month"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    month: Mapped[str] = mapped_column(String(7))  # AAAA-MM
    usd: Mapped[float] = mapped_column(default=0.0)
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    keys: Mapped[list] = mapped_column(JSON, default=list)  # [{provedor, nome, usd, tokens, origem, calculado, medido}]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Release(Base):
    """Uma versão do MCP Server guardada na central (ver central.releases)."""

    __tablename__ = "releases"
    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[str] = mapped_column(String(40), unique=True)
    commit: Mapped[str] = mapped_column(String(40), default="")
    title: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(20), default="pedido")  # pedido | montando | pronta | falhou
    published: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str] = mapped_column(Text, default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    files: Mapped[list] = mapped_column(JSON, default=list)
    manifest: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


def _add_missing_columns(engine) -> None:
    """A central não tem migrações: coluna nova com valor padrão entra por aqui em banco que já existe."""
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have:
                    default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                    sql = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}'
                    if default is not None:
                        sql += " DEFAULT " + (str(int(default)) if isinstance(default, bool | int) else "'" + str(default).replace("'", "''") + "'")
                    conn.exec_driver_sql(sql)


def make_session_factory(url: str) -> sessionmaker:
    if url.startswith("sqlite:///") and ":memory:" not in url:
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, future=True)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _pragmas(conn: Any, _rec: Any) -> None:
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    return sessionmaker(engine, expire_on_commit=False)


def get_setting(db, key: str, default: str = "") -> str:
    row = db.get(Setting, key)
    return row.value if row else default


def set_setting(db, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


def log_event(db, kind: str, title: str, *, client: Client | None = None, level: str = "info", detail: str = "",
              actor: str = "", notify: bool = False) -> None:
    db.add(Event(client_id=client.id if client else None, kind=kind, level=level, title=title[:300], detail=detail,
                 actor=actor, notify=notify))
