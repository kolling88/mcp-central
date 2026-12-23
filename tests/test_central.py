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
    s = Settings(database_url=f"sqlite:///{tmp_path / 'c.db'}", secret_key="chave-de-teste", https_only=False, watcher_enabled=False, data_dir=str(tmp_path / "dados"),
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
        chave = service.public_key(db, env["vault"])
    # o arquivo leva a chave pública na primeira linha (o painel do cliente passa a conferir sem mexer no .env)
    linha_chave, linha_licenca = r.text.split()
    assert linha_chave == f"MCPKEY1.{chave}"
    assert licensing.verify(linha_licenca, {licensing.key_id(pub): pub}).max_usuarios == 5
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
    c = env["c"]
    assert 'href="/senha"' in c.get("/configuracao").text
    pagina = c.get("/senha").text
    assert all(f'name="{campo}"' in pagina for campo in ("atual", "nova", "confirma"))
    painel("/senha", {"atual": "errada", "nova": "outra-senha-forte", "confirma": "outra-senha-forte"})
    assert "não confere" in c.get("/senha").text
    painel("/senha", {"atual": SENHA, "nova": "outra-senha-forte", "confirma": "outra-senha-fortE"})
    assert "não são iguais" in c.get("/senha").text
    painel("/senha", {"atual": SENHA, "nova": "curta", "confirma": "curta"})
    assert "pelo menos 8" in c.get("/senha").text
    assert 'minlength="8"' in c.get("/senha").text
    painel("/senha", {"atual": SENHA, "nova": "sete-xx", "confirma": "sete-xx"})
    assert "pelo menos 8" in c.get("/senha").text
    painel("/senha", {"atual": SENHA, "nova": SENHA, "confirma": SENHA})
    assert "igual à atual" in c.get("/senha").text
    painel("/senha", {"atual": SENHA, "nova": "outra-senha-forte", "confirma": "outra-senha-forte"})
    assert "Senha trocada" in c.get("/senha").text
    # a senha antiga para de valer e a nova entra
    c.post("/sair", data={"csrf": _csrf(c.get("/senha").text)})
    r = c.post("/entrar", data={"usuario": "leo", "senha": SENHA, "csrf": _csrf(c.get("/entrar").text)}, follow_redirects=False)
    assert r.headers["location"] == "/entrar"
    r = c.post("/entrar", data={"usuario": "leo", "senha": "outra-senha-forte", "csrf": _csrf(c.get("/entrar").text)}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_senha_exige_login(env):
    from starlette.testclient import TestClient

    anon = TestClient(env["c"].app)
    assert anon.get("/senha", follow_redirects=False).headers["location"] == "/entrar"


# ---------------------------------------------------------------- versões --------------------------------------------

COMMIT = "a" * 40


def _entrar(env):
    c = env["c"]
    c.post("/entrar", data={"usuario": "leo", "senha": SENHA, "csrf": _csrf(c.get("/entrar").text)}, follow_redirects=False)
    return c


def _cliente_ativado(env, c):
    csrf = _csrf(c.get("/configuracao").text)
    cid, codigo = _novo(lambda url, data=None: c.post(url, data={"csrf": csrf, **(data or {})}, follow_redirects=False), env)
    return cid, _ativar(env, codigo).json()["token"]


def _data(env):
    return env["app"].state.settings.data_dir


def _pacote(env, versao="0.48.0", commit=COMMIT, publicar=True):
    """Faz o papel do montador: grava os dois arquivos do pacote e registra."""
    from central import releases

    with env["sf"]() as db:
        releases.request_build(db, _data(env), versao, commit, "Agente da central", "leo")
        db.commit()
    pasta = releases.packages_dir(_data(env)) / versao
    pasta.mkdir(parents=True)
    (pasta / "codigo.bundle").write_bytes(b"bundle-" + versao.encode())
    (pasta / "imagem.tar.gz").write_bytes(b"imagem-" + versao.encode() * 100)
    (releases.build_dir(_data(env)) / "pedido.json").unlink()
    with env["sf"]() as db:
        row = releases.register(db, env["vault"], _data(env), versao, commit)
        if publicar:
            releases.set_published(db, row, True, "leo")
        db.commit()
    return pasta


def test_versao_pedido_registro_e_manifesto_assinado(env):
    import hashlib
    import json

    from central import releases
    from central.db import Release

    c = _entrar(env)
    html = c.get("/versoes").text
    assert "Nenhuma versão guardada" in html and "Nenhum repositório configurado" in html
    csrf = _csrf(html)
    # GitHub: repositório inválido é recusado; token fica cifrado e não volta para a tela
    assert "Repositório inválido" in c.post("/configuracao", data={"csrf": csrf, "acao": "github", "repo": "x y"}, follow_redirects=True).text
    c.post("/configuracao", data={"csrf": csrf, "acao": "github", "repo": "https://github.com/empresa/mcp.git", "ramo": "",
                                  "token": "ghp_segredo"})
    with env["sf"]() as db:
        assert releases.github_config(db, env["vault"]) == {"repo": "empresa/mcp", "ramo": "main", "token": "ghp_segredo"}
    assert "ghp_segredo" not in c.get("/configuracao").text

    async def falso(repo, ramo, token):
        assert (repo, ramo, token) == ("empresa/mcp", "main", "ghp_segredo")
        return {"versao": "0.48.0", "commit": COMMIT, "quando": "2026-12-20T20:00:00Z", "titulo": "Agente da central"}

    env["app"].state.github_latest = falso
    c.post("/versoes/conferir", data={"csrf": csrf})
    assert "Buscar e montar a 0.48.0" in c.get("/versoes").text
    c.post("/versoes/montar", data={"csrf": csrf})
    pedido = json.loads((releases.build_dir(_data(env)) / "pedido.json").read_text())
    assert pedido["versao"] == "0.48.0" and pedido["commit"] == COMMIT
    html = c.get("/versoes").text
    assert "Montando a versão 0.48.0" in html and 'http-equiv="refresh"' in html
    assert "Já há uma versão sendo montada" in c.post("/versoes/montar", data={"csrf": csrf}, follow_redirects=True).text
    # sem os arquivos o registro falha; com eles, o manifesto sai assinado com os SHA-256
    with env["sf"]() as db, pytest.raises(service.ServiceError, match="Falta o arquivo"):
        releases.register(db, env["vault"], _data(env), "0.48.0", COMMIT)
    pasta = releases.packages_dir(_data(env)) / "0.48.0"
    pasta.mkdir(parents=True)
    (pasta / "codigo.bundle").write_bytes(b"bundle")
    (pasta / "imagem.tar.gz").write_bytes(b"imagem" * 1000)
    with env["sf"]() as db:
        with pytest.raises(service.ServiceError, match="não pediu"):
            releases.register(db, env["vault"], _data(env), "0.48.0", "b" * 40)
        row = releases.register(db, env["vault"], _data(env), "0.48.0", COMMIT)
        db.commit()
        man = releases.read_manifest(row.manifest)
        pub = service.public_key(db, env["vault"])
    assert man["versao"] == "0.48.0" and man["commit"] == COMMIT and man["ramo"] == "central-pacote"
    assert {f["nome"]: f["sha256"] for f in man["arquivos"]} == {
        "codigo.bundle": hashlib.sha256(b"bundle").hexdigest(), "imagem.tar.gz": hashlib.sha256(b"imagem" * 1000).hexdigest()}
    # a assinatura confere com a chave pública que os clientes recebem
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    _, corpo, assinatura = row.manifest.split(".")
    Ed25519PublicKey.from_public_bytes(licensing._unb64(pub)).verify(licensing._unb64(assinatura), licensing._unb64(corpo))
    html = c.get("/versoes").text
    assert "Guardada, não publicada" in html and "Já guardada" in html
    with env["sf"]() as db:
        rid = db.scalar(select(Release.id))
    c.post("/versoes/publicar", data={"csrf": csrf, "id": rid})
    assert "Publicada" in c.get("/versoes").text
    c.post("/versoes/excluir", data={"csrf": csrf, "id": rid})
    assert not pasta.exists() and "Nenhuma versão guardada" in c.get("/versoes").text


def test_montagem_que_falha_aparece_e_libera_a_fila(env):
    from central import releases

    with env["sf"]() as db:
        releases.request_build(db, _data(env), "0.48.0", COMMIT)
        releases.fail(db, "0.48.0", "O GitHub recusou a busca do código")
        db.commit()
        assert releases.building(db) is None
    html = _entrar(env).get("/versoes").text
    assert "Falhou" in html and "O GitHub recusou" in html
    _pacote(env)  # pedir de novo a mesma versão funciona


def test_cliente_recebe_a_versao_liberada_e_baixa_o_pacote(env):
    c = _entrar(env)
    cid, token = _cliente_ativado(env, c)
    h = {"Authorization": f"Bearer {token}"}
    contato = lambda versao="0.47.0": env["c"].post("/api/v1/contato", json={"status": {**STATUS, "versao": versao}}, headers=h).json()
    assert contato()["versao_liberada"] is None
    _pacote(env, "0.48.0", publicar=False)
    assert contato()["versao_liberada"] is None  # guardada mas não publicada
    assert env["c"].get("/api/v1/versoes/0.48.0", headers=h).status_code == 404
    with env["sf"]() as db:
        from central import releases
        from central.db import Release

        releases.set_published(db, db.scalar(select(Release)), True)
        db.commit()
    lib = contato()["versao_liberada"]
    assert lib["versao"] == "0.48.0" and lib["commit"] == COMMIT and lib["tamanho"] > 0
    assert "0.48.0 disponível" in c.get(f"/clientes/{cid}").text
    assert contato("0.48.0")["versao_liberada"] is None  # já está nela
    assert contato("0.49.0")["versao_liberada"] is None  # nunca manda voltar
    # download: só com o token da instalação
    assert env["c"].get("/api/v1/versoes/0.48.0").status_code == 401
    r = env["c"].get("/api/v1/versoes/0.48.0", headers=h)
    assert r.status_code == 200 and r.json()["manifesto"].startswith("MCPPKG1.")
    r = env["c"].get("/api/v1/versoes/0.48.0/codigo.bundle", headers=h)
    assert r.status_code == 200 and r.content == b"bundle-0.48.0"
    assert env["c"].get("/api/v1/versoes/0.48.0/central.db", headers=h).status_code == 404
    assert env["c"].get("/api/v1/versoes/0.48.0/..%2f..%2fcentral.db", headers=h).status_code == 404
    r = env["c"].get("/api/v1/versoes/0.48.0/imagem.tar.gz", headers={**h, "Range": "bytes=0-5"})
    assert r.status_code == 206 and r.content == b"imagem"


def test_politica_de_atualizacao_por_cliente(env):
    c = _entrar(env)
    cid, token = _cliente_ativado(env, c)
    h = {"Authorization": f"Bearer {token}"}
    _pacote(env, "0.48.0")
    _pacote(env, "0.49.0", "c" * 40)
    contato = lambda: env["c"].post("/api/v1/contato", json={"status": {**STATUS, "versao": "0.47.0"}}, headers=h).json()["versao_liberada"]
    assert contato()["versao"] == "0.49.0"
    csrf = _csrf(c.get(f"/clientes/{cid}?aba=licenca").text)
    base = {"csrf": csrf, "usuarios": 10, "validade": 30, "carencia": 15}
    assert "Escolha uma das versões" in c.post(f"/clientes/{cid}/contrato", data={**base, "atualizacao": "fixa", "versao_fixa": "9.9.9"}, follow_redirects=True).text
    c.post(f"/clientes/{cid}/contrato", data={**base, "atualizacao": "fixa", "versao_fixa": "0.48.0"})
    assert contato()["versao"] == "0.48.0"
    assert "fixado nesta versão" in c.post("/versoes/excluir", data={"csrf": csrf, "id": 1}, follow_redirects=True).text
    c.post(f"/clientes/{cid}/contrato", data={**base, "atualizacao": "parada"})
    assert contato() is None
    c.post(f"/clientes/{cid}/contrato", data={**base, "atualizacao": "ultima"})
    c.post(f"/clientes/{cid}/suspender", data={"csrf": csrf})
    assert contato() is None  # suspenso não recebe versão nem baixa pacote
    assert env["c"].get("/api/v1/versoes/0.49.0", headers=h).status_code == 404


def test_banco_antigo_ganha_as_colunas_novas(tmp_path):
    import sqlite3

    from central.db import make_session_factory

    path = tmp_path / "velho.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE settings (key VARCHAR(80) PRIMARY KEY, value TEXT)")
    con.execute("CREATE TABLE clients (id INTEGER PRIMARY KEY, name VARCHAR(200))")
    con.execute("INSERT INTO clients (id, name) VALUES (1, 'Antigo')")
    con.commit()
    con.close()
    sf = make_session_factory(f"sqlite:///{path}")
    with sf() as db:
        row = db.scalar(select(Client))
        assert row.name == "Antigo" and row.update_policy == "ultima" and row.max_users == 10 and row.suspended is False


# ---------------------------------------------------------------- montador (shell) -----------------------------------


@pytest.fixture
def montador(env, tmp_path):
    """O deploy/montador.sh de verdade, com um repositório git local no lugar do GitHub e um docker de mentira que
    repassa os comandos ``central ...`` para a CLI real (no banco deste teste)."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    if os.geteuid() != 0 or not shutil.which("git") or not shutil.which("flock"):
        pytest.skip("precisa de root, git e flock")
    s = env["app"].state.settings
    raiz = tmp_path / "raiz"
    (raiz / "deploy").mkdir(parents=True)
    shutil.copy(Path(__file__).parent.parent / "deploy" / "montador.sh", raiz / "deploy" / "montador.sh")
    (raiz / ".env").write_text("")
    Path(s.data_dir).mkdir(parents=True, exist_ok=True)
    (raiz / "data").symlink_to(s.data_dir)
    origem = tmp_path / "mcp"
    git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=origem, check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "init", "-q", "-b", "main", str(origem)], check=True)
    (origem / "deploy").mkdir()
    (origem / "deploy" / "Dockerfile").write_text("FROM scratch\n")
    (origem / "pyproject.toml").write_text('[project]\nname = "mcp-server"\nversion = "0.48.0"\n')
    git("add", ".")
    git("commit", "-qm", "v0.48.0")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text(f"""#!/bin/sh
case "$1" in
  build) [ -f "$4" ] || exit 1; [ "${{DOCKER_BUILD_RC:-0}}" = 0 ] || {{ echo "ERROR: pip install falhou" >&2; exit 1; }} ;;
  save) printf 'imagem-de-mentira %s' "$2" ;;
  image) ;;
  compose) while [ "$1" != central ]; do shift; done; shift 2; exec {Path(sys.executable).parent / 'central'} "$@" ;;
