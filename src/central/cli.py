"""Linha de comando da central: ``central serve`` e ``central criar-admin``."""

from __future__ import annotations

import argparse
import getpass
import sys

from sqlalchemy import select

from .config import get_settings
from .db import Admin, make_session_factory
from .passwords import hash_password, password_problem


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="central")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="sobe a central (API do agente + painel)")
    a = sub.add_parser("criar-admin", help="cria ou redefine uma conta da central")
    a.add_argument("usuario")
    a.add_argument("--senha-stdin", action="store_true", help="lê a senha da entrada padrão")
    r = sub.add_parser("versao-registrar", help="(montador) confere e assina o pacote de uma versão já montada")
    r.add_argument("versao")
    r.add_argument("commit")
    f = sub.add_parser("versao-falhou", help="(montador) marca que a montagem de uma versão falhou")
    f.add_argument("versao")
    f.add_argument("motivo", nargs="?", default="")
    sub.add_parser("github-acesso", help="(montador) repositório, ramo e token do GitHub, um por linha")
    args = p.parse_args(argv)
    s = get_settings()
    if args.cmd in ("versao-registrar", "versao-falhou", "github-acesso"):
        from . import releases
        from .service import ServiceError, Vault

        sf = make_session_factory(s.database_url)
        try:
            with sf() as db:
                if args.cmd == "github-acesso":
                    gh = releases.github_config(db, Vault(s.secret_key))
                    print(gh["repo"], gh["ramo"], gh["token"], sep="\n")
                elif args.cmd == "versao-falhou":
                    releases.fail(db, args.versao, args.motivo or sys.stdin.read())
                else:
                    row = releases.register(db, Vault(s.secret_key), s.data_dir, args.versao, args.commit)
                    print(f"versão {row.version} guardada ({row.size / 1048576:.0f} MB)")
                db.commit()
        except ServiceError as e:
            sys.exit(f"erro: {e}")
        return
    if args.cmd == "serve":
        import uvicorn

        from .app import create_app

        uvicorn.run(create_app(s), host=s.host, port=s.port, proxy_headers=True, forwarded_allow_ips=s.trusted_proxies)
        return
    password = sys.stdin.readline().rstrip("\n") if args.senha_stdin else getpass.getpass("Senha: ")
    if password_problem(password):
        sys.exit("erro: " + password_problem(password))
    username = args.usuario.strip().lower()
    sf = make_session_factory(s.database_url)
    with sf() as db:
        row = db.scalar(select(Admin).where(Admin.username == username))
        if row is None:
            db.add(Admin(username=username, password_hash=hash_password(password)))
        else:
            row.password_hash = hash_password(password)
        db.commit()
    print(f"conta {username} pronta")
