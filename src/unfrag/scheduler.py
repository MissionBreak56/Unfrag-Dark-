"""Agendamento via Agendador de Tarefas do Windows (schtasks)."""
from __future__ import annotations

import csv
import io
import re
import subprocess
import sys
from typing import List

from . import protected
from .system import NO_WINDOW

TASK_FOLDER = "UnfragDark"
FREQUENCIES = {"diária": "DAILY", "semanal": "WEEKLY", "mensal": "MONTHLY", "inicialização": "ONSTART"}
# ONSTART roda na inicialização do Windows, antes de os programas do usuário abrirem arquivos
MODES = ("quick", "defrag", "freespace", "trim")  # trim = otimização de SSD (sem mover arquivos)
_LETTER = re.compile(r"^[A-Za-z]$")
_TIME = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


def task_name(letter: str, frequency: str) -> str:
    return "%s\\%s-%s" % (TASK_FOLDER, _check_letter(letter), FREQUENCIES.get(frequency, frequency).lower())


def _app_command() -> str:
    if getattr(sys, "frozen", False):
        return '"%s"' % sys.executable
    return '"%s" -m unfrag' % sys.executable


def _check_letter(letter: str) -> str:
    drive = letter.strip().rstrip(":\\/")
    if not _LETTER.match(drive):
        raise ValueError("unidade inválida: %r (use uma letra, como C:)" % letter)
    return drive.upper()


def build_create_args(letter: str, mode: str, frequency: str, time_hhmm: str,
                      extra: str = "") -> List[str]:
    drive = _check_letter(letter)
    if mode not in MODES:
        raise ValueError("modo inválido: %r (use %s)" % (mode, ", ".join(MODES)))
    if frequency not in FREQUENCIES and frequency.upper() not in FREQUENCIES.values():
        raise ValueError("frequência inválida: %r" % frequency)
    sc = FREQUENCIES.get(frequency, frequency).upper()
    # ONSTART não usa /ST; não exija um horário que o Agendador ignora.
    if sc != "ONSTART" and not _TIME.match(time_hhmm.strip()):
        raise ValueError("horário inválido: %r (use HH:MM, por exemplo 03:00)" % time_hhmm)
    time_hhmm = time_hhmm.strip()
    if mode == "trim":
        cmd = "%s trim %s: --skip-battery --notify" % (_app_command(), drive)
    else:
        cmd = "%s defrag %s: --mode %s --skip-battery --notify %s" % (_app_command(), drive, mode, extra)
    if sc == "ONSTART":  # sem horário; como SYSTEM; espera 2 min para o Windows terminar de subir
        return ["schtasks", "/Create", "/F", "/TN", task_name(letter, frequency), "/SC", sc, "/DELAY", "0002:00",
                "/RU", "SYSTEM", "/RL", "HIGHEST", "/TR", cmd.strip()]
    return ["schtasks", "/Create", "/F", "/TN", task_name(letter, frequency), "/SC", sc,
            "/ST", time_hhmm, "/RL", "HIGHEST", "/TR", cmd.strip()]


def build_delete_args(letter: str, frequency: str) -> List[str]:
    return ["schtasks", "/Delete", "/F", "/TN", task_name(letter, frequency)]


def delete_managed_tasks() -> List[str]:
    """Remove somente tarefas na pasta exclusiva do Unfrag Dark."""
    if sys.platform != "win32":
        return []
    res = subprocess.run(["schtasks", "/Query", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, creationflags=NO_WINDOW)
    output = res.stdout or ""
    if res.returncode != 0 and not output.strip():
        error = (res.stderr or "").strip()
        if "no tasks" in error.lower() or "nenhuma tarefa" in error.lower():
            return []
        raise RuntimeError(error or "não foi possível consultar as tarefas agendadas")
    removed: List[str] = []
    for row in csv.reader(io.StringIO(output)):
        if not row:
            continue
        name = row[0].strip().strip('"')
        normalized = name.replace("/", "\\").rstrip("\\").lower()
        if not normalized.startswith("\\unfragdark\\"):
            continue
        run(["schtasks", "/Delete", "/F", "/TN", name])
        removed.append(name)
    return removed


def secure_args(args: List[str]) -> List[str]:
    """Troca, no /TR de uma criação, o .exe atual pela cópia protegida em Program Files."""
    if "/Create" not in args or "/TR" not in args or not protected.active():
        return args
    out = list(args)
    i = out.index("/TR") + 1
    out[i] = out[i].replace('"%s"' % sys.executable, '"%s"' % protected.protected_exe(), 1)
    return out


def run(args: List[str]) -> str:
    args = secure_args(args)
    res = subprocess.run(args, capture_output=True, text=True, creationflags=NO_WINDOW)
    out = (res.stdout or "") + (res.stderr or "")
    if res.returncode != 0:
        raise RuntimeError(out.strip() or "schtasks falhou")
    return out.strip()
