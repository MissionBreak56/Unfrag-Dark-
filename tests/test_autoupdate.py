"""Atualização automática: detecção da instalação, somas, download seguro, verificação e modo silencioso."""
import hashlib
import io
import os
import sys

import pytest

from unfrag import autoupdate, installer, updater
from unfrag.autoupdate import UpdateError

GOOD = b"instalador de teste" * 100
DIGEST = hashlib.sha256(GOOD).hexdigest()


class FakeResp(io.BytesIO):
    def __init__(self, data, url, headers=None):
        super().__init__(data)
        self._url = url
        self.headers = headers or {"Content-Length": str(len(data))}

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(routes):
    def opener(req, timeout=None):
        url = req.full_url
        if url not in routes:
            raise OSError("404 %s" % url)
        data, final = routes[url]
        return FakeResp(data, final or url)
    return opener


# ---- somas e URLs ----------------------------------------------------------------------------------
def test_parse_sums_accepts_sha256sum_formats():
    text = "%s  UnfragSetup.exe\n%s *unfrag.exe\nlixo\n" % ("A" * 64, "b" * 64)
    sums = autoupdate.parse_sums(text)
    assert sums == {"UnfragSetup.exe": "a" * 64, "unfrag.exe": "b" * 64}
    assert autoupdate.parse_sums("curto  x.exe") == {}


def test_urls_point_to_the_release_assets():
    assert autoupdate.setup_url("v0.7.0") == \
        "https://github.com/MissionBreak56/Unfrag-Dark-/releases/download/v0.7.0/UnfragSetup.exe"
    assert autoupdate.sums_url("v0.7.0").endswith("/v0.7.0/SHA256SUMS.txt")


def test_download_refuses_other_hosts_and_http():
    with pytest.raises(UpdateError):
        autoupdate.download("http://github.com/x", "x", lambda p: None)
    with pytest.raises(UpdateError):
        autoupdate.download("https://evil.example.com/UnfragSetup.exe", "x", lambda p: None)


# ---- fluxo completo com um GitHub simulado ------------------------------------------------------------------
def test_fetch_verified_happy_path(tmp_path, monkeypatch):
    tag = "v9.9.9"
    sums = ("%s  UnfragSetup.exe\n" % DIGEST).encode()
    routes = {autoupdate.sums_url(tag): (sums, None), autoupdate.setup_url(tag): (GOOD, None)}
    monkeypatch.setattr(autoupdate.urllib.request, "urlopen", fake_urlopen(routes))
    seen = []
    path = autoupdate.fetch_verified(tag, str(tmp_path), seen.append)
    assert open(path, "rb").read() == GOOD and seen and seen[-1] == 1.0
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".part")]


def test_fetch_verified_rejects_tampered_file(tmp_path, monkeypatch):
    tag = "v9.9.9"
    routes = {autoupdate.sums_url(tag): (("%s  UnfragSetup.exe\n" % DIGEST).encode(), None),
              autoupdate.setup_url(tag): (GOOD + b"X", None)}
    monkeypatch.setattr(autoupdate.urllib.request, "urlopen", fake_urlopen(routes))
    with pytest.raises(UpdateError, match="não confere"):
        autoupdate.fetch_verified(tag, str(tmp_path))
    assert not os.path.exists(os.path.join(tmp_path, "UnfragSetup.exe"))   # arquivo ruim é apagado


def test_fetch_verified_when_release_has_no_sum(tmp_path, monkeypatch):
    tag = "v9.9.9"
    routes = {autoupdate.sums_url(tag): (b"", None)}
    monkeypatch.setattr(autoupdate.urllib.request, "urlopen", fake_urlopen(routes))
    with pytest.raises(UpdateError, match="não tem a soma"):
        autoupdate.fetch_verified(tag, str(tmp_path))


def test_redirect_to_unexpected_host_is_refused(tmp_path, monkeypatch):
    tag = "v9.9.9"
    routes = {autoupdate.sums_url(tag): (("%s  UnfragSetup.exe\n" % DIGEST).encode(), None),
              autoupdate.setup_url(tag): (GOOD, "https://evil.example.com/x.exe")}
    monkeypatch.setattr(autoupdate.urllib.request, "urlopen", fake_urlopen(routes))
    with pytest.raises(UpdateError, match="inesperado"):
        autoupdate.fetch_verified(tag, str(tmp_path))


