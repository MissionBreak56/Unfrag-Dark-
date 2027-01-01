"""Instalador: cópia, atalhos, registro, desinstalação e a janela (cores e cantos arredondados)."""
import os

import pytest

from unfrag import installer


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isola pastas do usuário (LOCALAPPDATA, APPDATA, Área de Trabalho) em tmp_path."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setattr(installer.os.path, "expanduser", lambda p: str(tmp_path / "home") if p == "~" else p)
    src = tmp_path / "src"
    src.mkdir()
    for f in ("UnfragDark.exe", "unfrag.exe"):
        (src / f).write_bytes(b"MZ" + f.encode())
    return tmp_path, str(src)


def test_find_payload(env):
    tmp, src = env
    assert installer.find_payload(src) == src
    assert installer.find_payload(str(tmp / "vazio")) is None
    (tmp / "vazio").mkdir()
    (tmp / "vazio" / "UnfragDark.exe").write_bytes(b"x")          # falta o unfrag.exe
    assert installer.find_payload(str(tmp / "vazio")) is None


def test_default_dir_is_per_user_and_no_admin(env):
    tmp, _ = env
    assert installer.default_dir() == os.path.join(str(tmp / "local"), "Programs", "Unfrag Dark")
    assert installer.start_menu_dir().startswith(str(tmp / "roaming"))


def test_copy_payload_replaces_old_files_atomically(env):
    tmp, src = env
    dest = installer.default_dir()
    os.makedirs(dest)
    with open(os.path.join(dest, "unfrag.exe"), "wb") as fh:
        fh.write(b"versao antiga")
    written = installer.copy_payload(src, dest)
    assert len(written) == 2
    with open(os.path.join(dest, "unfrag.exe"), "rb") as fh:
        assert fh.read() == b"MZunfrag.exe"
    assert not [f for f in os.listdir(dest) if f.endswith(".new")]  # nada temporário sobrando


def test_install_creates_everything_and_logs_each_step(env, monkeypatch):
    tmp, src = env
    dest = installer.default_dir()
    registered = []
    monkeypatch.setattr(installer, "register_uninstall", lambda d, version=None: registered.append(d))
    steps = []
    installer.install(dest, src, True, steps.append)
    assert os.path.isfile(os.path.join(dest, "UnfragDark.exe"))
    assert os.path.isfile(os.path.join(dest, "unfrag.exe"))
    assert os.path.isfile(os.path.join(dest, "uninstall.exe"))       # o instalador vira desinstalador
    menu = installer.start_menu_dir()
    assert os.path.exists(os.path.join(menu, "Unfrag Dark.lnk"))
    assert os.path.exists(os.path.join(menu, "Desinstalar Unfrag Dark.lnk"))
    assert os.path.exists(os.path.join(installer.desktop_dir(), "Unfrag Dark.lnk"))
    assert registered == [dest]
    assert len(steps) == 5 and steps[0].startswith("Copiando")       # 5 passos com atalho na área de trabalho


def test_install_without_desktop_shortcut(env, monkeypatch):
    _, src = env
    monkeypatch.setattr(installer, "register_uninstall", lambda d, version=None: None)
    steps = []
    installer.install(installer.default_dir(), src, False, steps.append)
    assert not os.path.exists(os.path.join(installer.desktop_dir(), "Unfrag Dark.lnk"))
    assert len(steps) == 4


def test_uninstall_removes_program_shortcuts_and_keeps_settings(env, monkeypatch):
    tmp, src = env
    monkeypatch.setattr(installer, "register_uninstall", lambda d, version=None: None)
    dest = installer.default_dir()
    installer.install(dest, src, True, lambda t: None)
    settings = installer.settings_dir()
    os.makedirs(settings)
    with open(os.path.join(settings, "settings.json"), "w") as fh:
        fh.write("{}")
    removed = []
    monkeypatch.setattr(installer, "unregister_uninstall", lambda: removed.append(1))
    steps = []
    installer.uninstall(dest, False, steps.append)
    assert not os.path.exists(dest)
    assert not os.path.exists(installer.start_menu_dir())
    assert not os.path.exists(os.path.join(installer.desktop_dir(), "Unfrag Dark.lnk"))
    assert removed == [1]
    assert os.path.exists(os.path.join(settings, "settings.json"))   # padrão: mantém as configurações



