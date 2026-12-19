"""Backend Windows/NTFS usando as IOCTLs documentadas da API de desfragmentação:

* FSCTL_GET_VOLUME_BITMAP       - clusters livres/ocupados
* FSCTL_GET_RETRIEVAL_POINTERS  - extents de um arquivo
* FSCTL_MOVE_FILE               - mover clusters (o NTFS garante a integridade)
* IOCTL_STORAGE_QUERY_PROPERTY  - detectar SSD (seek penalty)

Requer privilégios de administrador. Só importável no Windows.
"""
from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import sys
import threading
from ctypes import wintypes as wt
from typing import Iterator, List, Optional

if sys.platform != "win32":  # pragma: no cover
    raise ImportError("backend Windows só funciona no Windows")

from ..model import DriveInfo, Extent, FileInfo
from .. import mft
from ..ntfs import parse_retrieval
from ..scan import parallel_scan
from ..system import resolve_threads
from .base import MoveError, ReadConsistencyError, VolumeBackend, root_error

# Falhas que indicam que os dados do volume não puderam ser lidos de forma confiável.
_MEDIA_READ_ERRORS = {21, 23, 27, 1117, 1167, 1392, 1393}


def _is_media_read_failure(exc: OSError) -> bool:
    code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    return code in _MEDIA_READ_ERRORS


k32 = ctypes.WinDLL("kernel32", use_last_error=True)

GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x0080
FILE_SHARE_ALL = 0x7
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
INVALID_HANDLE = ctypes.c_void_p(-1).value

FSCTL_GET_VOLUME_BITMAP = 0x0009006F
FSCTL_GET_RETRIEVAL_POINTERS = 0x00090073
FSCTL_GET_NTFS_VOLUME_DATA = 0x00090064
FSCTL_MOVE_FILE = 0x00090074
IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
STORAGE_SEEK_PENALTY_PROPERTY = 7   # StorageDeviceSeekPenaltyProperty
STORAGE_TRIM_PROPERTY = 8           # StorageDeviceTrimProperty

ERROR_HANDLE_EOF = 38
ERROR_MORE_DATA = 234

ATTR_SPARSE = 0x200
ATTR_REPARSE = 0x400
ATTR_COMPRESSED = 0x800
ATTR_OFFLINE = 0x1000
ATTR_ENCRYPTED = 0x4000

SYSTEM_NAMES = {"pagefile.sys", "hiberfil.sys", "swapfile.sys"}

k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
k32.CreateFileW.restype = wt.HANDLE
k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD, wt.LPVOID, wt.DWORD,
                                ctypes.POINTER(wt.DWORD), wt.LPVOID]
k32.DeviceIoControl.restype = wt.BOOL
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.SetFilePointerEx.argtypes = [wt.HANDLE, ctypes.c_int64, ctypes.c_void_p, wt.DWORD]
k32.SetFilePointerEx.restype = wt.BOOL
k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p]
k32.ReadFile.restype = wt.BOOL
k32.GetDiskFreeSpaceW.argtypes = [wt.LPCWSTR] + [ctypes.POINTER(wt.DWORD)] * 4
k32.GetDiskFreeSpaceExW.argtypes = [wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64),
                                    ctypes.POINTER(ctypes.c_uint64)]
k32.GetVolumeInformationW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.c_void_p,
                                      ctypes.c_void_p, ctypes.c_void_p, wt.LPWSTR, wt.DWORD]
k32.GetDriveTypeW.argtypes = [wt.LPCWSTR]


class MOVE_FILE_DATA(ctypes.Structure):
    _fields_ = [("FileHandle", wt.HANDLE),
                ("StartingVcn", ctypes.c_int64),
                ("StartingLcn", ctypes.c_int64),
                ("ClusterCount", wt.DWORD)]


class STORAGE_PROPERTY_QUERY(ctypes.Structure):
    _fields_ = [("PropertyId", wt.DWORD), ("QueryType", wt.DWORD), ("Extra", ctypes.c_ubyte * 1)]


