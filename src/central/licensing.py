"""Licença do MCP Server, lado da central: gera a chave, assina e confere o arquivo. O formato é o mesmo que o
servidor do cliente confere (mcpserver.licensing): ``MCPLIC1.<dados>.<assinatura>``, base64 de URL, assinatura Ed25519
sobre os bytes exatos do JSON."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

PREFIX = "MCPLIC1"
KEY_PREFIX = "MCPKEY1"  # linha com a chave pública, no arquivo de licença baixado para cliente sem internet
DEFAULT_GRACE = 15
MAX_FILE = 16_384

class LicenseError(Exception):
    """Mensagem pronta para mostrar no painel."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise LicenseError("O arquivo de licença está incompleto ou foi alterado.") from None


def key_id(public_raw: bytes) -> str:
    return hashlib.sha256(public_raw).hexdigest()[:16]


# ---------------------------------------------------------------- chaves ---------------------------------------------


def generate_key() -> tuple[str, str]:
    """(chave privada em PEM, chave pública em base64). A privada assina as licenças e nunca vai para um cliente."""
    priv = Ed25519PrivateKey.generate()
    pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()
    return pem, public_of(pem)


def _private(pem: str) -> Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError):
        raise LicenseError("Não consegui ler a chave privada (esperado: arquivo PEM gerado por licenca-chave).") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise LicenseError("A chave privada não é do tipo Ed25519.")
    return key


def public_of(pem: str) -> str:
    raw = _private(pem).public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _b64(raw)


# ---------------------------------------------------------------- emitir e conferir ----------------------------------


def _date(value: Any, what: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise LicenseError(f"{what} inválida: use AAAA-MM-DD.") from None


def issue(private_pem: str, *, cliente: str, max_usuarios: int, valida_ate: str, carencia_dias: int = DEFAULT_GRACE,
          plano: str = "", modulos: list[str] | None = None, instalacao: str = "", license_id: str = "",
          emitida_em: datetime | None = None) -> str:
    """Texto do arquivo de licença, assinado com a chave privada."""
    cliente = cliente.strip()
    if not cliente:
        raise LicenseError("Informe o nome do cliente.")
    if max_usuarios < 0 or carencia_dias < 0:
        raise LicenseError("Limite de usuários e carência não podem ser negativos.")
    key = _private(private_pem)
    raw_pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    payload = {
        "v": 1, "id": license_id or uuid.uuid4().hex, "cliente": cliente, "plano": plano.strip(),
        "max_usuarios": int(max_usuarios), "modulos": sorted({m.strip() for m in (modulos or []) if m.strip()}),
        "emitida_em": (emitida_em or datetime.now(UTC)).replace(microsecond=0).isoformat(),
        "valida_ate": _date(valida_ate, "Validade").isoformat(), "carencia_dias": int(carencia_dias),
        "instalacao": instalacao.strip(), "chave": key_id(raw_pub),
    }
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return f"{PREFIX}.{_b64(data)}.{_b64(key.sign(data))}"


@dataclass(frozen=True)
class License:
    id: str
    cliente: str
    plano: str
    max_usuarios: int  # 0 = sem limite
    modulos: tuple[str, ...]
    emitida_em: str
    valida_ate: date
    carencia_dias: int
    instalacao: str
    chave: str


def verify(text: str, keys: dict[str, bytes]) -> License:
    """Confere a assinatura e devolve a licença. Qualquer problema vira LicenseError com a explicação."""
    text = "".join(str(text or "").split())
    if not text:
        raise LicenseError("Cole o texto da licença ou envie o arquivo.")
    if len(text) > MAX_FILE:
        raise LicenseError("Esse arquivo é grande demais para ser uma licença.")
    parts = text.split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        raise LicenseError("Isso não é um arquivo de licença do MCP Server.")
    data, sig = _unb64(parts[1]), _unb64(parts[2])
    if not keys:
        raise LicenseError("Este servidor ainda não tem a chave que confere licenças .")
    try:
        payload = json.loads(data)
    except ValueError:
        raise LicenseError("O arquivo de licença está incompleto ou foi alterado.") from None
    if not isinstance(payload, dict):
        raise LicenseError("O arquivo de licença está incompleto ou foi alterado.")
    named = keys.get(str(payload.get("chave", "")))
    for raw in ([named] if named else list(keys.values())):
        try:
            Ed25519PublicKey.from_public_bytes(raw).verify(sig, data)
            break
        except InvalidSignature:
            continue
    else:
        raise LicenseError("A assinatura da licença não confere: o arquivo foi alterado ou é de outro fornecedor.")
    if payload.get("v") != 1:
        raise LicenseError("Esta licença é de um formato mais novo. Atualize o MCP Server e tente de novo.")
    try:
        return License(
            id=str(payload["id"]), cliente=str(payload["cliente"]), plano=str(payload.get("plano", "")),
            max_usuarios=max(0, int(payload["max_usuarios"])), modulos=tuple(str(m) for m in payload.get("modulos", [])),
            emitida_em=str(payload.get("emitida_em", "")), valida_ate=_date(payload["valida_ate"], "Validade"),
            carencia_dias=max(0, int(payload.get("carencia_dias", DEFAULT_GRACE))),
            instalacao=str(payload.get("instalacao", "")), chave=str(payload.get("chave", "")))
    except (KeyError, TypeError, ValueError):
        raise LicenseError("A licença está assinada, mas faltam dados nela. Peça outra ao fornecedor.") from None