def test_deferred_removal_script_retries_until_install_dir_is_removed(env, monkeypatch, tmp_path):
    _, _ = env
    dest = str(tmp_path / "locked-app")
    os.makedirs(dest)
    monkeypatch.setattr(installer, "IS_WINDOWS", True)
    monkeypatch.setattr(installer.tempfile, "gettempdir", lambda: str(tmp_path))
    launched = []
    monkeypatch.setattr(installer.subprocess, "Popen", lambda *a, **kw: launched.append((a, kw)))
    installer.schedule_deferred_removal(dest)
    assert len(launched) == 1
    args, kwargs = launched[0]
    assert args[0][:4] == ["cmd.exe", "/d", "/c", os.path.join(str(tmp_path), "unfrag-remove-%d.cmd" % os.getpid())]
    assert kwargs["creationflags"] != 0
    script = open(args[0][3], encoding="utf-8").read()
    assert "for /L %%i in (1,1,60)" in script
    assert 'rmdir /s /q "' + dest + '"' in script
    assert "timeout /t 1" in script


def test_uninstall_can_delete_settings(env, monkeypatch):
    _, src = env
    monkeypatch.setattr(installer, "register_uninstall", lambda d, version=None: None)
    monkeypatch.setattr(installer, "unregister_uninstall", lambda: None)
    dest = installer.default_dir()
    installer.install(dest, src, False, lambda t: None)
    os.makedirs(installer.settings_dir())
    installer.uninstall(dest, True, lambda t: None)
    assert not os.path.exists(installer.settings_dir())


def test_uninstall_when_files_are_already_gone(env, monkeypatch):
    monkeypatch.setattr(installer, "unregister_uninstall", lambda: None)
    installer.uninstall(str(env[0] / "nunca-existiu"), False, lambda t: None)   # não pode quebrar


def test_shortcut_script_escapes_quotes_and_targets_the_right_file():
    s = installer.shortcut_script(r"C:\Users\Ana's\Start\Unfrag Dark.lnk", r"C:\P\UnfragDark.exe", r"C:\P", "Oi 'x'")
    assert "CreateShortcut('C:\\Users\\Ana''s\\Start\\Unfrag Dark.lnk')" in s
    assert "$s.TargetPath='C:\\P\\UnfragDark.exe'" in s
    assert "$s.Description='Oi ''x'''" in s


def test_create_shortcut_writes_a_marker_off_windows(env, monkeypatch):
    tmp, _ = env
    monkeypatch.setattr(installer, "IS_WINDOWS", False)
    link = str(tmp / "a" / "x.lnk")
    installer.create_shortcut(link, "alvo.exe", "pasta", "d")
    assert open(link, encoding="utf-8").read() == "alvo.exe"


def test_register_is_a_noop_off_windows(monkeypatch):
    monkeypatch.setattr(installer, "IS_WINDOWS", False)
    installer.register_uninstall("C:\\x")       # não pode importar winreg nem falhar
    installer.unregister_uninstall()


def test_remove_tree_keeps_what_is_asked(tmp_path):
    d = tmp_path / "app"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "a.txt").write_text("x")
    (d / "keep.txt").write_text("k")
    installer.remove_tree(str(d), keep=str(d / "keep.txt"))
    assert (d / "keep.txt").exists() and not (d / "sub").exists()
    installer.remove_tree(str(tmp_path / "nada"))  # inexistente: sem erro


# ---- janela ---------------------------------------------------------------------------------------
def _tk_or_skip():
    import tkinter as tk
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("sem display")
    return root