def _winerr(prefix: str) -> OSError:
    code = ctypes.get_last_error()
    return OSError(code, "%s (erro Win32 %d)" % (prefix, code))


def _open(path: str, access: int, flags: int = FILE_FLAG_BACKUP_SEMANTICS) -> int:
    h = k32.CreateFileW(path, access, FILE_SHARE_ALL, None, OPEN_EXISTING, flags, None)
    if h is None or h == INVALID_HANDLE:
        raise _winerr("não foi possível abrir %s" % path)
    return h


def _long(path: str) -> str:
    if path.startswith("\\\\?\\"):
        return path
    if len(path) > 2 and path[1] == ":":  # caminho absoluto vindo do scandir: sem abspath()
        return "\\\\?\\" + path
    return "\\\\?\\" + os.path.abspath(path)


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def on_battery() -> bool:
    class PS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", wt.DWORD), ("BatteryFullLifeTime", wt.DWORD)]
    st = PS()
    if not k32.GetSystemPowerStatus(ctypes.byref(st)):
        return False
    return st.ACLineStatus == 0


def _query_flag(h: int, prop_id: int) -> Optional[bool]:
    """IOCTL_STORAGE_QUERY_PROPERTY para propriedades cujo descritor termina com um BOOLEAN no
    deslocamento 8 (DEVICE_SEEK_PENALTY_DESCRIPTOR e DEVICE_TRIM_DESCRIPTOR). None = sem resposta."""
    q = STORAGE_PROPERTY_QUERY(prop_id, 0)  # PropertyStandardQuery
    out = ctypes.create_string_buffer(16)
    ret = wt.DWORD()
    if not k32.DeviceIoControl(h, IOCTL_STORAGE_QUERY_PROPERTY, ctypes.byref(q), ctypes.sizeof(q),
                               out, 16, ctypes.byref(ret), None) or ret.value < 9:
        return None
    return bool(out.raw[8])


def _query_ssd(letter: str) -> Optional[bool]:
    """True = SSD, False = HDD, None = não deu para saber.

    Primeiro pergunta se o disco tem "seek penalty" (cabeça mecânica); se o driver não responde,
    cai no suporte a TRIM, que só existe em mídia flash. Sem nenhuma resposta, devolve None."""
    try:
        h = _open("\\\\.\\%s:" % letter, 0, 0)
    except OSError:
        return None
    try:
        incurs = _query_flag(h, STORAGE_SEEK_PENALTY_PROPERTY)
        if incurs is not None:
            return not incurs
        if _query_flag(h, STORAGE_TRIM_PROPERTY):
            return True
        return None
    finally:
        k32.CloseHandle(h)


def list_drives() -> List[DriveInfo]:
    drives: List[DriveInfo] = []
    mask = k32.GetLogicalDrives()
    for i in range(26):
        if not mask & (1 << i):
            continue
        letter = chr(65 + i)
        root = "%s:\\" % letter
        dtype = k32.GetDriveTypeW(root)
        if dtype not in (2, 3):  # removível, fixo
            continue
        label = ctypes.create_unicode_buffer(261)
        fs = ctypes.create_unicode_buffer(261)
        if not k32.GetVolumeInformationW(root, label, 261, None, None, None, fs, 261):
            continue
        total, free = ctypes.c_uint64(), ctypes.c_uint64()
        k32.GetDiskFreeSpaceExW(root, None, ctypes.byref(total), ctypes.byref(free))
        ssd = _query_ssd(letter) if dtype == 3 else None
        kind = "Removível" if dtype == 2 else ("SSD" if ssd else ("HDD" if ssd is False else "Desconhecido"))
        ok = fs.value.upper() == "NTFS" and dtype == 3
        note = "" if ok else "somente NTFS em discos fixos é suportado"
        drives.append(DriveInfo(letter, label.value, fs.value, kind, total.value, free.value, ok, note))
    return drives


