"""Central: ativação por código, contato do agente com status, licença renovada e assinada, situação do cliente e
o painel (login, clientes, contrato, ações)."""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from central import licensing, service
from central.app import create_app
from central.config import Settings
from central.db import Admin, Client, Event, Heartbeat, utcnow
from central.passwords import hash_password

SENHA = "senha-da-central-1"
STATUS = {"versao": "0.48.0", "commit": "abc1234def", "usuarios": {"ativos": 7, "inativos": 1, "admins": 2, "limite": 10},
          "discos": [{"nome": "Servidor", "pct": 41.0, "total": 200 * 2**30, "usado": 82 * 2**30}],
          "servicos": [{"nome": "Banco interno", "ok": True}, {"nome": "Chat IA", "ok": True}],
          "conexoes": [{"nome": "erp", "banco": "firebird", "ok": True, "ms": 38}],
          "backup": {"ultimo": "2026-12-20T02:00:00+00:00", "ok": True, "agendado": True}}


@pytest.fixture
def env(tmp_path):
    s = Settings(database_url=f"sqlite:///{tmp_path / 'c.db'}", secret_key="chave-de-teste", https_only=False,
                 public_url="https://central.exemplo.com.br")
    app = create_app(s)
    with app.state.sf() as db:
        db.add(Admin(username="leo", password_hash=hash_password(SENHA)))
        db.commit()
    with TestClient(app, base_url="http://testserver") as c:
        yield {"c": c, "sf": app.state.sf, "vault": app.state.vault, "app": app}


