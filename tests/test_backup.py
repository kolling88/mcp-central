"""backup.sh: a data em data/.ultimo-backup, que o painel lê, só é gravada quando o backup termina por inteiro."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "backup.sh"
ANTES = b"2020-01-01T02:40:00+00:00\n"


def _executavel(caminho: Path, texto: str) -> None:
    caminho.write_text(texto)
    caminho.chmod(0o755)


@pytest.fixture
def central(tmp_path):
    """Uma instalação de mentira: cópia do script, .env, banco pequeno e um docker falso no PATH."""
    raiz, bindir, cron = tmp_path / "central", tmp_path / "bin", tmp_path / "cron.d"
    for pasta in (raiz / "data", bindir, cron):
        pasta.mkdir(parents=True)
    # o --agendar da cópia de teste nunca pode alcançar o cron de verdade
    script = SCRIPT.read_text(encoding="utf-8").replace("/etc/cron.d", str(cron))
    assert "/etc/cron.d" not in script
    (raiz / "backup.sh").write_text(script, encoding="utf-8")
    with sqlite3.connect(raiz / "data" / "central.db") as db:
        db.execute("CREATE TABLE t (x)")
    _executavel(bindir / "docker", f"""#!{sys.executable}
import sys
exec(sys.argv[-1].replace("/data/", {str(raiz / "data") + "/"!r}))
""")
    for nome in ("cron", "systemctl"):
        _executavel(bindir / nome, "#!/bin/sh\nexit 0\n")

    def rodar(*args, copia=None):
        (raiz / ".env").write_text("CHAVE=de-teste\n" + (f"CENTRAL_BACKUP_COPIA={copia}\n" if copia else ""))
        env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
        return subprocess.run(["bash", str(raiz / "backup.sh"), *args], check=False, env=env, capture_output=True,
                              text=True, timeout=60)

    return {"rodar": rodar, "data": raiz / "data" / ".ultimo-backup", "bin": bindir, "cron": cron, "tmp": tmp_path}


def _confere_data_nova(central):
    """A data gravada é válida e de agora: uma linha em branco ou a data antiga não passam."""
    gravada = datetime.fromisoformat(central["data"].read_text().strip())
    assert abs(datetime.now(UTC) - gravada) < timedelta(minutes=5)


def _destino_indisponivel(central) -> Path:
    (central["tmp"] / "arquivo").write_text("")
    return central["tmp"] / "arquivo" / "copia"


def _copia_parcial(central) -> Path:
    """O banco chega ao destino e o .env não."""
    destino = central["tmp"] / "externo"
    _executavel(central["bin"] / "cp", f"""#!/bin/bash
for ultimo; do :; done
[[ "$ultimo" == "{destino}/" ]] || exec {shutil.which("cp")} "$@"
for a; do [[ "$a" == backups/env-* || "$a" == "$ultimo" || "$a" == -* ]] || {shutil.which("cp")} "$a" "$ultimo"; done
exit 1
""")
    return destino


def _confere_falha(r, central):
    assert r.returncode == 0, r.stderr
    assert "✓ backup em" not in r.stdout
    assert "a cópia externa" in r.stderr and "sucesso não foi registrado" in r.stderr
    assert "há só a cópia local" in r.stderr


def test_copia_externa_concluida_registra_o_sucesso(central):
    central["data"].write_bytes(ANTES)
    destino = central["tmp"] / "externo"
    r = central["rodar"](copia=destino)
    assert r.returncode == 0, r.stderr
    _confere_data_nova(central)
    assert len(list(destino.glob("central-*.db"))) == 1 and len(list(destino.glob("env-*"))) == 1
    assert "✓ backup em" in r.stdout


@pytest.mark.parametrize("falha", [_destino_indisponivel, _copia_parcial])
def test_falha_na_copia_externa_mantem_a_data_anterior(central, falha):
    central["data"].write_bytes(ANTES)
    destino = falha(central)
    r = central["rodar"](copia=destino)
    assert central["data"].read_bytes() == ANTES
    _confere_falha(r, central)
    if falha is _copia_parcial:
        assert list(destino.glob("central-*.db")) and not list(destino.glob("env-*"))


@pytest.mark.parametrize("falha", [_destino_indisponivel, _copia_parcial])
def test_falha_sem_data_anterior_nao_cria_o_registro(central, falha):
    r = central["rodar"](copia=falha(central))
    assert not central["data"].exists()
    _confere_falha(r, central)


def test_sem_copia_externa_registra_o_sucesso(central):
    central["data"].write_bytes(ANTES)
    r = central["rodar"]()
    assert r.returncode == 0, r.stderr
    _confere_data_nova(central)
    assert "✓ backup em" in r.stdout


def test_destino_que_recusa_trocar_o_dono_registra_o_sucesso(central):
    """NFS com root_squash e FAT/exFAT: o cp -p copia tudo e sai com erro."""
    central["data"].write_bytes(ANTES)
    destino = central["tmp"] / "externo"
    _executavel(central["bin"] / "cp", f"""#!/bin/bash
{shutil.which("cp")} "$@" || exit
[[ "${{!#}}" == "{destino}/" ]] || exit 0
for a; do [[ "$a" != -p ]] || exit 1; done
""")
    r = central["rodar"](copia=destino)
    assert r.returncode == 0, r.stderr
    _confere_data_nova(central)
    assert len(list(destino.glob("central-*.db"))) == 1 and len(list(destino.glob("env-*"))) == 1
    assert "✓ backup em" in r.stdout


def test_falha_na_limpeza_do_destino_avisa_e_registra_o_sucesso(central):
    central["data"].write_bytes(ANTES)
    destino = central["tmp"] / "externo"
    destino.mkdir()
    for i in range(31):
        for nome in (f"central-antiga-{i}.db", f"env-antiga-{i}"):
            (destino / nome).write_text("")
            os.utime(destino / nome, (i, i))
    _executavel(central["bin"] / "rm", f"""#!/bin/bash
for a; do [[ "$a" != "{destino}/"* ]] || exit 1; done
exec {shutil.which("rm")} "$@"
""")
    r = central["rodar"](copia=destino)
    assert r.returncode == 0, r.stderr
    _confere_data_nova(central)
    assert "limpeza das antigas" in r.stderr
    assert "✓ backup em" in r.stdout


def test_agendar_acontece_mesmo_com_falha_na_copia_externa(central):
    r = central["rodar"]("--agendar", copia=_destino_indisponivel(central))
    assert (central["cron"] / "mcp-central-backup").is_file()
    assert not central["data"].exists()
    _confere_falha(r, central)
