"""Cópia do programa em Program Files para as tarefas agendadas.

As tarefas rodam elevadas (ou como SYSTEM) sem pedir confirmação. Se apontassem para um .exe numa pasta
do usuário, qualquer programa sem privilégio poderia trocá-lo e ganhar o controle da máquina. Por isso
elas usam uma cópia em Program Files, onde só um administrador escreve.
"""
from __future__ import annotations

import filecmp
import os
import shutil
import sys
import tempfile
from typing import Optional

from . import __version__


def active() -> bool:
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def program_files() -> str:
    """Lida do registro da máquina: a variável %ProgramFiles% pode ser trocada pelo próprio usuário."""
    import winreg  # type: ignore[import-not-found]
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion", 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        return winreg.QueryValueEx(key, "ProgramFilesDir")[0]


def root_dir() -> str:
    return os.path.join(program_files(), "Unfrag Dark", "agendado")


def copy_program(source_exe: str, dest_dir: str) -> str:
    """Copia o .exe (e a pasta runtime-* ao lado, se houver) para `dest_dir`; cada peça entra inteira."""
    os.makedirs(dest_dir, exist_ok=True)
    src_dir = os.path.dirname(os.path.abspath(source_exe))
    for name in os.listdir(src_dir):
        source, target = os.path.join(src_dir, name), os.path.join(dest_dir, name)
        if name.startswith("runtime-") and os.path.isdir(source) and not os.path.isdir(target):
            staging = tempfile.mkdtemp(prefix=".copia-", dir=dest_dir)
            try:
                shutil.copytree(source, staging, dirs_exist_ok=True)
                os.replace(staging, target)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
    target = os.path.join(dest_dir, os.path.basename(source_exe))
    if not (os.path.isfile(target) and filecmp.cmp(source_exe, target, shallow=False)):
        shutil.copyfile(source_exe, target + ".new")
        os.replace(target + ".new", target)
    return target


def protected_exe(source: Optional[str] = None) -> str:
    """Caminho que uma tarefa agendada deve executar. Falha (OSError) em vez de usar a pasta do usuário."""
    source = source or sys.executable
    if not active():
        return source
    root = root_dir()
    if os.path.normcase(source).startswith(os.path.normcase(root) + os.sep):
        return source
    return copy_program(source, os.path.join(root, __version__))