def _summarize_output(raw: bytes) -> str:
    """Últimas linhas da saída de um utilitário do Windows (código de página OEM do console)."""
    try:
        text = raw.decode("oem", "replace")
    except LookupError:
        text = raw.decode("cp850", "replace")
    lines = [ln.strip() for ln in text.replace("\r", "").split("\n") if ln.strip()]
    return " ".join(lines[-3:])


class _ThreadCtx:
    """Objetos ctypes reaproveitados por thread: a análise faz uma DeviceIoControl por arquivo,
    e criar buffer/c_int64/DWORD/byref a cada chamada custa mais que a própria chamada."""

    __slots__ = ("size", "buf", "start", "ret", "start_ref", "ret_ref")

    def __init__(self, size: int):
        self.size = size
        self.buf = ctypes.create_string_buffer(size)
        self.start = ctypes.c_int64(0)
        self.ret = wt.DWORD(0)
        self.start_ref = ctypes.byref(self.start)
        self.ret_ref = ctypes.byref(self.ret)


def skip_reason(name_lower: str, attrs: int) -> Optional[str]:
    if name_lower in SYSTEM_NAMES:
        return "arquivo de sistema"
    if attrs & ATTR_REPARSE:
        return "ponto de reanálise"
    if attrs & ATTR_ENCRYPTED:
        return "criptografado (EFS)"
    if attrs & ATTR_SPARSE:
        return "arquivo esparso"
    if attrs & ATTR_COMPRESSED:
        return "compactado pelo NTFS"
    if attrs & ATTR_OFFLINE:
        return "offline"
    return None


