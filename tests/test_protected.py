"""Tarefas agendadas usam a cópia protegida; mapa só fica amarelo com maioria não movível."""
import os

from unfrag import diskmap, protected, scheduler, startup
from unfrag.model import Extent, FileInfo

XML = '''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Actions><Exec>
<Command>%s</Command><Arguments>defrag C:</Arguments></Exec></Actions></Task>'''
ROOT = "C:\\Program Files\\Unfrag Dark\\agendado"


def repoint(command):
    return startup.repointed_xml(XML % command, lambda n: ROOT + "\\0.8.8\\" + n, ROOT, "0.8.8")


def test_user_folder_and_old_versions_are_migrated():
    out = repoint('"C:\\Users\\a\\unfrag.exe"')
    assert ROOT + "\\0.8.8\\unfrag.exe" in out and "defrag C:" in out
    assert repoint(ROOT + "\\0.8.1\\UnfragDark.exe")
    assert repoint(ROOT + "\\0.8.8\\unfrag.exe") is None
    assert repoint(ROOT + "\\0.9.0\\unfrag.exe") is None      # não rebaixa
    assert repoint("C:\\Python\\python.exe") is None


def test_copy_includes_runtime_folder(tmp_path):
    src = tmp_path / "src"
    (src / "runtime-1").mkdir(parents=True)
    (src / "runtime-1" / "a.dll").write_bytes(b"d")
    (src / "UnfragDark.exe").write_bytes(b"MZ1")
    for data in (b"MZ1", b"MZ2"):
        (src / "UnfragDark.exe").write_bytes(data)
        out = protected.copy_program(str(src / "UnfragDark.exe"), str(tmp_path / "dest"))
        assert open(out, "rb").read() == data
    assert sorted(os.listdir(tmp_path / "dest")) == ["UnfragDark.exe", "runtime-1"]


def test_schedule_command_points_to_protected_copy(monkeypatch):
    monkeypatch.setattr(protected, "active", lambda: True)
    monkeypatch.setattr(protected, "protected_exe", lambda s=None: "P\\unfrag.exe")
    monkeypatch.setattr(scheduler.sys, "frozen", True, raising=False)
    args = scheduler.build_create_args("C:", "quick", "semanal", "03:00")
    out = scheduler.secure_args(args)
    assert '"P\\unfrag.exe"' in out[out.index("/TR") + 1]


def test_minority_unmovable_does_not_paint_the_block():
    small = FileInfo("p", 1, [Extent(0, 0, 10)], skip="sistema")
    big = FileInfo("q", 1, [Extent(0, 100, 60)], skip="sistema")
    cells = diskmap.build_map(200, [], [small, big], 2)
    assert cells == [diskmap.USED, diskmap.UNMOVABLE]
