"""Instalador do Unfrag Dark (Windows): instala por usuário, sem UAC, com a paleta e os cantos
arredondados do próprio app.

O mesmo executável serve de instalador e de desinstalador: a cópia instalada vira `uninstall.exe`
e, com `--uninstall`, abre a tela de desinstalação.

Instala em %LOCALAPPDATA%\\Programs\\Unfrag Dark, cria atalho no Menu Iniciar (e opcionalmente na
Área de Trabalho) e registra o programa em "Aplicativos instalados" (sem administrador: HKCU).
As configurações do usuário (%APPDATA%\\unfrag-dark) são mantidas ao desinstalar, a menos que o usuário
marque a opção de apagá-las.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from typing import Callable, List, Optional, Tuple

from . import __version__, protected, palette, scheduler
from .system import NO_WINDOW
from .widgets import rounded_points

APP_NAME = "Unfrag Dark"
EXE_GUI = "UnfragDark.exe"
EXE_CLI = "unfrag.exe"
EXE_UNINSTALL = "uninstall.exe"
PAYLOAD = (EXE_GUI, EXE_CLI)
IS_WINDOWS = sys.platform == "win32"
KEY_COLOR = "#ff00ff"  # cor "transparente" dos cantos (Windows) — nunca aparece num cartão
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\UnfragDark"


# --- caminhos ----------------------------------------------------------------------------------

def default_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(base, "Programs", APP_NAME)


def start_menu_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    return os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs", APP_NAME)


def desktop_dir() -> str:
    return os.path.join(os.path.expanduser("~"), "Desktop")


def settings_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "unfrag-dark")


def payload_dir() -> str:
    """Onde estão os .exe a instalar: dentro do próprio instalador (PyInstaller) ou a pasta dist/."""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "dist")


def find_payload(src: Optional[str] = None) -> Optional[str]:
    """Pasta com UnfragDark.exe e unfrag.exe, ou None se algum estiver faltando."""
    src = src or payload_dir()
    return src if all(os.path.isfile(p) for p in payload_files(src).values()) else None


def payload_files(src: str) -> dict:
    """Nome instalado -> arquivo de origem. A interface vem da pasta `app/` (abre sem descompactar)."""
    files = {name: os.path.join(src, name) for name in PAYLOAD}
    folder_gui = os.path.join(src, "app", EXE_GUI)
    if os.path.isfile(folder_gui):
        files[EXE_GUI] = folder_gui
    return files


def install_runtime(src: str, dest: str) -> Optional[str]:
    """Copia a pasta `runtime-<versão>` usada pela interface. Cada versão tem a sua, então a anterior fica
    intacta até o .exe novo entrar: se algo falhar, o programa antigo continua abrindo."""
    app = os.path.join(src, "app")
    if not os.path.isdir(app):
        return None
    names = [n for n in os.listdir(app) if n.startswith("runtime-") and os.path.isdir(os.path.join(app, n))]
    if len(names) != 1:
        raise RuntimeError("pacote inválido: pasta runtime ausente")
    os.makedirs(dest, exist_ok=True)
    target = os.path.join(dest, names[0])
    staging = tempfile.mkdtemp(prefix=".runtime-", dir=dest)
    try:
        shutil.copytree(os.path.join(app, names[0]), staging, dirs_exist_ok=True)
        if os.path.isdir(target):  # reinstalação da mesma versão
            old = staging + ".old"
            os.replace(target, old)
            try:
                os.replace(staging, target)
            except OSError:
                os.replace(old, target)
                raise
            shutil.rmtree(old, ignore_errors=True)
        else:
            os.replace(staging, target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return names[0]


def prune_runtimes(dest: str, keep: Optional[str]) -> None:
    if not keep:
        return
    for name in os.listdir(dest):
        if name.startswith("runtime-") and name != keep:
            shutil.rmtree(os.path.join(dest, name), ignore_errors=True)


# --- ações (testáveis: recebem os caminhos, não tocam no registro sem Windows) -------------------

def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _rollback_transaction(dest: str, transaction: str, entries: List[dict]) -> None:
    """Restaura o estado anterior; mantém o backup se alguma restauração falhar."""
    backup_dir = os.path.join(transaction, "backup")
    for entry in reversed(entries):
        target = os.path.join(dest, entry["name"])
        backup = os.path.join(backup_dir, entry["name"])
        if entry["existed"]:
            if not os.path.isfile(backup):
                raise RuntimeError("backup ausente para %s" % entry["name"])
            restore = target + ".restore"
            shutil.copy2(backup, restore)
            os.replace(restore, target)
        else:
            try:
                os.remove(target)
            except FileNotFoundError:
                pass


def recover_pending_updates(dest: str, log: Callable[[str], None] = lambda text: None) -> None:
    """Recupera transações interrompidas antes de iniciar outra instalação."""
    if not os.path.isdir(dest):
        return
    for name in sorted(os.listdir(dest)):
        if not name.startswith(".unfrag-update-"):
            continue
        transaction = os.path.join(dest, name)
        if not os.path.isdir(transaction):
            continue
        journal = os.path.join(transaction, "journal.json")
        committed = os.path.join(transaction, "COMMITTED")
        if os.path.isfile(committed):
            shutil.rmtree(transaction, ignore_errors=True)
            continue
        if not os.path.isfile(journal):
            # A interrupção ocorreu durante a preparação, antes de tocar nos executáveis.
            shutil.rmtree(transaction, ignore_errors=True)
            continue
        with open(journal, "r", encoding="utf-8") as stream:
            entries = json.load(stream)
        allowed = set(PAYLOAD + (EXE_UNINSTALL,))
        if not isinstance(entries, list) or any(
                not isinstance(entry, dict)
                or entry.get("name") not in allowed
                or not isinstance(entry.get("existed"), bool)
                for entry in entries):
            raise RuntimeError("journal de atualização inválido: %s" % name)
        log("Recuperando atualização interrompida: %s" % name)
        _rollback_transaction(dest, transaction, entries)
        shutil.rmtree(transaction)
        log("Versão anterior restaurada.")


def _transactional_copy(files: dict, dest: str) -> List[str]:
    """Prepara, verifica, faz backup e substitui um conjunto de arquivos com rollback."""
    os.makedirs(dest, exist_ok=True)
    recover_pending_updates(dest)
    transaction = tempfile.mkdtemp(prefix=".unfrag-update-", dir=dest)
    stage_dir = os.path.join(transaction, "stage")
    backup_dir = os.path.join(transaction, "backup")
    os.makedirs(stage_dir)
    os.makedirs(backup_dir)
    entries = []
    try:
        # Nenhum arquivo instalado é tocado durante a preparação e validação.
        for name, source in files.items():
            if os.path.basename(name) != name or not os.path.isfile(source):
                raise RuntimeError("arquivo de atualização inválido: %s" % name)
            staged = os.path.join(stage_dir, name)
            shutil.copy2(source, staged)
            if os.path.getsize(staged) != os.path.getsize(source) or _sha256(staged) != _sha256(source):
                raise RuntimeError("verificação do arquivo preparado falhou: %s" % name)
            target = os.path.join(dest, name)
            existed = os.path.isfile(target)
            entries.append({"name": name, "existed": existed})
            if existed:
                shutil.copy2(target, os.path.join(backup_dir, name))

        journal_tmp = os.path.join(transaction, "journal.tmp")
        with open(journal_tmp, "w", encoding="utf-8") as stream:
            json.dump(entries, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(journal_tmp, os.path.join(transaction, "journal.json"))

        try:
            for entry in entries:
                name = entry["name"]
                os.replace(os.path.join(stage_dir, name), os.path.join(dest, name))
            marker_tmp = os.path.join(transaction, "COMMITTED.tmp")
            with open(marker_tmp, "w", encoding="ascii") as stream:
                stream.write("ok\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(marker_tmp, os.path.join(transaction, "COMMITTED"))
        except Exception:
            _rollback_transaction(dest, transaction, entries)
            shutil.rmtree(transaction, ignore_errors=True)
            raise
        return [os.path.join(dest, name) for name in files]
    finally:
        # Se o processo for encerrado abruptamente, o journal e os backups ficam para
        # recover_pending_updates() restaurar na próxima execução do instalador.
        if os.path.isfile(os.path.join(transaction, "COMMITTED")):
            shutil.rmtree(transaction, ignore_errors=True)
        elif not os.path.isfile(os.path.join(transaction, "journal.json")):
            shutil.rmtree(transaction, ignore_errors=True)


def copy_payload(src: str, dest: str) -> List[str]:
    """Instala o conjunto GUI/CLI como uma transação; falhas restauram os arquivos anteriores."""
    runtime = install_runtime(src, dest)
    written = _transactional_copy(payload_files(src), dest)
    prune_runtimes(dest, runtime)
    return written


def install_uninstaller(dest: str, own_exe: Optional[str] = None) -> str:
    """Copia este instalador para `dest\\uninstall.exe` (ele se desinstala com --uninstall)."""
    own = own_exe or sys.executable
    target = os.path.join(dest, EXE_UNINSTALL)
    if os.path.abspath(own) != os.path.abspath(target):
        _transactional_copy({EXE_UNINSTALL: own}, dest)
    return target


def shortcut_script(link: str, target: str, workdir: str, description: str,
                   arguments: str = "") -> str:
    """Comando PowerShell que cria um atalho .lnk, incluindo argumentos opcionais."""
    def q(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"
    return ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut(%s);"
            "$s.TargetPath=%s;$s.WorkingDirectory=%s;$s.Description=%s;"
            "$s.Arguments=%s;$s.Save()"
            % (q(link), q(target), q(workdir), q(description), q(arguments)))


def create_shortcut(link: str, target: str, workdir: str, description: str,
                    arguments: str = "") -> None:
    os.makedirs(os.path.dirname(link), exist_ok=True)
    if not IS_WINDOWS:  # fora do Windows só registra o caminho, para os testes
        with open(link, "w", encoding="utf-8") as fh:
            fh.write(target)
        return
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    shortcut_script(link, target, workdir, description, arguments)],
                   check=True, capture_output=True, creationflags=NO_WINDOW, timeout=60)


def register_uninstall(dest: str, version: str = __version__) -> None:
    """Entrada em "Aplicativos instalados" do usuário (HKCU, sem administrador)."""
    if not IS_WINDOWS:
        return
    import winreg  # type: ignore[import-not-found]
    uninst = os.path.join(dest, EXE_UNINSTALL)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY, 0, winreg.KEY_SET_VALUE) as k:
        for name, value in (("DisplayName", APP_NAME), ("DisplayVersion", version), ("Publisher", "MissionBreak56"),
                            ("InstallLocation", dest), ("DisplayIcon", os.path.join(dest, EXE_GUI)),
                            ("UninstallString", '"%s" --uninstall' % uninst), ("NoModify", 1), ("NoRepair", 1)):
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ if isinstance(value, str) else winreg.REG_DWORD, value)


def unregister_uninstall() -> None:
    if not IS_WINDOWS:
        return
    import winreg  # type: ignore[import-not-found]
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        pass


def remove_tree(path: str, keep: Optional[str] = None) -> None:
    """Apaga `path` por inteiro (menos `keep`, se algo dentro dele deve ficar)."""
    if not os.path.isdir(path):
        return
    for name in os.listdir(path):
        full = os.path.join(path, name)
        if keep and os.path.abspath(full) == os.path.abspath(keep):
            continue
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full, ignore_errors=True)
        else:
            try:
                os.remove(full)
            except OSError:
                pass
    try:
        os.rmdir(path)
    except OSError:
        pass  # ainda tem algo (ex.: o próprio uninstall.exe em uso): é apagado no fim



def schedule_deferred_removal(path: str) -> None:
    """Agenda a remoção da pasta após o Windows liberar executáveis em uso."""
    if not IS_WINDOWS or not os.path.isdir(path):
        return
    # O .cmd fica fora da pasta instalada para que possa apagar a si próprio.
    script = os.path.join(tempfile.gettempdir(), "unfrag-remove-%d.cmd" % os.getpid())
    quoted_path = os.path.abspath(path).replace('"', '""')
    content = (
        "@echo off\r\n"
        "for /L %%i in (1,1,60) do (\r\n"
        "  rmdir /s /q \"" + quoted_path + "\"\r\n"
        "  if not exist \"" + quoted_path + "\" goto done\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        ")\r\n"
        ":done\r\n"
        "del /f /q \"%~f0\" >nul 2>&1\r\n"
    )
    with open(script, "w", encoding="utf-8", newline="") as fh:
        fh.write(content)
    flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
             | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    try:
        subprocess.Popen(["cmd.exe", "/d", "/c", script], cwd=tempfile.gettempdir(),
                         creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except Exception:
        try:
            os.remove(script)
        except OSError:
            pass
        raise


def install(dest: str, src: str, desktop: bool, log: Callable[[str], None]) -> None:
    log("Copiando e verificando os programas…")
    runtime = install_runtime(src, dest)
    sources = payload_files(src)
    own = sys.executable
    uninstall_target = os.path.join(dest, EXE_UNINSTALL)
    if os.path.abspath(own) != os.path.abspath(uninstall_target):
        sources[EXE_UNINSTALL] = own
    _transactional_copy(sources, dest)
    prune_runtimes(dest, runtime)
    log("Executáveis instalados com backup transacional.")
    gui = os.path.join(dest, EXE_GUI)
    log("Criando atalho no Menu Iniciar…")
    create_shortcut(os.path.join(start_menu_dir(), APP_NAME + ".lnk"), gui, dest, "Desfragmentador NTFS")
    create_shortcut(os.path.join(start_menu_dir(), "Desinstalar " + APP_NAME + ".lnk"),
                    os.path.join(dest, EXE_UNINSTALL), dest, "Desinstalar o Unfrag Dark",
                    arguments="--uninstall")
    if desktop:
        log("Criando atalho na Área de Trabalho…")
        create_shortcut(os.path.join(desktop_dir(), APP_NAME + ".lnk"), gui, dest, "Desfragmentador NTFS")
    log("Registrando o programa…")
    register_uninstall(dest)


def uninstall(dest: str, delete_settings: bool, log: Callable[[str], None]) -> None:
    if IS_WINDOWS:  # cópia usada pelas tarefas; só sai se houver permissão de administrador
        try:
            shutil.rmtree(protected.root_dir(), ignore_errors=True)
        except OSError:
            pass
    log("Removendo tarefas agendadas do Unfrag Dark…")
    try:
        removed = scheduler.delete_managed_tasks()
        log("Tarefas agendadas removidas: %d" % len(removed))
    except Exception as exc:
        # A desinstalação dos arquivos continua; a falha fica explícita para limpeza manual.
        log("Aviso: não foi possível remover todas as tarefas agendadas: %s" % exc)
    log("Removendo atalhos…")
    for link in (os.path.join(start_menu_dir(), APP_NAME + ".lnk"),
                 os.path.join(start_menu_dir(), "Desinstalar " + APP_NAME + ".lnk"),
                 os.path.join(desktop_dir(), APP_NAME + ".lnk")):
        try:
            os.remove(link)
        except OSError:
            pass
    shutil.rmtree(start_menu_dir(), ignore_errors=True)
    log("Removendo o registro…")
    unregister_uninstall()
    log("Apagando os arquivos do programa…")
    remove_tree(dest)
    if IS_WINDOWS and os.path.isdir(dest):
        log("Há arquivos em uso; agendando a remoção após o encerramento do desinstalador…")
        schedule_deferred_removal(dest)
    if delete_settings:
        log("Apagando as configurações…")
        shutil.rmtree(settings_dir(), ignore_errors=True)


# --- janela (cores da paleta, cartão arredondado, sem barra de título) -----------------------------

class InstallerWindow:
    W, H, R = 540, 390, 18  # tamanho e raio dos cantos do cartão

    def __init__(self, root: tk.Tk, uninstall_mode: bool, src: Optional[str]):
        self.root = root
        self.uninstall_mode = uninstall_mode
        self.src = find_payload(src)
        self.dest = default_dir()
        base = dict(palette.DEFAULT_BASE)  # mesma paleta padrão do app
        self.c = palette.full(base)
        self.c_glow = self.c["glow"]
        self.desktop = tk.BooleanVar(value=True)
        self.delete_settings = tk.BooleanVar(value=False)
        self._drag = (0, 0)
        self.body: Optional[tk.Frame] = None
        self._q: queue.Queue = queue.Queue()
        self._start_poll()  # consome a fila das threads de trabalho
        self._build_shell()
        self.show_uninstall() if uninstall_mode else self.show_welcome()

    # --- moldura: canvas com o cartão arredondado e barra de título própria -----------------------
    def _build_shell(self) -> None:
        root = self.root
        root.title(APP_NAME)
        root.overrideredirect(True)
        root.configure(bg=KEY_COLOR)
        try:  # Windows: a cor-chave deixa os cantos fora do cartão transparentes
            root.attributes("-transparentcolor", KEY_COLOR)
        except tk.TclError:
            pass
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry("%dx%d+%d+%d" % (self.W, self.H, (sw - self.W) // 2, (sh - self.H) // 3))
        self.canvas = tk.Canvas(root, width=self.W, height=self.H, bg=KEY_COLOR, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        r, w, h = self.R, self.W, self.H
        self.canvas.create_polygon(rounded_points(1, 1, w - 2, h - 2, r), smooth=True, fill=self.c["panel"],
                                   outline=self.c_glow, width=3)
        self.canvas.create_polygon(rounded_points(3, 3, w - 4, h - 4, r - 1), smooth=True, fill=self.c["panel"],
                                   outline=self.c["edge"], width=1)
        self.canvas.create_text(28, 30, text=APP_NAME, anchor="w", fill=self.c["fg"],
                                font=("Segoe UI Semibold", 15))
        self.canvas.create_text(28 + 132, 32, text=("Desinstalação" if self.uninstall_mode else "Instalação"),
                                anchor="w", fill=self.c["accent"], font=("Segoe UI", 10))
        close = self.canvas.create_text(w - 26, 28, text="✕", fill=self.c["muted"], font=("Segoe UI", 12))
        self.canvas.tag_bind(close, "<Button-1>", lambda e: root.destroy())
        self.canvas.tag_bind(close, "<Enter>", lambda e: self.canvas.itemconfigure(close, fill=self.c["bad"]))
        self.canvas.tag_bind(close, "<Leave>", lambda e: self.canvas.itemconfigure(close, fill=self.c["muted"]))
        for ev, fn in (("<ButtonPress-1>", self._drag_start), ("<B1-Motion>", self._drag_move)):
            self.canvas.bind(ev, fn)
        self.body = tk.Frame(self.canvas, bg=self.c["panel"])
        self.canvas.create_window(28, 66, window=self.body, anchor="nw", width=w - 56, height=h - 96)

    def _drag_start(self, e) -> None:
        self._drag = (e.x, e.y)

    def _drag_move(self, e) -> None:
        x = self.root.winfo_x() + e.x - self._drag[0]
        y = self.root.winfo_y() + e.y - self._drag[1]
        self.root.geometry("+%d+%d" % (x, y))

    def _clear(self) -> None:
        for w in self.body.winfo_children():
            w.destroy()

    def _button(self, parent, text: str, cmd, primary: bool = False) -> tk.Canvas:
        bg = self.c["accent2"] if primary else self.c["panel2"]
        fg = "#ffffff" if primary else self.c["fg"]
        btn = tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg, activebackground=self.c["accent"],
                        activeforeground="#ffffff", relief="flat", bd=0, padx=22, pady=7,
                        font=("Segoe UI Semibold", 10), cursor="hand2", highlightthickness=0)
        return btn

    def _text(self, text: str, muted: bool = False, pady=(0, 8), font=("Segoe UI", 10)) -> None:
        tk.Label(self.body, text=text, bg=self.c["panel"], fg=self.c["muted"] if muted else self.c["fg"],
                 font=font, justify="left", wraplength=self.W - 80, anchor="w").pack(fill="x", pady=pady)

    # --- páginas ----------------------------------------------------------------------------------
    def show_welcome(self) -> None:
        self._clear()
        if not self.src:
            self._text("Arquivos do programa não encontrados.", pady=(20, 8))
            self._text("Este instalador precisa de UnfragDark.exe e unfrag.exe ao lado dele. "
                       "Baixe a versão completa na página de releases.", muted=True)
            self._button(self.body, "Fechar", self.root.destroy).pack(side="bottom", anchor="e")
            return
        self._text("Desfragmentador NTFS com interface escura e cores personalizáveis. Ele é instalado "
                   "só para o seu usuário e não precisa de senha de administrador para instalar. "
                   "Ao abrir o programa, o Windows pede o modo Administrador, necessário para desfragmentar.",
                   muted=True, pady=(0, 14))
        self._text("Pasta de instalação", pady=(0, 2), font=("Segoe UI Semibold", 10))
        self._text(self.dest, muted=True, pady=(0, 14))
        chk = tk.Checkbutton(self.body, text="Criar atalho na Área de Trabalho", variable=self.desktop,
                             bg=self.c["panel"], fg=self.c["fg"], selectcolor=self.c["panel2"],
                             activebackground=self.c["panel"], activeforeground=self.c["fg"], bd=0,
                             highlightthickness=0, font=("Segoe UI", 10))
        chk.pack(anchor="w")
        foot = tk.Frame(self.body, bg=self.c["panel"])
        foot.pack(side="bottom", fill="x", pady=(16, 0))
        self._button(foot, "Cancelar", self.root.destroy).pack(side="right", padx=(8, 0))
        self._button(foot, "Instalar", self.start_install, primary=True).pack(side="right")

    def show_progress(self, title: str) -> tk.StringVar:
        self._clear()
        self._text(title, pady=(10, 10), font=("Segoe UI Semibold", 12))
        self.v_step = tk.StringVar(value="Preparando…")
        tk.Label(self.body, textvariable=self.v_step, bg=self.c["panel"], fg=self.c["muted"],
                 font=("Segoe UI", 10), anchor="w").pack(fill="x", pady=(0, 12))
        bar = tk.Canvas(self.body, height=8, bg=self.c["panel2"], highlightthickness=0, bd=0)
        bar.pack(fill="x")
        self._bar = bar
        self._bar_fill = bar.create_rectangle(0, 0, 0, 8, fill=self.c["accent"], width=0)
        bar.bind("<Configure>", lambda e: self._bar_draw(getattr(self, "_bar_pct", 0.0)))
        return self.v_step

    def _bar_draw(self, pct: float) -> None:
        self._bar_pct = pct
        self._bar.coords(self._bar_fill, 0, 0, self._bar.winfo_width() * pct, 8)

    def _post(self, *msg) -> None:
        """Chamado pela thread de trabalho: só põe na fila. A janela trata na própria thread (Tk não é seguro
        entre threads)."""
        self._q.put(msg)

    def _poll(self) -> None:
        try:
            while True:
                msg = self._q.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    self._progress(msg[1], msg[2])
                elif kind == "install_done":
                    self.show_done(msg[1])
                elif kind == "uninstall_done":
                    self._uninstall_done(msg[1])
        except queue.Empty:
            pass
        try:
            self.root.after(60, self._poll)
        except tk.TclError:
            pass  # a janela foi fechada

    def start_install(self) -> None:
        self.show_progress("Instalando o Unfrag Dark")
        desktop = self.desktop.get()
        steps = 5 if desktop else 4
        done = [0]

        def step(text: str) -> None:
            done[0] += 1
            self._post("progress", text, done[0] / steps)

        def work() -> None:
            try:
                install(self.dest, self.src, desktop, step)
                self._post("install_done", None)
            except Exception as exc:  # erro vai para a tela, nunca some em silêncio
                self._post("install_done", str(exc))

        threading.Thread(target=work, daemon=True).start()

    def _start_poll(self) -> bool:
        self.root.after(60, self._poll)
        return True

    def _progress(self, text: str, pct: float) -> None:
        self.v_step.set(text)
        self._bar_draw(min(1.0, pct))

    def show_done(self, error: Optional[str]) -> None:
        self._clear()
        if error:
            self._text("Não foi possível concluir a instalação", font=("Segoe UI Semibold", 12), pady=(10, 8))
            self._text(error, muted=True)
            self._button(self.body, "Fechar", self.root.destroy).pack(side="bottom", anchor="e")
            return
        self._text("Instalação concluída", font=("Segoe UI Semibold", 13), pady=(10, 8))
        self._text("O Unfrag Dark está em %s. Os atalhos estão no Menu Iniciar%s." %
                   (self.dest, " e na Área de Trabalho" if self.desktop.get() else ""), muted=True, pady=(0, 14))
        foot = tk.Frame(self.body, bg=self.c["panel"])
        foot.pack(side="bottom", fill="x")
        self._button(foot, "Concluir", self.root.destroy).pack(side="right", padx=(8, 0))
        self._button(foot, "Abrir o Unfrag Dark", self._open_and_close, primary=True).pack(side="right")

    def _open_and_close(self) -> None:
        try:
            os.startfile(os.path.join(self.dest, EXE_GUI))  # type: ignore[attr-defined]
        except (OSError, AttributeError):
            pass
        self.root.destroy()

    def show_uninstall(self) -> None:
        self._clear()
        self._text("Remover o Unfrag Dark deste computador?", font=("Segoe UI Semibold", 12), pady=(10, 8))
        self._text("Os programas, os atalhos e o registro do Windows serão removidos. Tarefas agendadas "
                   "criadas pelo programa continuam no Agendador de Tarefas: remova-as lá, se quiser.",
                   muted=True, pady=(0, 12))
        tk.Checkbutton(self.body, text="Apagar também as configurações e o histórico do usuário",
                       variable=self.delete_settings, bg=self.c["panel"], fg=self.c["fg"],
                       selectcolor=self.c["panel2"], activebackground=self.c["panel"],
                       activeforeground=self.c["fg"], bd=0, highlightthickness=0,
                       font=("Segoe UI", 10)).pack(anchor="w")
        foot = tk.Frame(self.body, bg=self.c["panel"])
        foot.pack(side="bottom", fill="x", pady=(16, 0))
        self._button(foot, "Cancelar", self.root.destroy).pack(side="right", padx=(8, 0))
        self._button(foot, "Desinstalar", self.start_uninstall, primary=True).pack(side="right")

    def start_uninstall(self) -> None:
        self.show_progress("Desinstalando o Unfrag Dark")
        delete = self.delete_settings.get()
        dest = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else self.dest

        def work() -> None:
            try:
                uninstall(dest, delete, lambda t: self._post("progress", t, 0.5))
                self._post("uninstall_done", None)
            except Exception as exc:
                self._post("uninstall_done", str(exc))

        threading.Thread(target=work, daemon=True).start()

    def _uninstall_done(self, error: Optional[str]) -> None:
        self._clear()
        if error:
            self._text("Não foi possível remover tudo", font=("Segoe UI Semibold", 12), pady=(10, 8))
            self._text(error, muted=True)
        else:
            self._text("Unfrag Dark removido", font=("Segoe UI Semibold", 13), pady=(10, 8))
            self._text("Os arquivos do programa foram apagados. O desinstalador termina de se remover agora.",
                       muted=True)
        self._button(self.body, "Concluir", self.root.destroy).pack(side="bottom", anchor="e")
        if not error:  # o próprio uninstall.exe não consegue se apagar enquanto roda: fica para depois
            self.root.after(1500, self.root.destroy)


LOG_PATH = os.path.join(os.environ.get("TEMP") or os.path.expanduser("~"), "unfrag-setup.log")


def wait_for_exit(pid: int, timeout: float = 120.0) -> bool:
    """Espera o processo terminar. Em caso de dúvida/falha, não instala sobre arquivos em uso."""
    if not IS_WINDOWS or pid <= 0:
        return True
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetLastError.argtypes = ()
    k32.GetLastError.restype = wintypes.DWORD
    k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    k32.CloseHandle.restype = wintypes.BOOL

    handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        # ERROR_INVALID_PARAMETER significa que o PID já não existe. Outros erros
        # (por exemplo ACCESS_DENIED) não provam que o processo terminou.
        return k32.GetLastError() == 87
    try:
        result = k32.WaitForSingleObject(handle, max(0, int(timeout * 1000)))
        return result == 0  # WAIT_OBJECT_0; TIMEOUT e WAIT_FAILED são falhas seguras
    finally:
        k32.CloseHandle(handle)


def _notify_update_failure(message: str) -> None:
    """Mostra uma falha mesmo depois que a interface principal já foi encerrada."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, message, APP_NAME + " - falha na atualização", 0x10 | 0x1000)
    except Exception:
        pass


