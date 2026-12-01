"""Atualização automática (Windows, versão instalada pelo UnfragSetup.exe).

Fluxo: baixa o `UnfragSetup.exe` da release, confere o SHA-256 com o `SHA256SUMS.txt` da mesma release e
abre o instalador em modo silencioso. Ele espera este programa fechar, instala por cima e reabre o app.

Limites honestos: a verificação protege contra download corrompido ou cortado e contra troca do arquivo
sem trocar também a lista de somas. Ela NÃO substitui assinatura de código; quem controla a release
controla as duas coisas. Versões portáteis (.exe solto) não se atualizam sozinhas: usam o botão Baixar.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional

from . import updater
from .system import NO_WINDOW

SETUP_NAME = "UnfragSetup.exe"
SUMS_NAME = "SHA256SUMS.txt"
MAX_BYTES = 200 * 1024 * 1024
ALLOWED_HOSTS = ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")
IS_WINDOWS = sys.platform == "win32"


class UpdateError(Exception):
    """Falha que deve ser mostrada ao usuário (a mensagem já vem em português)."""


def installed_dir() -> Optional[str]:
    """Pasta da instalação pelo UnfragSetup.exe, ou None (versão portátil ou rodando pelo Python)."""
    if not getattr(sys, "frozen", False) or not IS_WINDOWS:
        return None
    here = os.path.dirname(os.path.abspath(sys.executable))
    return here if os.path.isfile(os.path.join(here, "uninstall.exe")) else None


def setup_url(tag: str) -> str:
    return "https://github.com/%s/releases/download/%s/%s" % (updater.REPO, tag, SETUP_NAME)


def sums_url(tag: str) -> str:
    return "https://github.com/%s/releases/download/%s/%s" % (updater.REPO, tag, SUMS_NAME)


def _https_ok(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    return p.scheme == "https" and p.hostname in ALLOWED_HOSTS


def parse_sums(text: str) -> Dict[str, str]:
    """Lê linhas no formato do sha256sum: '<hash>  <arquivo>' (ou '<hash> *<arquivo>')."""
    out: Dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].lower(), parts[1].lstrip("*").strip()
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            out[os.path.basename(name)] = digest
    return out


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, dest: str, progress: Callable[[float], None], timeout: float = 30.0) -> None:
    """Baixa `url` para `dest` (com arquivo temporário). Só HTTPS e só dos hosts do GitHub."""
    if not _https_ok(url):
        raise UpdateError("endereço de download recusado (não é do GitHub)")
    req = urllib.request.Request(url, headers={"User-Agent": "UnfragDark-updater"})
    part = dest + ".part"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (host verificado acima)
            if not _https_ok(resp.geturl()):  # redirecionamento para outro host: recusa
                raise UpdateError("o GitHub redirecionou para um endereço inesperado")
            total = int(resp.headers.get("Content-Length") or 0)
            if total and total > MAX_BYTES:
                raise UpdateError("o instalador é grande demais (%d MB)" % (total // (1 << 20)))
            got = 0
            with open(part, "wb") as fh:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > MAX_BYTES:
                        raise UpdateError("download maior que o limite de segurança")
                    fh.write(chunk)
                    if total:
                        progress(got / total)
        if total and got != total:
            raise UpdateError("download incompleto (%d de %d bytes)" % (got, total))
        os.replace(part, dest)
    except UpdateError:
        _discard(part)
        raise
    except OSError as exc:
        _discard(part)
        raise UpdateError("falha no download: %s" % exc)


def _discard(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def fetch_verified(tag: str, workdir: Optional[str] = None,
                   progress: Callable[[float], None] = lambda p: None) -> str:
    """Baixa o instalador da release `tag` e confere o SHA-256. Devolve o caminho do arquivo verificado."""
    workdir = workdir or tempfile.mkdtemp(prefix="unfrag-update-")
    sums_path = os.path.join(workdir, SUMS_NAME)
    download(sums_url(tag), sums_path, lambda p: None, timeout=20.0)
    with open(sums_path, "r", encoding="utf-8", errors="replace") as fh:
        expected = parse_sums(fh.read()).get(SETUP_NAME)
    if not expected:
        raise UpdateError("a release %s não tem a soma do instalador; use o botão Baixar" % tag)
    setup_path = os.path.join(workdir, SETUP_NAME)
    download(setup_url(tag), setup_path, progress)
    actual = sha256_file(setup_path)
    if actual != expected:
        _discard(setup_path)
        raise UpdateError("o instalador baixado não confere com a soma publicada (arquivo corrompido ou alterado)")
    return setup_path


def launch_silent(setup_path: str, wait_pid: int, launch: bool = True) -> None:
    """Abre o instalador desligado do programa, que espera `wait_pid` sair antes de copiar os arquivos."""
    args = [setup_path, "--silent", "--wait-pid", str(wait_pid)]
    if launch:
        args.append("--launch")
    flags = NO_WINDOW
    if IS_WINDOWS:
        DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP = 0x00000008, 0x00000200
        flags |= DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