def test_incomplete_download_is_refused(tmp_path, monkeypatch):
    tag = "v9.9.9"
    cut = FakeResp(GOOD[:10], autoupdate.setup_url(tag), {"Content-Length": str(len(GOOD))})
    monkeypatch.setattr(autoupdate.urllib.request, "urlopen", lambda req, timeout=None: cut)
    with pytest.raises(UpdateError, match="incompleto"):
        autoupdate.download(autoupdate.setup_url(tag), str(tmp_path / "s.exe"), lambda p: None)


def test_download_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(autoupdate, "MAX_BYTES", 100)
    monkeypatch.setattr(autoupdate.urllib.request, "urlopen",
                        lambda req, timeout=None: FakeResp(b"x" * 500, req.full_url))
    with pytest.raises(UpdateError, match="grande demais|limite"):
        autoupdate.download(autoupdate.setup_url("v1"), str(tmp_path / "s.exe"), lambda p: None)


# ---- detecção e lançamento ----------------------------------------------------------------------------------
def test_installed_dir_needs_setup_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(autoupdate, "IS_WINDOWS", True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "UnfragDark.exe"))
    assert autoupdate.installed_dir() is None           # portátil: sem uninstall.exe
    (tmp_path / "uninstall.exe").write_bytes(b"x")
    assert autoupdate.installed_dir() == str(tmp_path)


def test_not_installed_when_running_from_python(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert autoupdate.installed_dir() is None


def test_launch_silent_passes_pid_and_flags(monkeypatch):
    calls = []
    monkeypatch.setattr(autoupdate.subprocess, "Popen", lambda args, **kw: calls.append(args))
    autoupdate.launch_silent("C:\\tmp\\UnfragSetup.exe", 4321, launch=True)
    assert calls[0] == ["C:\\tmp\\UnfragSetup.exe", "--silent", "--wait-pid", "4321", "--launch"]


# ---- modo silencioso do instalador ------------------------------------------------------------------------
def test_silent_install_installs_and_reports(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    for f in ("UnfragDark.exe", "unfrag.exe"):
        (src / f).write_bytes(b"MZ")
    monkeypatch.setattr(installer, "LOG_PATH", str(tmp_path / "log.txt"))
    monkeypatch.setattr(installer, "wait_for_exit", lambda pid, timeout=120: True)
    monkeypatch.setattr(installer, "register_uninstall", lambda d, version=None: None)
    monkeypatch.setattr(installer, "create_shortcut", lambda *a, **k: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(installer.os.path, "expanduser", lambda p: str(tmp_path / "home") if p == "~" else p)
    opened = []
    monkeypatch.setattr(installer.subprocess, "Popen", lambda args, **kw: opened.append(args))
    code = installer.silent_install(str(src), 1234, launch=True)
    assert code == 0
    assert os.path.isfile(os.path.join(installer.default_dir(), "UnfragDark.exe"))
    assert "concluída" in open(tmp_path / "log.txt", encoding="utf-8").read()


def test_silent_install_gives_up_if_app_does_not_close(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "LOG_PATH", str(tmp_path / "log.txt"))
    monkeypatch.setattr(installer, "wait_for_exit", lambda pid, timeout=120: False)
    monkeypatch.setattr(installer, "_notify_update_failure", lambda message: None)
    assert installer.silent_install(str(tmp_path), 99, launch=False) == 3
    assert "não fechou" in open(tmp_path / "log.txt", encoding="utf-8").read()


def test_silent_install_reports_missing_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "LOG_PATH", str(tmp_path / "log.txt"))
    monkeypatch.setattr(installer, "wait_for_exit", lambda pid, timeout=120: True)
    monkeypatch.setattr(installer, "_notify_update_failure", lambda message: None)
    assert installer.silent_install(str(tmp_path / "vazio"), 0, launch=False) == 2


def test_wait_for_exit_is_immediate_off_windows():
    assert installer.wait_for_exit(12345) is True


# ---- interface: botão "Atualizar agora" só na instalação pelo setup -----------------------------------------
def _tk_or_skip():
    import tkinter as tk
    try:
        return tk.Tk()
    except tk.TclError:
        pytest.skip("sem display")


def test_update_bar_offers_auto_update_only_when_installed(monkeypatch, tmp_path):
    from unfrag import gui
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(gui.updater, "open_page", lambda u: True)
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: None)
    root = _tk_or_skip()
    try:
        app = gui.App(root, demo=True)
        monkeypatch.setattr(gui.autoupdate, "installed_dir", lambda: None)   # portátil
        app._on_update_result(("newer", "v9.9.9", "https://github.com/x/y/releases/tag/v9.9.9"), True)
        assert "Atualizar agora" not in _labels(app.update_bar)
        monkeypatch.setattr(gui.autoupdate, "installed_dir", lambda: "C:\\x")  # instalado pelo setup
        app._on_update_result(("newer", "v9.9.9", "https://github.com/x/y/releases/tag/v9.9.9"), True)
        assert "Atualizar agora" in _labels(app.update_bar)
    finally:
        root.destroy()


def test_auto_update_error_shows_message_and_unlocks(monkeypatch, tmp_path):
    from unfrag import gui
    monkeypatch.setenv("APPDATA", str(tmp_path))
    shown = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda t, m, **k: shown.append(m))
    root = _tk_or_skip()
    try:
        app = gui.App(root, demo=True)
        app._update_busy = True
        assert app._handle_update_msg(("update_error", "não confere")) is True
        assert app._update_busy is False and "não confere" in shown[0]
    finally:
        root.destroy()