def silent_install(src: str, wait_pid: int, launch: bool, dest: Optional[str] = None) -> int:
    """Atualização silenciosa (chamada pelo próprio programa): sem janela, mantém os atalhos que já existem
    e reabre o programa no fim. Tudo é anotado em LOG_PATH para diagnóstico."""
    def log(text: str) -> None:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
        except OSError:
            pass

    dest = dest or default_dir()
    log("atualização: aguardando o programa fechar (pid %d)" % wait_pid)
    if not wait_for_exit(wait_pid):
        message = ("O programa não fechou ou o Windows não confirmou seu encerramento. "
                   "A atualização foi cancelada para evitar corromper os arquivos.\n\n"
                   "Feche o programa e tente novamente. Log: %s" % LOG_PATH)
        log(message.replace("\n", " "))
        _notify_update_failure(message)
        return 3
    try:
        recover_pending_updates(dest, log)
    except Exception as exc:
        message = ("Não foi possível recuperar a atualização interrompida: %s\n\n"
                   "Os backups foram preservados em %s. Consulte o log: %s" % (exc, dest, LOG_PATH))
        log(message.replace("\n", " "))
        _notify_update_failure(message)
        return 5
    if find_payload(src) is None:
        message = "Os arquivos necessários para atualizar não foram encontrados. Log: %s" % LOG_PATH
        log(message)
        _notify_update_failure(message)
        return 2
    desktop = os.path.isfile(os.path.join(desktop_dir(), APP_NAME + ".lnk"))
    try:
        install(dest, src, desktop, log)
    except Exception as exc:
        message = "A instalação da atualização falhou: %s\n\nConsulte o log: %s" % (exc, LOG_PATH)
        log(message.replace("\n", " "))
        _notify_update_failure(message)
        return 1
    log("atualização concluída em %s" % dest)
    if launch:
        executable = os.path.join(dest, EXE_GUI)
        try:
            if IS_WINDOWS:
                os.startfile(executable)  # type: ignore[attr-defined]
            else:
                subprocess.Popen([executable], cwd=dest)
            log("programa reaberto com sucesso")
        except Exception as first_error:
            log("abertura inicial falhou: %s; tentando método alternativo" % first_error)
            try:
                flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                         | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
                subprocess.Popen([executable], cwd=dest, creationflags=flags, close_fds=True)
                log("programa reaberto pelo método alternativo")
            except Exception as second_error:
                message = ("A atualização foi instalada, mas o Unfrag Dark não pôde ser reaberto. "
                           "Abra manualmente este arquivo:\n%s\n\nDetalhes: %s\n%s\n\nLog: %s"
                           % (executable, first_error, second_error, LOG_PATH))
                log(message.replace("\n", " "))
                _notify_update_failure(message)
                return 4
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    uninstall_mode = "--uninstall" in argv or "-u" in argv

    def value(flag: str) -> Optional[str]:
        if flag in argv:
            i = argv.index(flag)
            return argv[i + 1] if i + 1 < len(argv) else None
        return None

    src = value("--src")
    if "--silent" in argv:
        pid = int(value("--wait-pid") or 0)
        return silent_install(src or payload_dir(), pid, "--launch" in argv)
    root = tk.Tk()
    InstallerWindow(root, uninstall_mode, src)
    root.mainloop()
    return 0