def test_window_uses_app_palette_and_rounded_card(env):
    _, src = env
    root = _tk_or_skip()
    try:
        from unfrag import palette
        w = installer.InstallerWindow(root, False, src)
        root.update()
        assert w.c["panel"] == palette.full(palette.DEFAULT_BASE)["panel"]
        # cartão arredondado: o polígono tem cantos (mais pontos que um retângulo de 4 vértices)
        polys = [i for i in w.canvas.find_all() if w.canvas.type(i) == "polygon"]
        assert polys and len(w.canvas.coords(polys[0])) > 8
        assert w.canvas.itemcget(polys[0], "fill") == w.c["panel"]
    finally:
        root.destroy()


def test_window_welcome_then_error_when_payload_missing(env, monkeypatch, tmp_path):
    root = _tk_or_skip()
    try:
        monkeypatch.setattr(installer, "payload_dir", lambda: str(tmp_path / "nada"))
        w = installer.InstallerWindow(root, False, None)   # sem arquivos ao lado: mensagem clara
        root.update()
        labels = [c.cget("text") for c in w.body.winfo_children() if c.winfo_class() == "Label"]
        assert any("não encontrados" in t for t in labels)
    finally:
        root.destroy()


def test_window_install_flow_with_background_thread(env, monkeypatch):
    _, src = env
    root = _tk_or_skip()
    try:
        import time
        monkeypatch.setattr(installer, "register_uninstall", lambda d, version=None: None)
        w = installer.InstallerWindow(root, False, src)
        w.desktop.set(False)
        w.start_install()
        end = time.time() + 10
        while time.time() < end and not os.path.isfile(os.path.join(w.dest, "uninstall.exe")):
            root.update()
            time.sleep(0.02)
        end = time.time() + 5
        while time.time() < end:  # espera a tela final
            root.update()
            time.sleep(0.02)
            if any("concluída" in c.cget("text") for c in w.body.winfo_children() if c.winfo_class() == "Label"):
                break
        labels = [c.cget("text") for c in w.body.winfo_children() if c.winfo_class() == "Label"]
        assert any("Instalação concluída" in t for t in labels)
    finally:
        root.destroy()


def test_window_uninstall_mode_offers_settings_choice(env):
    root = _tk_or_skip()
    try:
        w = installer.InstallerWindow(root, True, None)
        root.update()
        texts = [c.cget("text") for c in w.body.winfo_children() if c.winfo_class() in ("Label", "Checkbutton")]
        assert any("Remover o Unfrag Dark" in t for t in texts)
        assert any("configurações" in t for t in texts)
    finally:
        root.destroy()