esac
""")
    os.chmod(bindir / "docker", 0o755)

    def rodar(**extra):
        e = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "CENTRAL_MONTADOR_ORIGEM": str(origem),
             "CENTRAL_DATABASE_URL": s.database_url, "CENTRAL_SECRET_KEY": s.secret_key, "CENTRAL_DATA_DIR": s.data_dir, **extra}
        return subprocess.run(["bash", str(raiz / "deploy" / "montador.sh"), "--rodar"], check=False, env=e, capture_output=True, text=True, timeout=120)

    return {"rodar": rodar, "git": git, "origem": origem}


def test_montador_busca_monta_e_registra(env, montador):
    import gzip
    import subprocess

    from central import releases
    from central.db import Release

    commit = montador["git"]("rev-parse", "HEAD")
    with env["sf"]() as db:
        releases.save_github(db, env["vault"], "empresa/mcp", "main", "ghp_segredoSEGREDOsegredo1234")
        releases.request_build(db, _data(env), "0.48.0", commit, "v0.48.0", "leo")
        db.commit()
    r = montador["rodar"]()
    assert r.returncode == 0, r.stderr + r.stdout
    with env["sf"]() as db:
        row = db.scalar(select(Release))
        assert row.status == "pronta" and row.commit == commit and row.size > 0, row.error
        man = releases.read_manifest(row.manifest)
    pasta = releases.packages_dir(_data(env)) / "0.48.0"
    assert gzip.decompress((pasta / "imagem.tar.gz").read_bytes()) == f"imagem-de-mentira mcpserver:pacote-{commit[:12]}".encode()
    assert man["imagem"] == f"mcpserver:pacote-{commit[:12]}"
    # o bundle é um git de verdade: um clone avança até o commit da versão
    heads = subprocess.run(["git", "bundle", "list-heads", str(pasta / "codigo.bundle")], check=True, capture_output=True, text=True).stdout
    assert heads.split() == [commit, "refs/heads/central-pacote"]
    mont = releases.build_dir(_data(env))
    assert not (mont / "pedido.json").exists() and "guardada" in releases.build_state(_data(env))["fase"]
    assert "ghp_segredo" not in (mont / "log.txt").read_text() and "ghp_segredo" not in (mont / "repo.git" / "config").read_text()
    # sem pedido, não faz nada
    assert montador["rodar"]().returncode == 0


def test_montador_recusa_commit_de_outra_versao_e_registra_a_falha(env, montador):
    from central import releases
    from central.db import Release

    commit = montador["git"]("rev-parse", "HEAD")
    with env["sf"]() as db:
        releases.save_github(db, env["vault"], "empresa/mcp", "main", "")
        releases.request_build(db, _data(env), "0.99.0", commit)  # o pyproject desse commit diz 0.48.0
        db.commit()
    montador["rodar"]()
    with env["sf"]() as db:
        row = db.scalar(select(Release))
        assert row.status == "falhou" and "não é da versão 0.99.0" in row.error
        assert releases.building(db) is None
        releases.request_build(db, _data(env), "0.48.0", commit)
        db.commit()
    montador["rodar"](DOCKER_BUILD_RC="1")
    with env["sf"]() as db:
        row = db.scalar(select(Release).where(Release.version == "0.48.0"))
        assert row.status == "falhou" and "pip install falhou" in row.error
    assert not (releases.packages_dir(_data(env)) / "0.48.0").exists()
    assert not (releases.packages_dir(_data(env)) / "0.48.0.montando").exists()


# ---------------------------------------------------------------- alertas, vigia e e-mail ----------------------------


def _vigia(env, enviados=None, falha=""):
    import asyncio

    def sender(cfg, senha, assunto, corpo):
        if falha:
            raise service.ServiceError(falha)
        enviados.append({"para": cfg["para"], "senha": senha, "assunto": assunto, "corpo": corpo})

    return asyncio.run(env["app"].state.watcher.once(sender))


def _ligar_email(c, csrf, **extra):
    return c.post("/configuracao", data={"csrf": csrf, "acao": "email", "ligado": "on", "host": "smtp.exemplo.com.br", "porta": "587",
                                         "seguranca": "starttls", "de": "central@exemplo.com.br", "para": "leo@exemplo.com.br, suporte@exemplo.com.br",
                                         "usuario": "central", "senha": "senha-smtp", "nivel": "bad", **extra}, follow_redirects=True)


def test_regras_de_alerta_configuraveis(env):
    c = _entrar(env)
    cid, token = _cliente_ativado(env, c)
    csrf = _csrf(c.get("/configuracao").text)
    disco = lambda pct: _contato(env, token, {**STATUS, "discos": [{"nome": "Servidor", "pct": pct, "total": 100, "usado": pct}]})
    disco(80)
    with env["sf"]() as db:
        assert service.health(db.get(Client, cid)).reason == "Disco em 80%"
    base = {"csrf": csrf, "acao": "regras", "disk_warn": "90", "disk_bad": "95", "silent_warn_h": "12", "silent_bad_h": "48", "license_warn_days": "10"}
    assert "menor que o crítico" in c.post("/configuracao", data={**base, "disk_warn": "96"}, follow_redirects=True).text
    assert "Regras de alerta salvas" in c.post("/configuracao", data=base, follow_redirects=True).text
    try:
        with env["sf"]() as db:
            cli = db.get(Client, cid)
            assert service.health(cli).level == "ok"  # 80% deixou de ser atenção
            assert service.health(cli, utcnow() + timedelta(hours=7)).level == "ok"
            assert service.health(cli, utcnow() + timedelta(hours=13)).reason == "Sem contato há 13 horas"
            assert service.health(cli, utcnow() + timedelta(hours=49)).level == "bad"
        assert "atenção em 90%" in c.get("/incidentes").text
        # as regras sobrevivem a uma reinicialização (ficam no banco)
        from central import alerts

        service.RULES.disk_warn = 1
        with env["sf"]() as db:
            assert alerts.load_rules(db).disk_warn == 90
    finally:
        service.RULES.__dict__.update(service.Rules().__dict__)


def test_vigia_registra_quem_parou_de_chamar_e_avisa_por_email(env):
    c = _entrar(env)
    cid, token = _cliente_ativado(env, c)
    _contato(env, token)
    csrf = _csrf(c.get("/configuracao").text)
    assert "informe o servidor SMTP" in c.post("/configuracao", data={"csrf": csrf, "acao": "email", "ligado": "on"}, follow_redirects=True).text
    assert "Endereço de e-mail inválido" in _ligar_email(c, csrf, para="sem-arroba").text
    html = _ligar_email(c, csrf).text
    assert "Avisos por e-mail salvos" in html and "senha-smtp" not in html and "Ligados" in html
    enviados: list = []
    assert _vigia(env, enviados) == 0  # tudo certo: nada a avisar
    # o cliente fica 4 dias sem chamar: ninguém dispara nada, é o vigia que percebe
    with env["sf"]() as db:
        db.get(Client, cid).last_seen_at = utcnow() - timedelta(days=4)
        db.commit()
    assert _vigia(env, enviados) == 1
    assert enviados[0]["assunto"] == "[Central MCP] Crítico: Empresa Exemplo: Sem contato há 4 dias"
    assert enviados[0]["senha"] == "senha-smtp" and f"/clientes/{cid}" in enviados[0]["corpo"]
    assert _vigia(env, enviados) == 0 and len(enviados) == 1  # o mesmo problema não é avisado de novo
    # voltou a chamar: o crítico resolvido também é avisado
    _contato(env, token)
    assert _vigia(env, enviados) == 1 and "Resolvido" in enviados[1]["assunto"] and "Voltou a fazer contato" in enviados[1]["assunto"]
    # problema de atenção não vai por e-mail no nível "só críticos"; no outro nível, vai
    _contato(env, token, {**STATUS, "backup": {"ultimo": "", "ok": False, "agendado": True}})
    assert _vigia(env, enviados) == 0
    _ligar_email(c, csrf, nivel="warn", senha="")
    _contato(env, token, {**STATUS, "discos": [{"nome": "Servidor", "pct": 78, "total": 100, "usado": 78}]})
    assert _vigia(env, enviados) == 1 and "Atenção" in enviados[2]["assunto"] and enviados[2]["senha"] == "senha-smtp"
    # atenção que vira crítico é avisada de novo
    _contato(env, token, {**STATUS, "discos": [{"nome": "Servidor", "pct": 93, "total": 100, "usado": 93}]})
    assert _vigia(env, enviados) == 1 and "Crítico" in enviados[3]["assunto"] and "Disco em 93%" in enviados[3]["assunto"]


def test_falha_no_email_aparece_e_nao_perde_o_aviso(env):
    c = _entrar(env)
    _, token = _cliente_ativado(env, c)
    csrf = _csrf(c.get("/configuracao").text)
    _ligar_email(c, csrf)
    _contato(env, token, {**STATUS, "servicos": [{"nome": "Chat IA", "ok": False}]})
    assert _vigia(env, falha="O servidor de e-mail recusou ou não respondeu: conexão recusada") == 0
    assert "O último envio falhou" in c.get("/configuracao").text
    enviados: list = []
    assert _vigia(env, enviados) == 1 and "Chat IA fora do ar" in enviados[0]["assunto"]
    assert "O último envio falhou" not in c.get("/configuracao").text
    # botão de teste usa o SMTP salvo
    env["app"].state.mail_sender = lambda cfg, senha, assunto, corpo: enviados.append({"assunto": assunto})
    assert "E-mail de teste enviado" in c.post("/configuracao", data={"csrf": csrf, "acao": "email-teste"}, follow_redirects=True).text
    assert enviados[-1]["assunto"] == "[Central MCP] E-mail de teste"


def test_arquivos_do_pacote_para_cliente_sem_internet(env):
    c = _entrar(env)
    _pacote(env, "0.48.0")
    html = c.get("/versoes").text
    assert "levar por arquivo" in html and "/versoes/1/imagem.tar.gz" in html
    assert c.get("/versoes/1/manifesto.txt").text.startswith("MCPPKG1.")
    assert c.get("/versoes/1/codigo.bundle").content == b"bundle-0.48.0"
    assert c.get("/versoes/1/central.db").status_code == 404
    env["c"].post("/sair", data={"csrf": _csrf(html)})
    assert env["c"].get("/versoes/1/codigo.bundle", follow_redirects=False).status_code == 303


def test_imagem_instala_tudo_que_o_codigo_importa():
    """A imagem instala só `dependencies` (sem o extra dev): todo pacote de fora importado em src tem de estar lá.

    O Conferir GitHub dava erro 500 em produção porque o httpx2 estava só no extra dev.
    """
    import ast
    import sys
    import tomllib
    from pathlib import Path

    raiz = Path(__file__).resolve().parent.parent
    deps = tomllib.loads((raiz / "pyproject.toml").read_text())["project"]["dependencies"]
    instalados = {re.split(r"[\[<>=!~ ]", d, maxsplit=1)[0].lower().replace("-", "_") for d in deps}
    nomes = {"multipart": "python_multipart", "pydantic": "pydantic_settings"}
    faltando = set()
    for arq in (raiz / "src" / "central").rglob("*.py"):
        for no in ast.walk(ast.parse(arq.read_text())):
            mods = [a.name for a in no.names] if isinstance(no, ast.Import) else \
                [no.module] if isinstance(no, ast.ImportFrom) and no.level == 0 and no.module else []
            for m in mods:
                topo = m.split(".")[0]
                if topo in sys.stdlib_module_names or topo == "central":
                    continue
                if nomes.get(topo, topo).lower() not in instalados:
                    faltando.add(topo)
    assert not faltando, f"faltam em dependencies: {sorted(faltando)}"


# ---------------------------------------------------------------- servidor da central --------------------------------


def _proc_falso(pasta, ocupado=100, parado=900):
    pasta.mkdir(exist_ok=True)
    (pasta / "stat").write_text(f"cpu  {ocupado} 0 0 {parado} 0 0 0 0 0 0\ncpu0 1 0 0 1 0 0 0 0 0 0\n")
    (pasta / "cpuinfo").write_text("processor\t: 0\nmodel name\t: Intel(R) Xeon(R)  E5-2680\n\nprocessor\t: 1\nmodel name\t: Intel(R) Xeon(R)  E5-2680\n")
    (pasta / "loadavg").write_text("0.42 0.30 0.25 1/300 999\n")
    (pasta / "meminfo").write_text("MemTotal:  4000000 kB\nMemFree:  500000 kB\nMemAvailable:  3000000 kB\nSwapTotal:  1000000 kB\nSwapFree:  750000 kB\n")
    (pasta / "uptime").write_text("93784.21 180000.00\n")
    (pasta / "mounts").write_text("proc /proc proc rw 0 0\ntmpfs /dev tmpfs rw 0 0\n")
    return pasta


def test_servidor_le_processador_memoria_e_discos(tmp_path, monkeypatch):
    from central import hostinfo

    monkeypatch.setattr(hostinfo, "_cpu_last", None)
    monkeypatch.setattr(hostinfo, "_cpu_pct", None)
    proc, dados, host = _proc_falso(tmp_path / "proc"), tmp_path / "dados", tmp_path / "host"
    (dados / "pacotes" / "0.49.0").mkdir(parents=True)
    (dados / "pacotes" / "0.49.0" / "imagem.tar.gz").write_bytes(b"x" * 5000)
    (dados / "central.db").write_bytes(b"y" * 2000)
    (dados / "montagem").mkdir()
    (dados / "montagem" / "log.txt").write_bytes(b"z" * 300)
    host.mkdir()
    (host / "hostname").write_text("mcp-central\n")
    (host / "os-release").write_text('NAME="Debian"\nPRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\n')
    s = hostinfo.snapshot(str(dados), proc, host)
    assert s["sistema"]["nome"] == "mcp-central" and s["sistema"]["sistema"] == "Debian GNU/Linux 12 (bookworm)"
    assert s["cpu"]["modelo"] == "Intel(R) Xeon(R) E5-2680" and s["cpu"]["nucleos"] == 2 and s["cpu"]["carga"] == [0.42, 0.30, 0.25]
    assert s["cpu"]["pct"] is None  # primeira leitura: nada para comparar
    assert s["memoria"]["total"] == 4000000 * 1024 and s["memoria"]["pct"] == 25.0 and s["memoria"]["troca_usada"] == 250000 * 1024
    assert s["no_ar_s"] == 93784.21
    assert s["dados"] == {"pacotes": 5000, "banco": 2000, "outros": 300, "total": 7300}
    # sem disco de verdade em /proc/mounts, sobra o da pasta de dados
    assert [d["dados"] for d in s["discos"]] == [True] and s["discos"][0]["total"] > 0 and 0 <= s["discos"][0]["pct"] <= 100
    # segunda leitura: 300 de 1000 tiques novos foram de trabalho
    _proc_falso(proc, ocupado=400, parado=1600)
    assert hostinfo.cpu(proc)["pct"] == 30.0
    # sem /proc legível nada quebra
    vazio = hostinfo.snapshot(str(tmp_path / "nao-existe"), tmp_path / "sem-proc", tmp_path / "sem-host")
    assert vazio["memoria"]["pct"] is None and vazio["discos"] == [] and vazio["no_ar_s"] is None and vazio["sistema"]["nome"] == ""


def test_visao_geral_mostra_o_servidor_da_central(env, painel):
    from starlette.testclient import TestClient

    c = env["c"]
    _novo(painel, env)
    html = c.get("/").text
    for some in ("Versões instaladas", "Últimos acontecimentos"):
        assert some not in html, some
    assert html.index("Todos os clientes") < html.index("Servidor da central")
    for tem in ("Clientes", "Críticos", "Em atenção", "Usuários em uso", "Hardware e sistema", "Discos", "Espaço livre",
                "Versões para distribuição", "Serviços da central", 'data-url="/visao-geral/servidor"', "/static/servidor.js"):
        assert tem in html, tem
    parte = c.get("/visao-geral/servidor")
    assert parte.status_code == 200 and "Hardware e sistema" in parte.text and "<html" not in parte.text
    assert parte.headers["cache-control"] == "private, no-store"
    assert c.get("/static/servidor.js").status_code == 200
    anon = TestClient(c.app)
    assert anon.get("/visao-geral/servidor", follow_redirects=False).headers["location"] == "/entrar"


def test_tamanho_e_tempo_para_gente_ler():
    from central.app import _size, _span

    assert [_size(n) for n in (None, 0, 900, 150 * 1024**2, 1536 * 1024**2, 246 * 1024**3)] == ["—", "0 B", "900 B", "150 MB", "1,5 GB", "246 GB"]
    assert [_span(s) for s in (None, 40, 600, 7800, 93784)] == ["—", "40 s", "10 min", "2 h e 10 min", "1 dia e 2 h"]


# ---------------------------------------------------------------- gasto de IA ----------------------------------------


def _ia(atual_mes, atual_usd, anterior_mes, anterior_usd, projetado=None):
    chave = lambda nome, prov, usd, origem="calculado", medido=None: {
        "provedor": prov, "nome": nome, "usd": usd, "tokens": 1000, "origem": origem, "calculado": usd, "medido": medido}
    return {"moeda": "USD",
            "atual": {"mes": atual_mes, "usd": atual_usd, "tokens": 3000, "projetado": projetado, "dias": 31, "dia": 21,
                      "chaves": [chave("Anthropic da empresa", "anthropic", round(atual_usd - 1.5, 2), "medido", round(atual_usd - 1.5, 2)),
                                 chave("openrouter", "openrouter", 1.0), chave("ChatGPT", "openai", 0.5, "parcial", 0.2)]},
            "anterior": {"mes": anterior_mes, "usd": anterior_usd, "tokens": 9000, "chaves": [chave("Anthropic da empresa", "anthropic", anterior_usd)]}}


def test_gasto_de_ia_nas_duas_colunas_e_na_ficha(env, painel):
    from datetime import timedelta

    from central.db import AiCost, utcnow

    hoje = utcnow().date()
    atual, anterior = hoje.strftime("%Y-%m"), (hoje.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    c = env["c"]
    cid, codigo = _novo(painel, env, nome="Cliente Com IA")
    token = _ativar(env, codigo).json()["token"]
    cid2, codigo2 = _novo(painel, env, nome="Cliente Antigo")
    token2 = _ativar(env, codigo2).json()["token"]
    assert _contato(env, token, {**STATUS, "ia": _ia(atual, 1234.56, anterior, 987.6, projetado=1800.0)}).status_code == 200
    assert _contato(env, token2).status_code == 200  # versão que ainda não envia o gasto
    for url in ("/", "/clientes"):
        html = c.get(url).text
        assert "IA mês atual" in html and "IA mês anterior" in html, url
        assert "US$ 1.234,56" in html and "US$ 987,60" in html and "projeção US$ 1.800,00" in html, url
        assert "sem dado" in html and "Total de IA a cobrar" in html and "1 de 2 clientes enviando o gasto" in html, url
    ficha = c.get(f"/clientes/{cid}?aba=ia").text
    for tem in ("Gasto com IA", "Anthropic da empresa", "OpenAI (ChatGPT)", "medido pelo provedor", "medição parcial",
                "calculado pelo MCP", "US$ 1.233,06", "US$ 1.800,00", "Meses guardados", "US$ 987,60"):
        assert tem in ficha, tem
    assert "ainda não envia o gasto de IA" in c.get(f"/clientes/{cid2}?aba=ia").text
    # o mês fica guardado e o contato seguinte atualiza o mesmo registro, sem duplicar
    _contato(env, token, {**STATUS, "ia": _ia(atual, 1300.0, anterior, 990.0)})
    with env["sf"]() as db:
        linhas = {r.month: r.usd for r in db.query(AiCost).filter(AiCost.client_id == cid)}
    assert linhas == {atual: 1300.0, anterior: 990.0}


def test_gasto_de_ia_de_status_velho_vai_para_a_coluna_do_mes_certo():
    from datetime import UTC, datetime

    from central.db import Client

    c = Client(name="x", status={"ia": _ia("2026-11", 50.0, "2026-10", 40.0)})
    cols = service.ai_columns(c, datetime(2026, 12, 5, tzinfo=UTC))  # o cliente parou de chamar em novembro
    assert cols["atual"] is None and cols["anterior"]["usd"] == 50.0 and cols["envia"] is True
    cols = service.ai_columns(c, datetime(2027, 1, 5, tzinfo=UTC))
    assert cols["atual"] is None and cols["anterior"] is None
    assert service.ai_totals([c], datetime(2026, 12, 5, tzinfo=UTC)) == {"atual": 0, "anterior": 50.0, "projetado": 0, "enviam": 1}


def test_gasto_de_ia_malformado_nao_entra():
    assert service.clean_ai(None) is None and service.clean_ai("x") is None
    assert service.clean_ai({"atual": {"mes": "dezembro", "usd": 1}}) is None
    limpo = service.clean_ai({"atual": {"mes": "2026-12", "usd": "nan", "tokens": -5, "projetado": "x",
                                        "chaves": [{"nome": "a" * 500, "usd": 1e12, "origem": "medido" * 9}, "lixo"]},
                              "anterior": {"mes": "2026-13"}})
    assert limpo["anterior"] is None and limpo["atual"]["usd"] == 0.0 and limpo["atual"]["tokens"] == 0
    assert limpo["atual"]["projetado"] is None
    assert len(limpo["atual"]["chaves"]) == 1 and len(limpo["atual"]["chaves"][0]["nome"]) == 120
    assert limpo["atual"]["chaves"][0]["usd"] == 0.0 and len(limpo["atual"]["chaves"][0]["origem"]) == 12


def test_dolar_e_mes_para_gente_ler():
    from central.app import _month, _usd

    assert [_usd(v) for v in (None, 0, 5, 1234.5, 1234567.891)] == ["—", "US$ 0,00", "US$ 5,00", "US$ 1.234,50", "US$ 1.234.567,89"]
    assert _month("2026-12") == "12/2026" and _month(None) == "—"


def test_marcar_incidente_como_resolvido(env, painel):
    cid, codigo = _novo(painel, env, nome="Cliente Teste")
    token = _ativar(env, codigo).json()["token"]
    caiu = {**STATUS, "conexoes": [{"nome": "erp", "banco": "firebird", "ok": False, "detalhe": "sem resposta"}]}
    ok = {**STATUS, "conexoes": [{"nome": "erp", "banco": "firebird", "ok": True, "ms": 12}]}
    nao_mediu = {**STATUS, "conexoes": []}  # logo depois de reiniciar o servidor do cliente
    c = env["c"]

    def situacao():
        with env["sf"]() as db:
            client = db.get(Client, cid)
            h = service.health(client)
            return h.level, [k for k in h.keys], [r[0] for r in h.resolved]

    def eventos(kind):
        with env["sf"]() as db:
            return [e.title for e in db.scalars(select(Event).where(Event.client_id == cid, Event.kind == kind))]

    _contato(env, token, caiu)
    assert situacao()[0] == "bad"
    assert "Marcar como resolvido" in c.get("/incidentes").text
    assert "Marcar como resolvido" in c.get(f"/clientes/{cid}").text

    r = painel(f"/clientes/{cid}/incidente", {"chave": "conexao:erp", "acao": "resolver", "voltar": "incidentes"})
    assert r.status_code == 303 and r.headers["location"] == "/incidentes"
    assert situacao() == ("ok", [], ["conexao:erp"])
    html = c.get("/incidentes").text
    assert "a falha continua" in html and "Reabrir" in html and "Nenhum cliente pede atenção" in html
    assert eventos("incidente.resolvido") == ['Marcado como resolvido: Conexão com o banco "erp" falhando']

    # a mesma falha no próximo status, ou um status sem a conexão medida: continua resolvido, sem novo aviso
    _contato(env, token, caiu)
    _contato(env, token, nao_mediu)
    _contato(env, token, caiu)
    assert situacao() == ("ok", [], ["conexao:erp"])
    assert len(eventos("status.problema")) == 1 and not eventos("status.resolvido")

    # voltou ao normal: a marcação some; a próxima queda abre de novo
    _contato(env, token, ok)
    assert situacao() == ("ok", [], [])
    _contato(env, token, caiu)
    assert situacao() == ("bad", ["conexao:erp"], [])

    # reabrir desfaz a marcação; incidente que não está aberto é recusado
    painel(f"/clientes/{cid}/incidente", {"chave": "conexao:erp", "acao": "resolver"})
    painel(f"/clientes/{cid}/incidente", {"chave": "conexao:erp", "acao": "reabrir"})
    assert situacao() == ("bad", ["conexao:erp"], [])
    painel(f"/clientes/{cid}/incidente", {"chave": "nao-existe", "acao": "resolver"})
    assert "já não está aberto" in c.get(f"/clientes/{cid}").text


def test_incidente_resolvido_reabre_se_piorar(env, painel):
    cid, codigo = _novo(painel, env, nome="Cliente Disco")
    token = _ativar(env, codigo).json()["token"]

    def disco(pct):
        return {**STATUS, "discos": [{"nome": "Servidor", "pct": pct}], "conexoes": [], "servicos": []}

    _contato(env, token, disco(78))
    painel(f"/clientes/{cid}/incidente", {"chave": "disco", "acao": "resolver"})
    _contato(env, token, disco(80))
    with env["sf"]() as db:
        assert service.health(db.get(Client, cid)).level == "ok"
    _contato(env, token, disco(95))
    with env["sf"]() as db:
        client = db.get(Client, cid)
        assert service.health(client).level == "bad" and not client.resolved_problems