def _csrf(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture
def painel(env):
    c = env["c"]
    r = c.post("/entrar", data={"usuario": "leo", "senha": SENHA, "csrf": _csrf(c.get("/entrar").text)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    token = _csrf(c.get("/configuracao").text)

    def post(url, data=None, **kw):
        return c.post(url, data={"csrf": token, **(data or {})}, follow_redirects=False, **kw)
    return post


def _novo(painel, env, nome="Empresa Exemplo", usuarios=10, modo="online"):
    r = painel("/clientes", {"nome": nome, "usuarios": str(usuarios), "modo": modo, "cidade": "Curitiba, PR"})
    cid = int(re.search(r"/clientes/(\d+)", r.headers["location"]).group(1))
    m = re.search(r'class="code-big">([A-Z0-9-]+)<', env["c"].get(r.headers["location"]).text)
    return cid, (m.group(1) if m else "")


def _ativar(env, codigo):
    return env["c"].post("/api/v1/ativar", json={"codigo": codigo, "versao": "0.48.0"})


def _contato(env, token, status=None):
    return env["c"].post("/api/v1/contato", json={"status": status or STATUS}, headers={"Authorization": f"Bearer {token}"})


def test_painel_exige_login(env):
    for url in ("/", "/clientes", "/licencas", "/incidentes", "/configuracao"):
        r = env["c"].get(url, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/entrar", url
    c = env["c"]
    r = c.post("/entrar", data={"usuario": "leo", "senha": "errada", "csrf": _csrf(c.get("/entrar").text)}, follow_redirects=False)
    assert r.headers["location"] == "/entrar" and "incorretos" in c.get("/entrar").text
    assert c.post("/clientes", data={"nome": "x"}, follow_redirects=False).headers["location"] == "/entrar"


def test_post_sem_csrf_e_recusado(env, painel):
    assert env["c"].post("/clientes", data={"nome": "Sem CSRF"}).status_code == 403


def test_ativacao_contato_e_licenca(env, painel):
    cid, codigo = _novo(painel, env)
    assert re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}", codigo)
    assert "code-big" not in env["c"].get(f"/clientes/{cid}").text  # o código aparece uma vez só
    assert _ativar(env, "AAAA-BBBB-CCCC").status_code == 400
    r = _ativar(env, codigo.lower().replace("-", " "))  # digitado de outro jeito
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["cliente"] == "Empresa Exemplo" and out["intervalo_s"] == 900
    # a licença confere com a chave pública entregue na ativação
    keys = {licensing.key_id(licensing._unb64(out["chave_publica"])): licensing._unb64(out["chave_publica"])}
    lic = licensing.verify(out["licenca"], keys)
    assert lic.max_usuarios == 10 and lic.carencia_dias == 15 and lic.instalacao == out["instalacao"]
    assert lic.valida_ate == utcnow().date() + timedelta(days=30)
    assert _ativar(env, codigo).status_code == 400  # o código vale uma vez
    r = _contato(env, out["token"])
    assert r.status_code == 200 and r.json()["licenca"] == out["licenca"] and r.json()["suspensa"] is False
    assert _contato(env, "token-errado").status_code == 401
    with env["sf"]() as db:
        c = db.get(Client, cid)
        assert (c.version, c.users, c.status["discos"][0]["pct"]) == ("0.48.0", 7, 41.0)
        assert service.health(c).level == "ok"
        assert db.scalar(select(Heartbeat).where(Heartbeat.client_id == cid)).disk_pct == 41.0
    html = env["c"].get(f"/clientes/{cid}").text
    assert "82 de 200 GB" in html and "7 de 10" in html and "Conecta" in html and "20/12/2026" in html
    assert "Empresa Exemplo" in env["c"].get("/").text


def test_codigo_novo_desliga_a_ligacao_antiga(env, painel):
    cid, codigo = _novo(painel, env)
    token = _ativar(env, codigo).json()["token"]
    painel(f"/clientes/{cid}/codigo")
    assert _contato(env, token).status_code == 401
    novo = re.search(r'class="code-big">([A-Z0-9-]+)<', env["c"].get(f"/clientes/{cid}?aba=licenca").text).group(1)
    assert _contato(env, _ativar(env, novo).json()["token"]).status_code == 200


def test_codigo_vencido(env, painel):
    cid, codigo = _novo(painel, env)
    with env["sf"]() as db:
        db.get(Client, cid).activation_expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    r = _ativar(env, codigo)
    assert r.status_code == 400 and "venceu" in r.json()["erro"]


def test_status_vira_situacao_e_historico(env, painel):
    cid, codigo = _novo(painel, env)
    token = _ativar(env, codigo).json()["token"]
    _contato(env, token)
    ruim = {**STATUS, "versao": "0.49.0", "discos": [{"nome": "Servidor", "pct": 91, "total": 100, "usado": 91}],
            "conexoes": [{"nome": "producao", "banco": "firebird", "ok": False, "detalhe": "recusada"}],
            "usuarios": {"ativos": 10, "limite": 10}, "backup": {"ok": False, "agendado": True}}
    _contato(env, token, ruim)
    with env["sf"]() as db:
        c = db.get(Client, cid)
        h = service.health(c)
        assert h.level == "bad" and {t for _, t in h.reasons} == {
            "Disco em 91%", 'Conexão com o banco "producao" falhando', "Backup atrasado ou com falha",
            "No limite de usuários (10 de 10)"}
        titles = [e.title for e in db.scalars(select(Event).where(Event.client_id == cid))]
        assert "Atualizou de 0.48.0 para 0.49.0" in titles and "Disco em 91%" in titles
    assert "Disco em 91%" in env["c"].get("/incidentes").text
    _contato(env, token, {**STATUS, "versao": "0.49.0"})
    with env["sf"]() as db:
        assert service.health(db.get(Client, cid)).level == "ok"
        assert "Resolvido: Disco em 91%" in [e.title for e in db.scalars(select(Event).where(Event.client_id == cid))]
    # o que vem do cliente é cortado e não derruba a central
    assert _contato(env, token, {"versao": "x" * 500, "discos": "lixo", "usuarios": [1], "conexoes": [{"nome": "<script>"}]}).status_code == 200
    assert "<script>" not in env["c"].get(f"/clientes/{cid}").text


def test_sem_contato_vira_atencao_e_critico(env, painel):
    cid, codigo = _novo(painel, env)
    _contato(env, _ativar(env, codigo).json()["token"])
    with env["sf"]() as db:
        c = db.get(Client, cid)
        assert service.health(c, utcnow() + timedelta(hours=7)).reason == "Sem contato há 7 horas"
        assert service.health(c, utcnow() + timedelta(days=4)).level == "bad"


def test_contrato_muda_a_licenca_e_suspender_para_de_renovar(env, painel):
    cid, codigo = _novo(painel, env)
    out = _ativar(env, codigo).json()
    ate = (date.today() + timedelta(days=5)).isoformat()
    painel(f"/clientes/{cid}/contrato", {"usuarios": "25", "validade": "30", "carencia": "7", "contrato_ate": ate,
                                         "plano": "Profissional", "modo": "online", "mod_Chat IA": "on"})
    pub = licensing._unb64(out["chave_publica"])
    lic = licensing.verify(_contato(env, out["token"]).json()["licenca"], {licensing.key_id(pub): pub})
    assert (lic.max_usuarios, lic.carencia_dias, lic.plano, lic.modulos, lic.valida_ate.isoformat()) == (
        25, 7, "Profissional", ("Chat IA",), ate)  # não passa do fim do contrato
    painel(f"/clientes/{cid}/suspender")
    r = _contato(env, out["token"]).json()
    assert r["licenca"] is None and r["suspensa"] is True
    assert "Suspensa" in env["c"].get("/licencas").text
    painel(f"/clientes/{cid}/suspender")
    assert _contato(env, out["token"]).json()["licenca"]


def test_cliente_por_arquivo_baixa_a_licenca(env, painel):
    cid, codigo = _novo(painel, env, modo="arquivo", usuarios=5)
    assert codigo == ""
    r = painel(f"/clientes/{cid}/licenca")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    with env["sf"]() as db:
        pub = licensing._unb64(service.public_key(db, env["vault"]))
    assert licensing.verify(r.text, {licensing.key_id(pub): pub}).max_usuarios == 5
    assert "por arquivo" in env["c"].get("/clientes").text


def test_excluir_pede_o_nome(env, painel):
    cid, _ = _novo(painel, env)
    painel(f"/clientes/{cid}/excluir", {"confirmar": "outro nome"})
    with env["sf"]() as db:
        assert db.get(Client, cid) is not None
    assert painel(f"/clientes/{cid}/excluir", {"confirmar": "Empresa Exemplo"}).headers["location"] == "/clientes"
    with env["sf"]() as db:
        assert db.get(Client, cid) is None


def test_chave_mestra_trocada_nao_sobe(tmp_path):
    url = f"sqlite:///{tmp_path / 'c.db'}"
    create_app(Settings(database_url=url, secret_key="uma"))
    with pytest.raises(service.ServiceError, match="CENTRAL_SECRET_KEY mudou"):
        create_app(Settings(database_url=url, secret_key="outra"))
    with pytest.raises(service.ServiceError, match="Defina CENTRAL_SECRET_KEY"):
        create_app(Settings(database_url=url, secret_key=""))


def test_trocar_senha_e_paginas(env, painel):
    for url in ("/", "/clientes", "/licencas", "/incidentes", "/configuracao"):
        assert env["c"].get(url).status_code == 200, url
    assert "https://central.exemplo.com.br" in env["c"].get("/configuracao").text
    painel("/configuracao", {"atual": "errada", "nova": "outra-senha-forte"})
    assert "não confere" in env["c"].get("/configuracao").text
    painel("/configuracao", {"atual": SENHA, "nova": "outra-senha-forte"})
    assert "Senha trocada" in env["c"].get("/configuracao").text