class WindowsVolume(VolumeBackend):
    use_mft = False          # lê a MFT em vez de abrir arquivo por arquivo (só para o volume inteiro)
    progress = None          # callable(feitos, total) usado durante a leitura da MFT
    mft_used = False         # a última análise usou a MFT?
    mft_error: Optional[str] = None  # por que a MFT não foi usada (e o método clássico entrou)

    def __init__(self, letter: str):
        self.letter = letter.rstrip(":\\/").upper()
        root = "%s:\\" % self.letter
        spc, bps, free, total = wt.DWORD(), wt.DWORD(), wt.DWORD(), wt.DWORD()
        if not k32.GetDiskFreeSpaceW(root, ctypes.byref(spc), ctypes.byref(bps),
                                     ctypes.byref(free), ctypes.byref(total)):
            raise _winerr("GetDiskFreeSpace falhou")
        self.cluster_size = spc.value * bps.value
        self.total_clusters = total.value
        self._ssd = _query_ssd(self.letter)
        self._tls = threading.local()
        self._vol = _open("\\\\.\\%s:" % self.letter, GENERIC_READ, 0)
        # GetDiskFreeSpaceW satura em 32 bits; o bitmap dá o número real de clusters.
        try:
            self._fix_total_clusters()
        except Exception:
            k32.CloseHandle(self._vol)
            self._vol = None
            raise

    def _fix_total_clusters(self) -> None:
        buf = ctypes.create_string_buffer(32)
        start = ctypes.c_int64(0)
        ret = wt.DWORD()
        ok = k32.DeviceIoControl(self._vol, FSCTL_GET_VOLUME_BITMAP, ctypes.byref(start), 8, buf, 32,
                                 ctypes.byref(ret), None)
        err = ctypes.get_last_error()
        if not ok and err != ERROR_MORE_DATA:
            raise ReadConsistencyError("não foi possível determinar o tamanho real do bitmap NTFS (erro %d)" % err)
        if ret.value < 16:
            raise ReadConsistencyError("o Windows devolveu um cabeçalho de bitmap incompleto ao abrir o volume")
        start_lcn, bitmap_size = struct.unpack_from("<qq", buf.raw, 0)
        if start_lcn != 0 or bitmap_size <= 0:
            raise ReadConsistencyError("a geometria do bitmap NTFS é inválida")
        self.total_clusters = max(self.total_clusters, start_lcn + bitmap_size)

    @property
    def is_ssd(self) -> Optional[bool]:
        return self._ssd

    @property
    def supports_trim(self) -> bool:
        return True

    def retrim(self, cancel=None):
        """TRIM do espaço livre pelo utilitário do próprio Windows (`defrag X: /L`, o mesmo usado pela
        "Otimização de unidades"). Pode demorar em SSDs grandes; `cancel` encerra o processo."""
        exe = os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", "defrag.exe")
        try:
            proc = subprocess.Popen([exe, "%s:" % self.letter, "/L"], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        except OSError as exc:
            return False, "não foi possível executar o defrag.exe: %s" % exc
        out = b""
        while True:
            try:
                out, _ = proc.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if cancel is not None and cancel.is_set():
                    proc.terminate()
                    try:
                        out, _ = proc.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        out, _ = proc.communicate()
                    return False, "cancelado"
        return proc.returncode == 0, _summarize_output(out)

    def close(self) -> None:
        if getattr(self, "_vol", None):
            k32.CloseHandle(self._vol)
            self._vol = None

    # --- bitmap ------------------------------------------------------------
    def read_bitmap(self) -> bytes:
        out = bytearray()
        start = 0
        required = (self.total_clusters + 7) // 8
        size = (4 << 20) + 16
        buf = ctypes.create_string_buffer(size)
        while len(out) < required:
            requested = start
            inbuf = ctypes.c_int64(requested)
            ret = wt.DWORD()
            ok = k32.DeviceIoControl(self._vol, FSCTL_GET_VOLUME_BITMAP, ctypes.byref(inbuf), 8,
                                     buf, size, ctypes.byref(ret), None)
            err = ctypes.get_last_error()
            if not ok and err != ERROR_MORE_DATA:
                raise ReadConsistencyError("falha ao ler o bitmap NTFS (erro %d); operação interrompida" % err)
            if ret.value < 16 or ret.value > size:
                raise ReadConsistencyError("o Windows devolveu um bitmap truncado ou inválido")
            starting, bitmap_size = struct.unpack_from("<qq", buf, 0)
            if starting != requested or bitmap_size <= 0:
                raise ReadConsistencyError("o bitmap NTFS apresentou uma lacuna ou posição inesperada")
            available = ret.value - 16
            nbytes = min(available, (bitmap_size + 7) // 8, required - len(out))
            if nbytes <= 0:
                raise ReadConsistencyError("a leitura do bitmap NTFS não avançou; operação interrompida")
            out.extend(ctypes.string_at(ctypes.addressof(buf) + 16, nbytes))
            start = requested + nbytes * 8
            if ok and len(out) < required:
                raise ReadConsistencyError(
                    "o Windows encerrou a leitura antes do fim do volume (%d de %d bytes)"
                    % (len(out), required))
        if len(out) != required:
            raise ReadConsistencyError("o bitmap NTFS não cobre todos os clusters do volume")
        return bytes(out)

    # --- arquivos ----------------------------------------------------------
    def _ctx(self) -> _ThreadCtx:
        ctx = getattr(self._tls, "ctx", None)
        if ctx is None:
            ctx = self._tls.ctx = _ThreadCtx(8 * 1024)  # cabe ~500 extents; se faltar, ERROR_MORE_DATA continua o laço
        return ctx

    def _extents(self, h: int) -> List[Extent]:
        ctx = self._ctx()
        buf, size, start, ret = ctx.buf, ctx.size, ctx.start, ctx.ret
        start_ref, ret_ref = ctx.start_ref, ctx.ret_ref
        ioctl = k32.DeviceIoControl
        start.value = 0
        extents: List[Extent] = []
        while True:
            ok = ioctl(h, FSCTL_GET_RETRIEVAL_POINTERS, start_ref, 8, buf, size, ret_ref, None)
            if ok:
                err = 0
            else:
                err = ctypes.get_last_error()
                if err == ERROR_HANDLE_EOF:
                    return extents
                if err != ERROR_MORE_DATA:
                    exc = OSError(err, "FSCTL_GET_RETRIEVAL_POINTERS falhou (erro %d)" % err)
                    if _is_media_read_failure(exc):
                        raise ReadConsistencyError(str(exc)) from exc
                    raise exc
            if ret.value < 16 or ret.value > size:
                raise ReadConsistencyError("FSCTL_GET_RETRIEVAL_POINTERS devolveu um buffer inválido")
            try:
                part, next_vcn = parse_retrieval(buf, ret.value)  # lê direto do buffer, sem cópia
            except ValueError as exc:
                raise ReadConsistencyError("FSCTL_GET_RETRIEVAL_POINTERS devolveu dados inconsistentes: %s" % exc) from exc
            # O campo StartingVcn pode ser maior que o solicitado na primeira página
            # (p.ex. fluxos que não começam no VCN zero). Validamos a continuidade interna.
            if not part:
                if not ok:
                    raise ReadConsistencyError("a leitura dos extents NTFS não avançou")
            else:
                cursor = part[0].vcn
                for extent in part:
                    if extent.vcn != cursor or extent.length <= 0:
                        raise ReadConsistencyError("os extents NTFS têm lacunas, sobreposições ou tamanhos inválidos")
                    cursor += extent.length
                if cursor != next_vcn:
                    raise ReadConsistencyError("a leitura dos extents NTFS não avançou de forma consistente")
            if extents:
                extents.extend(part)
            else:
                extents = part
            if ok:
                return extents
            start.value = next_vcn

    def get_file(self, path: str) -> Optional[FileInfo]:
        try:
            size = os.stat(_long(path)).st_size  # \\?\: caminhos com mais de 260 caracteres também funcionam
            h = _open(_long(path), FILE_READ_ATTRIBUTES)
        except OSError as exc:
            if _is_media_read_failure(exc):
                raise ReadConsistencyError("falha de leitura ao abrir %s: %s" % (path, exc)) from exc
            return None
        try:
            return FileInfo(path, size, self._extents(h))
        except ReadConsistencyError:
            raise
        except OSError as exc:
            if _is_media_read_failure(exc):
                raise ReadConsistencyError("falha de leitura dos extents de %s: %s" % (path, exc)) from exc
            return None
        finally:
            k32.CloseHandle(h)

    def _scan(self, path: str, size: int, attrs: int) -> Optional[FileInfo]:
        skip = skip_reason(os.path.basename(path).lower(), attrs)
        try:
            h = _open(_long(path), FILE_READ_ATTRIBUTES)
        except OSError as exc:
            if _is_media_read_failure(exc):
                raise ReadConsistencyError("falha de leitura ao abrir %s: %s" % (path, exc)) from exc
            return FileInfo(path, size, [], "inacessível: %s" % exc) if size else None
        try:
            return FileInfo(path, size, self._extents(h), skip)
        except ReadConsistencyError:
            raise
        except OSError as exc:
            if _is_media_read_failure(exc):
                raise ReadConsistencyError("falha de leitura dos extents de %s: %s" % (path, exc)) from exc
            return FileInfo(path, size, [], "erro: %s" % exc)
        finally:
            k32.CloseHandle(h)

    def _walk(self, root: str, recurse: bool):
        """Percorre as pastas (rápido: scandir já traz tamanho e atributos).
        Arquivos que cabem em 1 cluster não podem fragmentar e só são contados."""
        cs = self.cluster_size
        skip_attrs = ATTR_REPARSE | ATTR_SPARSE | ATTR_COMPRESSED | ATTR_ENCRYPTED | ATTR_OFFLINE
        stack = [root]
        while stack:
            d = stack.pop()
            try:
                it = os.scandir(d)
            except OSError as exc:
                if _is_media_read_failure(exc):
                    raise ReadConsistencyError("falha física ao enumerar %s: %s" % (d, exc)) from exc
                continue
            with it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                        attrs = getattr(st, "st_file_attributes", 0)
                        if e.is_dir(follow_symlinks=False):
                            if recurse and not attrs & ATTR_REPARSE:
                                stack.append(e.path)
                            continue
                        size = st.st_size
                    except OSError as exc:
                        if _is_media_read_failure(exc):
                            raise ReadConsistencyError("falha física ao consultar %s: %s" % (e.path, exc)) from exc
                        continue
                    if size == 0:
                        continue
                    if size <= cs and not attrs & skip_attrs and e.name.lower() not in SYSTEM_NAMES:
                        self.trivial_files += 1
                        self.trivial_bytes += size
                        continue
                    yield (e.path, size, attrs)

    def _check_root(self, root: str) -> str:
        """Análise parcial: o caminho tem de existir e estar NESTA unidade (caminhos de outra unidade
        misturariam clusters de volumes diferentes)."""
        root = os.path.abspath(root)
        bad = root_error(root, self.letter)
        if bad:
            raise ValueError(bad)
        if not os.path.exists(_long(root)):
            raise FileNotFoundError("o caminho não existe: %s" % root)
        return root

    def iter_files(self, root: Optional[str], recurse: bool) -> Iterator[FileInfo]:
        self.trivial_files = 0
        self.trivial_bytes = 0
        self.mft_used = False
        self.mft_error = None
        root = self._check_root(root) if root else "%s:\\" % self.letter
        if os.path.isfile(root):
            st = os.stat(root)
            info = self._scan(root, st.st_size, getattr(st, "st_file_attributes", 0))
            if info:
                yield info
            return
        whole_volume = recurse and os.path.normpath(root).rstrip("\\").upper() == "%s:" % self.letter
        if self.use_mft and whole_volume:
            try:
                entries = self._mft_entries()
            except ReadConsistencyError:
                raise
            except (mft.Unsupported, OSError, ValueError, IndexError, struct.error, MemoryError) as exc:
                self.mft_error = "%s: %s" % (type(exc).__name__, exc)
                entries = None
            if entries is not None:
                self.mft_used = True
                yield from self._from_mft(entries)
                return
        workers = resolve_threads(self.threads)
        yield from parallel_scan(self._walk(root, recurse), lambda t: self._scan(*t), workers=workers)

    # --- MFT -----------------------------------------------------------------
    def _read_volume(self, offset: int, n: int) -> bytes:
        """Lê `n` bytes do volume bruto (deslocamento e tamanho múltiplos do setor)."""
        if not k32.SetFilePointerEx(self._vol, offset, None, 0):
            exc = _winerr("SetFilePointerEx falhou")
            raise ReadConsistencyError(str(exc)) from exc
        buf = getattr(self._tls, "rawbuf", None)
        if buf is None or len(buf) < n:
            buf = self._tls.rawbuf = ctypes.create_string_buffer(max(n, 4 << 20))
        got = wt.DWORD(0)
        if not k32.ReadFile(self._vol, buf, n, ctypes.byref(got), None):
            exc = _winerr("ReadFile no volume falhou (deslocamento %d)" % offset)
            raise ReadConsistencyError(str(exc)) from exc
        if got.value != n:
            raise ReadConsistencyError(
                "leitura curta do volume no deslocamento %d: %d de %d bytes" % (offset, got.value, n))
        return ctypes.string_at(ctypes.addressof(buf), got.value)

    def _ntfs_volume_data(self) -> dict:
        buf = ctypes.create_string_buffer(128)
        ret = wt.DWORD(0)
        if not k32.DeviceIoControl(self._vol, FSCTL_GET_NTFS_VOLUME_DATA, None, 0, buf, 128,
                                   ctypes.byref(ret), None):
            raise _winerr("FSCTL_GET_NTFS_VOLUME_DATA falhou (o volume não é NTFS?)")
        bps, bpc, bpr, _cpr = struct.unpack_from("<IIII", buf, 40)
        valid, start_lcn = struct.unpack_from("<qq", buf, 56)
        return dict(bytes_per_sector=bps, bytes_per_cluster=bpc, bytes_per_record=bpr,
                    mft_valid_length=valid, mft_start_lcn=start_lcn)

    def _mft_entries(self) -> list:
        """Lê a MFT inteira do volume e devolve [(caminho, tamanho, atributos, extents|None)]."""
        vd = self._ntfs_volume_data()
        cs, rec_size = vd["bytes_per_cluster"], vd["bytes_per_record"]
        bps = vd["bytes_per_sector"]
        if (cs <= 0 or bps < 512 or bps > 4096 or bps & (bps - 1)
                or rec_size < bps or rec_size % bps or vd["mft_start_lcn"] <= 0):
            raise mft.Unsupported("dados do volume NTFS inesperados (setor/registro incompatível)")
        rec0 = bytearray(self._read_volume(vd["mft_start_lcn"] * cs, rec_size))
        runs, size = mft.mft_runs_from_record0(rec0, bps)
        total = min(size, vd["mft_valid_length"] or size) // rec_size
        scanner = mft.MftScanner("%s:\\" % self.letter, cs, bps)
        report = self.progress
        for idx, rec in mft.iter_mft_records(self._read_volume, runs, cs, rec_size, total,
                                             progress=(lambda d, t: report(d, t)) if report else None):
            scanner.feed(idx, rec)
        return list(scanner.results())

    def _from_mft(self, entries: list) -> Iterator[FileInfo]:
        cs = self.cluster_size
        skip_attrs = ATTR_REPARSE | ATTR_SPARSE | ATTR_COMPRESSED | ATTR_ENCRYPTED | ATTR_OFFLINE
        fallback = []
        for path, size, attrs, extents in entries:
            if size == 0:
                continue
            name = path.rsplit("\\", 1)[-1].lower()
            if size <= cs and not attrs & skip_attrs and name not in SYSTEM_NAMES:
                self.trivial_files += 1
                self.trivial_bytes += size
                continue
            if extents is None:  # a MFT não deu certeza: pergunta ao Windows, como no método clássico
                fallback.append((path, size, attrs))
                continue
            yield FileInfo(path, size, extents, skip_reason(name, attrs))
        if fallback:
            yield from parallel_scan(iter(fallback), lambda t: self._scan(*t), workers=resolve_threads(self.threads))

    # --- mover -------------------------------------------------------------
    def move_clusters(self, path: str, vcn: int, lcn: int, count: int) -> None:
        try:
            h = _open(_long(path), FILE_READ_ATTRIBUTES)
        except OSError as exc:
            if _is_media_read_failure(exc):
                raise ReadConsistencyError("falha de dispositivo ao abrir arquivo para movimentação: %s" % exc) from exc
            raise MoveError(str(exc))
        try:
            data = MOVE_FILE_DATA(h, vcn, lcn, count)
            ret = wt.DWORD()
            if not k32.DeviceIoControl(self._vol, FSCTL_MOVE_FILE, ctypes.byref(data),
                                       ctypes.sizeof(data), None, 0, ctypes.byref(ret), None):
                err = ctypes.get_last_error()
                if _is_media_read_failure(OSError(err, "FSCTL_MOVE_FILE")):
                    raise ReadConsistencyError("falha física durante FSCTL_MOVE_FILE (erro Win32 %d)" % err)
                raise MoveError("FSCTL_MOVE_FILE falhou (erro Win32 %d)" % err)
        finally:
            k32.CloseHandle(h)