def test_uninstall_shortcut_passes_uninstall_flag(env, monkeypatch):
    _, src = env
    monkeypatch.setattr(installer, "register_uninstall", lambda d, version=None: None)
    calls = []
    monkeypatch.setattr(installer, "create_shortcut",
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    installer.install(installer.default_dir(), src, False, lambda t: None)
    uninstall_calls = [c for c in calls if "Desinstalar " in c[0][0]]
    assert len(uninstall_calls) == 1
    assert uninstall_calls[0][1]["arguments"] == "--uninstall"


def test_shortcut_script_includes_uninstall_arguments():
    s = installer.shortcut_script("uninstall.lnk", "uninstall.exe", "C:/App",
                                  "Desinstalar", arguments="--uninstall")
    assert "$s.Arguments='--uninstall'" in s



def test_transaction_rolls_back_all_payload_files_on_replace_failure(env, monkeypatch):
    tmp, src = env
    dest = installer.default_dir()
    os.makedirs(dest)
    old_gui = os.path.join(dest, "UnfragDark.exe")
    old_cli = os.path.join(dest, "unfrag.exe")
    open(old_gui, "wb").write(b"GUI antiga")
    open(old_cli, "wb").write(b"CLI antiga")

    real_replace = installer.os.replace
    failed = [False]

    def replace_once(source, target):
        if source.endswith(os.path.join("stage", "unfrag.exe")) and not failed[0]:
            failed[0] = True
            raise OSError("falha simulada durante commit")
        return real_replace(source, target)

    monkeypatch.setattr(installer.os, "replace", replace_once)
    with pytest.raises(OSError, match="falha simulada"):
        installer.copy_payload(src, dest)

    assert open(old_gui, "rb").read() == b"GUI antiga"
    assert open(old_cli, "rb").read() == b"CLI antiga"
    assert not [n for n in os.listdir(dest) if n.startswith(".unfrag-update-")]


def test_transaction_removes_new_files_when_rollback_has_no_previous_version(env, monkeypatch):
    tmp, src = env
    dest = installer.default_dir()
    real_replace = installer.os.replace
    failed = [False]

    def replace_once(source, target):
        if source.endswith(os.path.join("stage", "unfrag.exe")) and not failed[0]:
            failed[0] = True
            raise OSError("falha simulada")
        return real_replace(source, target)

    monkeypatch.setattr(installer.os, "replace", replace_once)
    with pytest.raises(OSError):
        installer.copy_payload(src, dest)
    assert not os.path.exists(os.path.join(dest, "UnfragDark.exe"))
    assert not os.path.exists(os.path.join(dest, "unfrag.exe"))


def test_recover_pending_transaction_restores_previous_files(env):
    tmp, _ = env
    dest = installer.default_dir()
    os.makedirs(dest)
    target = os.path.join(dest, "UnfragDark.exe")
    open(target, "wb").write(b"nova incompleta")
    transaction = os.path.join(dest, ".unfrag-update-interrupted")
    os.makedirs(os.path.join(transaction, "backup"))
    open(os.path.join(transaction, "backup", "UnfragDark.exe"), "wb").write(b"versao anterior")
    import json
    with open(os.path.join(transaction, "journal.json"), "w", encoding="utf-8") as stream:
        json.dump([{"name": "UnfragDark.exe", "existed": True}], stream)

    installer.recover_pending_updates(dest)

    assert open(target, "rb").read() == b"versao anterior"
    assert not os.path.exists(transaction)


def test_recover_pending_transaction_removes_files_that_did_not_previously_exist(env):
    tmp, _ = env
    dest = installer.default_dir()
    os.makedirs(dest)
    target = os.path.join(dest, "unfrag.exe")
    open(target, "wb").write(b"novo")
    transaction = os.path.join(dest, ".unfrag-update-new")
    os.makedirs(os.path.join(transaction, "backup"))
    import json
    with open(os.path.join(transaction, "journal.json"), "w", encoding="utf-8") as stream:
        json.dump([{"name": "unfrag.exe", "existed": False}], stream)

    installer.recover_pending_updates(dest)

    assert not os.path.exists(target)
    assert not os.path.exists(transaction)


def test_folder_payload_installs_runtime_and_drops_the_old_one(env):
    tmp, src = env
    app = os.path.join(src, "app")
    os.makedirs(os.path.join(app, "runtime-9.0.0", "sub"))
    with open(os.path.join(app, "UnfragDark.exe"), "wb") as fh:
        fh.write(b"MZpasta")
    with open(os.path.join(app, "runtime-9.0.0", "sub", "a.dll"), "wb") as fh:
        fh.write(b"dll")
    os.remove(os.path.join(src, "UnfragDark.exe"))          # o pacote novo não leva o arquivo único
    assert installer.find_payload(src) == src
    dest = installer.default_dir()
    os.makedirs(os.path.join(dest, "runtime-8.0.0"))
    for _ in range(2):                                      # a segunda vez é uma reinstalação
        installer.copy_payload(src, dest)
    with open(os.path.join(dest, "UnfragDark.exe"), "rb") as fh:
        assert fh.read() == b"MZpasta"
    assert os.path.isfile(os.path.join(dest, "runtime-9.0.0", "sub", "a.dll"))
    assert sorted(n for n in os.listdir(dest) if "runtime" in n) == ["runtime-9.0.0"]


def test_icon_has_a_sharp_frame_for_every_size():
    Image = pytest.importorskip("PIL.Image")
    from unfrag.resources import resource_path
    with Image.open(resource_path("icon.ico")) as ico:
        assert {16, 24, 32, 48, 64, 256} <= {w for w, _ in ico.info["sizes"]}
