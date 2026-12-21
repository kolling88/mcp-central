"""O servidor onde a central roda: processador, memória, discos e há quanto tempo está no ar.

Tudo lido de /proc e do sistema de arquivos, sem rodar comando nenhum. Dentro do contêiner, /proc mostra o
processador, a memória e a carga da máquina inteira, e a pasta de dados é um disco da própria máquina. O nome e
o sistema da máquina vêm de /host/hostname e /host/os-release, que o docker-compose monta só para leitura; sem
eles a página mostra o que dá para saber (o núcleo do sistema).
"""

from __future__ import annotations

import os
import platform
import shutil
import time
from pathlib import Path
from typing import Any

PROC = Path("/proc")
HOST = Path("/host")
STARTED = time.time()
# sistemas de arquivos que não são disco de verdade
PSEUDO = {"proc", "sysfs", "tmpfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "overlay", "squashfs", "mqueue", "shm",
          "nsfs", "tracefs", "debugfs", "securityfs", "pstore", "bpf", "autofs", "fusectl", "configfs", "hugetlbfs",
          "ramfs", "binfmt_misc", "rpc_pipefs", "efivarfs"}

_cpu_last: tuple[float, float] | None = None  # (ocupado, total) da leitura anterior de /proc/stat
_cpu_pct: float | None = None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _cpu_times(proc: Path) -> tuple[float, float] | None:
    for line in _read(proc / "stat").splitlines():
        if line.startswith("cpu "):
            try:
                v = [float(x) for x in line.split()[1:]]
            except ValueError:
                return None
            if len(v) < 4:
                return None
            idle = v[3] + (v[4] if len(v) > 4 else 0)  # parado + esperando disco
            return sum(v[:8]) - idle, sum(v[:8])
    return None


def cpu_percent(proc: Path = PROC) -> float | None:
    """Uso do processador desde a leitura anterior (a página pergunta a cada poucos segundos). A primeira leitura
    não tem com o que comparar: devolve None."""
    global _cpu_last, _cpu_pct
    now = _cpu_times(proc)
    if now is None:
        return None
    last, _cpu_last = _cpu_last, now
    if last is not None and now[1] > last[1]:
        _cpu_pct = round(max(0.0, min(100.0, (now[0] - last[0]) * 100 / (now[1] - last[1]))), 1)
    return _cpu_pct


def cpu(proc: Path = PROC) -> dict[str, Any]:
    model, cores = "", 0
    for line in _read(proc / "cpuinfo").splitlines():
        key, _, value = line.partition(":")
        key = key.strip()
        if key == "processor":
            cores += 1
        elif key in ("model name", "Model", "Hardware") and not model:
            model = " ".join(value.split())
    load = _read(proc / "loadavg").split()[:3]
    try:
        carga = [float(x) for x in load]
    except ValueError:
        carga = []
    return {"modelo": model, "nucleos": cores or (os.cpu_count() or 0), "carga": carga, "pct": cpu_percent(proc)}


def memory(proc: Path = PROC) -> dict[str, Any]:
    mem: dict[str, int] = {}
    for line in _read(proc / "meminfo").splitlines():
        key, _, rest = line.partition(":")
        part = rest.split()
        if part and part[0].isdigit():
            mem[key] = int(part[0]) * 1024
    total, free = mem.get("MemTotal", 0), mem.get("MemAvailable", mem.get("MemFree", 0))
    swap_total, swap_free = mem.get("SwapTotal", 0), mem.get("SwapFree", 0)
    return {"total": total, "usada": max(total - free, 0), "livre": free,
            "pct": round((total - free) * 100 / total, 1) if total else None,
            "troca_total": swap_total, "troca_usada": max(swap_total - swap_free, 0)}


def uptime(proc: Path = PROC) -> float | None:
    try:
        return float(_read(proc / "uptime").split()[0])
    except (IndexError, ValueError):
        return None


def _usage(path: str) -> dict[str, Any] | None:
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    if not u.total:
        return None
    return {"total": u.total, "usado": u.used, "livre": u.free, "pct": round(u.used * 100 / u.total, 1)}


def disks(data_dir: str, proc: Path = PROC) -> list[dict[str, Any]]:
    """Os discos que a central enxerga, um por dispositivo; o da pasta de dados vem primeiro e marcado."""
    try:
        data_dev = os.stat(data_dir).st_dev
    except OSError:
        data_dev = None
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for line in _read(proc / "mounts").splitlines():
        part = line.split()
        if len(part) < 3 or part[2] in PSEUDO or not part[0].startswith("/dev/"):
            continue
        mount = part[1].replace("\\040", " ")
        try:
            dev = os.stat(mount).st_dev
        except OSError:
            continue
        if dev in seen:
            continue
        u = _usage(mount)
        if u is None:
            continue
        seen.add(dev)
        out.append({"dispositivo": part[0], "tipo": part[2], "dados": dev == data_dev, **u})
    if data_dev is not None and data_dev not in seen:  # /proc/mounts não ajudou: ao menos o disco dos dados
        u = _usage(data_dir)
        if u is not None:
            out.append({"dispositivo": "", "tipo": "", "dados": True, **u})
    return sorted(out, key=lambda d: (not d["dados"], d["dispositivo"]))


def _tree_size(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def data_usage(data_dir: str) -> dict[str, int]:
    """O que a central ocupa na pasta de dados: pacotes das versões, banco e o resto (montagem em andamento)."""
    base = Path(data_dir)
    pacotes = _tree_size(base / "pacotes")
    banco = 0
    for f in base.glob("central.db*"):
        try:
            banco += f.stat().st_size
        except OSError:
            pass
    total = _tree_size(base)
    return {"pacotes": pacotes, "banco": banco, "outros": max(total - pacotes - banco, 0), "total": total}


def system(host: Path = HOST) -> dict[str, str]:
    name = _read(host / "hostname").strip()
    pretty = ""
    for line in _read(host / "os-release").splitlines():
        if line.startswith("PRETTY_NAME="):
            pretty = line.split("=", 1)[1].strip().strip('"')
    return {"nome": name, "sistema": pretty, "nucleo": platform.release(), "arquitetura": platform.machine()}


def snapshot(data_dir: str, proc: Path = PROC, host: Path = HOST) -> dict[str, Any]:
    return {"sistema": system(host), "cpu": cpu(proc), "memoria": memory(proc), "discos": disks(data_dir, proc),
            "dados": data_usage(data_dir), "no_ar_s": uptime(proc), "central_no_ar_s": round(time.time() - STARTED)}
