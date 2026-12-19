"""Motor de análise e desfragmentação (independente de plataforma).

Estratégia (código próprio, desenhado a partir da documentação pública da API
de desfragmentação do Windows):

* defrag      - arquivos fragmentados são regravados em uma única corrida livre
                (first-fit), os menores primeiro.
* quick       - como `defrag`, mas só arquivos de até 256 MiB.
* freespace   - `defrag` + compactação: arquivos contíguos do fim do volume são
                puxados para os primeiros buracos que os comportam, agrupando
                o espaço livre no final.
* opcional    - mover arquivos grandes/por extensão para o fim do volume.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .backends.base import MoveError, ReadConsistencyError, VolumeBackend
from .freespace import FreeMap
from .recovery import OperationJournal
from .model import AnalysisResult, Extent, FileInfo
from .scan import gc_paused, parallel_scan
from .system import resolve_threads

ProgressFn = Callable[[str, int, int, str], None]
MIB = 1 << 20
QUICK_MAX_BYTES = 256 * MIB
MOVE_CHUNK_CLUSTERS = 32768


def _signature(f: FileInfo) -> tuple:
    """Posição física do arquivo: dois caminhos com a mesma assinatura são o MESMO arquivo
    (hard links, comuns no Windows, p.ex. em WinSxS)."""
    ex = f.extents
    if len(ex) == 1:  # caso mais comum: evita ordenar e criar gerador
        e = ex[0]
        return () if e.lcn < 0 else ((e.lcn, e.length),)
    return tuple([(e.lcn, e.length) for e in sorted(ex) if e.lcn >= 0])


class Cancelled(Exception):
    pass


class SsdSkipped(Exception):
    """O volume é SSD e o usuário não forçou a desfragmentação."""


class TrimNotApplicable(Exception):
    """O TRIM não se aplica a este volume (HDD, ou backend sem suporte)."""


MODES = ("defrag", "quick", "freespace")


@dataclass
class Options:
    mode: str = "defrag"  # defrag | quick | freespace
    root: Optional[str] = None
    recurse: bool = True
    move_large_mb: int = 0
    move_exts: Sequence[str] = ()
    force_ssd: bool = False
    min_fragmentation: float = 0.0
    verify: bool = True
    # False: a verificação final relê só o mapa livre e os arquivos movidos (rápido);
    # True: reanalisa o volume inteiro (lento, mas pega mudanças feitas por outros programas)
    full_rescan: bool = False


@dataclass
class Report:
    mode: str
    before: Optional[AnalysisResult] = None
    after: Optional[AnalysisResult] = None
    defragmented: int = 0
    compacted: int = 0
    moved_to_end: int = 0
    clusters_moved: int = 0
    failed: List[Tuple[str, str]] = field(default_factory=list)
    skipped: List[Tuple[str, str]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    trimmed: bool = False
    cancelled: bool = False
    seconds: float = 0.0


class Engine:
    def __init__(self, backend: VolumeBackend, progress: Optional[ProgressFn] = None,
                 cancel: Optional[threading.Event] = None,
                 chunk: int = MOVE_CHUNK_CLUSTERS, journal: Optional[OperationJournal] = None):
        self.backend = backend
        self.progress = progress
        self.cancel = cancel or threading.Event()
        self.pause = threading.Event()  # set = pausado; a operação espera no próximo ponto seguro
        self.chunk = chunk
        self.files: Dict[str, FileInfo] = {}
        self.free = FreeMap()
        self.result = AnalysisResult()
        self.trivial_files = 0
        self.trivial_bytes = 0
        self.hardlinks = 0
        self._touched: set = set()  # arquivos movidos (ou que falharam) desde a última análise
        self.journal = journal if journal is not None else OperationJournal.for_backend(backend)

    # --- utilidades --------------------------------------------------------
    def _emit(self, phase: str, done: int, total: int, msg: str = "") -> None:
        if self.progress:
            self.progress(phase, done, total, msg)

    def _check_cancel(self) -> None:
        while self.pause.is_set() and not self.cancel.is_set():
            time.sleep(0.1)  # pausado: espera sem mover nada; Parar continua funcionando
        if self.cancel.is_set():
            raise Cancelled()

    # --- análise -----------------------------------------------------------
    def _read_bitmap(self) -> bytes:
        total = int(self.backend.total_clusters)
        if total <= 0:
            raise ReadConsistencyError("o volume informou uma quantidade inválida de clusters")
        bitmap = self.backend.read_bitmap()
        if not isinstance(bitmap, (bytes, bytearray, memoryview)):
            raise ReadConsistencyError("o backend não devolveu um bitmap de clusters válido")
        required = (total + 7) // 8
        if len(bitmap) < required:
            raise ReadConsistencyError(
                "bitmap incompleto: o Windows informou %d de %d bytes; análise e movimentação foram interrompidas"
                % (len(bitmap), required))
        return bytes(bitmap[:required])

    def analyze(self, root: Optional[str] = None, recurse: bool = True) -> AnalysisResult:
        t0 = time.time()
        self.files = {}
        self.trivial_files = self.trivial_bytes = 0
        self.hardlinks = 0
        self._touched = set()
        seen = set()
        self._emit("scan", 0, 0, "lendo o mapa de clusters…")
        bitmap = self._read_bitmap()
        self.free = FreeMap.from_bitmap(bitmap, self.backend.total_clusters)
        n = 0
        files = self.files
        if hasattr(self.backend, "progress"):  # leitura da MFT: mostra andamento e permite cancelar
            def mft_progress(done: int, total: int) -> None:
                self._check_cancel()
                self._emit("scan", done, total, "lendo a MFT")
            self.backend.progress = mft_progress
        with gc_paused():
            for f in self.backend.iter_files(root, recurse):
                sig = _signature(f)
                if sig:
                    if sig in seen:  # hard link: já contado sob outro nome
                        self.hardlinks += 1
                        continue
                    seen.add(sig)
                files[f.path] = f
                n += 1
                if n % 500 == 0:
                    self._check_cancel()
                    self._emit("scan", n + self.backend.trivial_files, 0, f.path)
        self.trivial_files = self.backend.trivial_files
        self.trivial_bytes = self.backend.trivial_bytes
        total = n + self.trivial_files
        self._emit("scan", total, total, "")
        self.result = self._summarize()
        self.result.seconds = time.time() - t0
        return self.result

    def _summarize(self) -> AnalysisResult:
        r = AnalysisResult(cluster_size=self.backend.cluster_size,
                           total_clusters=self.backend.total_clusters,
                           free_clusters=self.free.total_free,
                           free_runs=len(self.free),
                           largest_free_run=self.free.largest)
        r.files += self.trivial_files
        r.total_bytes += self.trivial_bytes
        for f in self.files.values():
            if not f.extents:
                continue
            r.files += 1
            r.total_bytes += f.size
            if not f.movable:
                r.unmovable_files += 1
            frags = f.fragments
            if frags > 1:
                r.fragmented_files += 1
                r.fragments += frags
                r.fragmented_bytes += f.size
        return r

    # --- desfragmentação ---------------------------------------------------
    def defragment(self, opts: Options) -> Report:
        t0 = time.time()
        if opts.mode not in MODES:
            raise ValueError("modo desconhecido: %r (use %s)" % (opts.mode, ", ".join(MODES)))
        report = Report(mode=opts.mode)
        journal_started = False
        try:
            # Uma execução anterior nunca é repetida: primeiro reconcilia o estado real do volume.
            if self.journal:
                pending = self.journal.pending()
                if pending:
                    self._emit("scan", 0, 0, "recuperando uma operação interrompida: reanalisando o volume…")
                    self.analyze(None, True)
                    self.journal.finish("recovered")
                    report.notes.append(
                        "uma operação anterior foi interrompida; o volume inteiro foi reanalisado e "
                        "o estado real foi reconciliado. Nenhuma movimentação anterior foi repetida."
                    )

            if self.backend.is_ssd and not opts.force_ssd:
                raise SsdSkipped("o volume é um SSD: desfragmentar não melhora o desempenho e só gasta a vida "
                                 "útil da unidade; use a otimização TRIM (comando 'trim') ou, se tiver certeza, "
                                 "force a desfragmentação")
            if self.backend.is_ssd is None:
                report.notes.append("não foi possível identificar se o volume é SSD ou HDD; "
                                    "se for SSD, prefira a otimização TRIM")

            report.before = self.analyze(opts.root, opts.recurse)
            below_threshold = (report.before.fragmentation_percent < opts.min_fragmentation
                               and opts.mode != "freespace")
            if below_threshold:
                report.notes.append("fragmentação abaixo do mínimo (%.1f%% < %.1f%%); nada a fazer"
                                    % (report.before.fragmentation_percent, opts.min_fragmentation))
            else:
                if self.journal:
                    volume = getattr(self.backend, "letter", "volume")
                    volume = "%s:" % str(volume).rstrip(":") if volume != "volume" else "volume"
                    self.journal.start(volume, opts.mode)
                    journal_started = True
                self._defrag_pass(opts, report)
                if opts.mode == "freespace":
                    self._compact(opts, report)
                if opts.move_large_mb > 0 or opts.move_exts:
                    self._to_end(opts, report)
        except Cancelled:
            report.cancelled = True
        except BaseException as exc:
            if journal_started and self.journal:
                try:
                    self.journal.mark_recovery_required(str(exc))
                except Exception:
                    pass
            raise

        try:
            if report.cancelled or not opts.verify:
                self.result = self._summarize()
                report.after = self.result
            elif opts.full_rescan or not self._touched:
                report.after = self.analyze(opts.root, opts.recurse)
            else:
                report.after = self._verify_touched(report)
            if journal_started and self.journal:
                self.journal.finish("cancelled" if report.cancelled else "completed")
        except BaseException as exc:
            if journal_started and self.journal:
                try:
                    self.journal.mark_recovery_required(str(exc))
                except Exception:
                    pass
            raise
        report.seconds = time.time() - t0
        return report

    # --- TRIM (otimização de SSD) ----------------------------------------------
    def trim(self) -> Report:
        """Pede ao sistema o TRIM do espaço livre (a "otimização" certa para SSD).
        Não move arquivos nem reescreve dados."""
        t0 = time.time()
        report = Report(mode="trim")
        if self.backend.is_ssd is False:
            raise TrimNotApplicable("o volume é um HDD: o TRIM só se aplica a SSD")
        if not self.backend.supports_trim:
            raise TrimNotApplicable("este volume não oferece a otimização TRIM")
        if self.backend.is_ssd is None:
            report.notes.append("não foi possível identificar o tipo de mídia; o Windows decide se o TRIM se aplica")
        self._emit("trim", 0, 0, "enviando o TRIM ao SSD…")
        try:
            ok, text = self.backend.retrim(self.cancel)
        except (OSError, NotImplementedError) as exc:
            ok, text = False, str(exc)
        if self.cancel.is_set():
            report.cancelled = True
        elif ok:
            report.trimmed = True
            if text:
                report.notes.append(text)
        else:
            report.failed.append(("volume", text or "o TRIM falhou"))
        report.seconds = time.time() - t0
        return report

    def _verify_touched(self, report: Report) -> AnalysisResult:
        """Verificação final rápida: relê o mapa de clusters livres e SÓ os arquivos que foram
        movidos, em vez de reanalisar o volume inteiro."""
        t0 = time.time()
        paths = sorted(self._touched)
        self._emit("scan", 0, len(paths), "verificando os arquivos movidos…")
        self.free = FreeMap.from_bitmap(self._read_bitmap(), self.backend.total_clusters)

        def fetch(p: str):
            return (p, self.backend.get_file(p))

        workers = resolve_threads(getattr(self.backend, "threads", 0))
        with gc_paused():
            for i, (p, info) in enumerate(parallel_scan(paths, fetch, workers=workers)):
                if info is None:
                    raise ReadConsistencyError("não foi possível reler o arquivo movido durante a verificação: %s" % p)
                self.files[p] = info
                if i % 200 == 0:
                    self._check_cancel()
                    self._emit("scan", i, len(paths), p)
        self._emit("scan", len(paths), len(paths), "")
        self.result = self._summarize()
        self.result.seconds = time.time() - t0
        report.notes.append("verificação final rápida: o mapa livre e os %d arquivos movidos foram relidos "
                            "(use a reanálise completa para reler o volume inteiro)" % len(paths))
        return self.result

    def _defrag_pass(self, opts: Options, report: Report) -> None:
        cands = [f for f in self.files.values() if f.movable and f.fragments > 1]
        if opts.mode == "quick":
            cands = [f for f in cands if f.size <= QUICK_MAX_BYTES]
        cands.sort(key=lambda f: f.clusters)
        for i, f in enumerate(cands):
            self._check_cancel()
            self._emit("defrag", i, len(cands), f.path)
            target = self.free.first_fit(f.clusters)
            if target is None:
                report.skipped.append((f.path, "sem espaço livre contíguo suficiente"))
                continue
            if self._relocate(f, target, report):
                report.defragmented += 1
        self._emit("defrag", len(cands), len(cands), "")

    def _is_large(self, f: FileInfo, opts: Options) -> bool:
        if opts.move_large_mb > 0 and f.size >= opts.move_large_mb * MIB:
            return True
        low = f.path.lower()
        return any(low.endswith(e.lower()) for e in opts.move_exts if e)

    def _compact(self, opts: Options, report: Report, max_passes: int = 4) -> None:
        """Puxa arquivos do fim do volume para os primeiros buracos que os comportam,
        repetindo até estabilizar (ou `max_passes`)."""
        for _ in range(max_passes):
            cands = [f for f in self.files.values()
                     if f.movable and f.fragments == 1 and not self._is_large(f, opts)]
            cands.sort(key=lambda f: -f.start_lcn)
            moved = 0
            for i, f in enumerate(cands):
                self._check_cancel()
                self._emit("compact", i, len(cands), f.path)
                if not self.free.starts or self.free.starts[0] >= f.start_lcn:
                    break  # não há mais buracos antes deste arquivo (nem dos próximos, que ficam antes)
                target = self.free.first_fit(f.clusters, before=f.start_lcn)
                if target is None:
                    continue
                if self._relocate(f, target, report):
                    report.compacted += 1
                    moved += 1
            self._emit("compact", len(cands), len(cands), "")
            if not moved:
                break

    def _to_end(self, opts: Options, report: Report) -> None:
        cands = [f for f in self.files.values()
                 if f.movable and f.fragments == 1 and self._is_large(f, opts)]
        cands.sort(key=lambda f: -f.clusters)
        for i, f in enumerate(cands):
            self._check_cancel()
            self._emit("toend", i, len(cands), f.path)
            target = self.free.last_fit(f.clusters, after=f.start_lcn)
            if target is None:
                continue
            if self._relocate(f, target, report):
                report.moved_to_end += 1
        self._emit("toend", len(cands), len(cands), "")

    # --- movimentação ------------------------------------------------------
    def _relocate(self, f: FileInfo, target: int, report: Report) -> bool:
        # confere o estado REAL do arquivo: outro programa (ou outro nome do mesmo arquivo)
        # pode tê-lo movido desde a análise
        fresh = self.backend.get_file(f.path)
        if fresh is None:
            # não dá para abrir agora (em uso, sem permissão ou apagado): não é uma falha, só ficou de fora
            report.skipped.append((f.path, "inacessível (em uso, sem permissão ou removido)"))
            return False
        if _signature(fresh) != _signature(f):
            self._resync(f.path)
            report.skipped.append((f.path, "o arquivo mudou durante a operação"))
            return False
        old = [(e.lcn, e.length) for e in f.extents if not e.is_hole]
        first_vcn = min(e.vcn for e in f.extents)
        clusters = f.clusters
        done = 0
        try:
            while done < clusters:
                # Pausa/cancelamento em cada bloco limita a latência de resposta sem
                # interromper uma chamada WinAPI no meio de uma movimentação.
                self._check_cancel()
                n = min(self.chunk, clusters - done)
                if self.journal:
                    self.journal.before_chunk(f.path, first_vcn + done, target + done, n)
                self.backend.move_clusters(f.path, first_vcn + done, target + done, n)
                done += n
                if self.journal:
                    self.journal.after_chunk()
        except Cancelled:
            # Um ou mais blocos já podem ter sido movidos. Atualiza o estado real
            # antes de propagar o cancelamento; falhar nessa leitura bloqueia a operação.
            if done:
                report.clusters_moved += done
                self._touched.add(f.path)
                self._resync(f.path)
            raise
        except ReadConsistencyError:
            raise
        except (MoveError, OSError) as exc:
            # Falha de movimentação pode ocorrer depois de uma alteração parcial.
            # Só continua quando a releitura confirma o estado real do volume e do arquivo.
            self._resync(f.path)
            pending = self.journal.pending() if self.journal else None
            if pending and pending.get("pending_chunk"):
                self.journal.reconcile("movimentação falhou; estado reconciliado por releitura")
            report.failed.append((f.path, str(exc)))
            self._touched.add(f.path)
            return False
        try:
            for s, n in old:
                self.free.release(s, n)
            self.free.allocate(target, clusters)
            self.files[f.path] = FileInfo(f.path, f.size, [Extent(first_vcn, target, clusters)], f.skip)
        except ValueError:
            # o mapa local divergiu da realidade: o arquivo FOI movido, então só relê tudo
            self._resync(f.path)
        report.clusters_moved += clusters
        self._touched.add(f.path)
        return True

    def _resync(self, path: str) -> None:
        """Após uma falha, relê o bitmap e o arquivo para não confiar em estado velho."""
        self.free = FreeMap.from_bitmap(self._read_bitmap(), self.backend.total_clusters)
        fresh = self.backend.get_file(path)
        if fresh is None:
            raise ReadConsistencyError("não foi possível confirmar a localização atual do arquivo: %s" % path)
        self.files[path] = fresh