def test_auto_update_ready_launches_installer_and_quits(monkeypatch, tmp_path):
    from unfrag import gui
    monkeypatch.setenv("APPDATA", str(tmp_path))
    launched = []
    monkeypatch.setattr(gui.autoupdate, "launch_silent", lambda path, pid, launch=True: launched.append((path, pid)))
    root = _tk_or_skip()
    try:
        app = gui.App(root, demo=True)
        quits = []
        monkeypatch.setattr(app, "quit_app", lambda: quits.append(1))
        app._handle_update_msg(("update_ready", "C:\\tmp\\UnfragSetup.exe"))
        assert launched == [("C:\\tmp\\UnfragSetup.exe", os.getpid())] and quits == [1]
    finally:
        root.destroy()


def _labels(widget):
    """Textos da barra: rótulos e botões em pílula (PillButton guarda o texto em _text)."""
    out = []
    for c in widget.winfo_children():
        if c.winfo_class() == "Label":
            out.append(c.cget("text"))
        if getattr(c, "_text", None):
            out.append(c._text)
        out.extend(_labels(c))
    return out



def test_wait_for_exit_does_not_treat_wait_failure_as_success(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    class Api:
        def __init__(self, result=None):
            self.result = result
            self.calls = []
        def __call__(self, *args):
            self.calls.append(args)
            return self.result

    open_process = Api(123)
    wait = Api(0xFFFFFFFF)  # WAIT_FAILED
    close = Api(1)
    get_error = Api(5)
    kernel = SimpleNamespace(OpenProcess=open_process, WaitForSingleObject=wait,
                             CloseHandle=close, GetLastError=get_error)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(installer, "IS_WINDOWS", True)
    assert installer.wait_for_exit(4321, timeout=1) is False
    assert close.calls == [(123,)]


def test_wait_for_exit_recognizes_process_already_gone(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    class Api:
        def __init__(self, result=None):
            self.result = result
        def __call__(self, *args):
            return self.result

    kernel = SimpleNamespace(OpenProcess=Api(None), WaitForSingleObject=Api(0),
                             CloseHandle=Api(1), GetLastError=Api(87))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(installer, "IS_WINDOWS", True)
    assert installer.wait_for_exit(4321) is True


def test_manual_update_check_does_not_open_github(monkeypatch, tmp_path):
    from unfrag import gui
    monkeypatch.setenv("APPDATA", str(tmp_path))
    opened = []
    monkeypatch.setattr(gui.updater, "open_page", lambda url: opened.append(url) or True)
    root = _tk_or_skip()
    try:
        app = gui.App(root, demo=True)
        app._on_update_result(("newer", "v9.9.9",
                               "https://github.com/x/y/releases/tag/v9.9.9"), True)
        assert opened == []
        assert "Use o botão Baixar" in app.v_update_msg.get()
        app._on_update_result(("current", "v0.8.2", None), True)
        assert opened == []
        assert "versão mais recente" in app.v_update_msg.get()
    finally:
        root.destroy()
