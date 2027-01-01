"""Iniciar com o Windows, minimizado na bandeja, por uma tarefa agendada de logon.

Uma entrada na chave Run não serve: o programa pede administrador e o Windows ignora em silêncio
programas elevados que iniciam por ali. A tarefa agendada com "privilégios mais altos" inicia sem
pedir confirmação a cada logon, e o XML permite rodar também na bateria."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from typing import List, Optional
from xml.sax.saxutils import escape

from . import protected

TASK_NAME = "UnfragDark\\Iniciar com o Windows"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def program_command() -> List[str]:
    """Comando que inicia o app na bandeja (o .exe empacotado ou `python -m unfrag`)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "gui", "--tray"]
    return [sys.executable, "-m", "unfrag", "gui", "--tray"]


def build_task_xml(command: List[str], delay: str = "PT20S") -> str:
    exe, args = command[0], " ".join('"%s"' % a if " " in a else a for a in command[1:])
    return """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Inicia o Unfrag Dark minimizado na bandeja do sistema.</Description></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><Delay>%s</Delay></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>%s</Command><Arguments>%s</Arguments></Exec></Actions>
</Task>
""" % (delay, escape(exe), escape(args))


def _schtasks(args: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks"] + args, capture_output=True, text=True, timeout=timeout,
                          creationflags=_NO_WINDOW)


def is_enabled() -> bool:
    if os.name != "nt":
        return False
    try:
        return _schtasks(["/Query", "/TN", TASK_NAME]).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def enable(command: Optional[List[str]] = None) -> Optional[str]:
    """Cria a tarefa. Devolve None se deu certo, ou a mensagem de erro."""
    if os.name != "nt":
        return "disponível só no Windows"
    try:
        if command is None:
            command = program_command()
            command[0] = protected.protected_exe(command[0])
        return _register(TASK_NAME, build_task_xml(command))
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)


def _register(name: str, xml: str) -> Optional[str]:
    path = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-16") as fh:
            fh.write(xml)
            path = fh.name
        res = _schtasks(["/Create", "/F", "/TN", name, "/XML", path])
        if res.returncode != 0:
            return (res.stderr or res.stdout or "erro desconhecido").strip()
        return None
    finally:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


def disable() -> Optional[str]:
    if os.name != "nt":
        return "disponível só no Windows"
    try:
        res = _schtasks(["/Delete", "/F", "/TN", TASK_NAME])
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if res.returncode != 0 and is_enabled():
        return (res.stderr or res.stdout or "erro desconhecido").strip()
    return None


_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def _version_key(path: str) -> tuple:
    parts = os.path.basename(os.path.dirname(path)).split(".")
    return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else ()


def repointed_xml(xml: str, target_for, root: str, current: str) -> Optional[str]:
    """XML da tarefa apontando para a cópia protegida, ou None se não precisa mudar."""
    body = xml[xml.index("?>") + 2:] if xml.lstrip().startswith("<?xml") else xml
    ET.register_namespace("", _NS)
    task = ET.fromstring(body.strip())
    node = task.find(".//{%s}Exec/{%s}Command" % (_NS, _NS))
    if node is None or not node.text:
        return None
    command = node.text.strip().strip('"')
    name = command.replace("/", "\\").rsplit("\\", 1)[-1]
    if name.lower() not in ("unfrag.exe", "unfragdark.exe"):
        return None
    if command.lower().startswith(root.lower()):
        old = _version_key(command.replace("\\", os.sep))
        if not old or old >= tuple(int(p) for p in current.split(".")):
            return None
    node.text = target_for(name)
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(task, encoding="unicode")


def repair_tasks() -> List[str]:
    """Migra tarefas antigas (que apontam para pastas do usuário ou versões velhas) para a cópia protegida.

    Copia sempre a partir do programa em execução, nunca do caminho que estava na tarefa."""
    if not protected.active():
        return []
    from . import __version__, scheduler

    here = os.path.dirname(sys.executable)

    def target_for(name: str) -> str:
        source = os.path.join(here, name)
        return protected.protected_exe(source if os.path.isfile(source) else sys.executable)

    listing = _schtasks(["/Query", "/FO", "CSV", "/NH"]).stdout or ""
    names = sorted({line.split('","')[0].strip('"') for line in listing.splitlines()
                    if line.lower().startswith('"\\%s\\' % scheduler.TASK_FOLDER.lower())})
    fixed = []
    for task in names:
        res = _schtasks(["/Query", "/TN", task, "/XML"])
        if res.returncode != 0:
            raise OSError("não foi possível ler a tarefa %s" % task)
        xml = repointed_xml(res.stdout, target_for, protected.root_dir(), __version__)
        if xml:
            error = _register(task, xml)
            if error:
                raise OSError("%s: %s" % (task, error))
            fixed.append(task)
    return fixed
