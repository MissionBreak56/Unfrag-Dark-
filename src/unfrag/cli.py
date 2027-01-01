"""Interface de linha de comando (equivalente funcional ao utilitário de console
de desfragmentadores clássicos: listar, analisar, desfragmentar, agendar)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import List, Optional

from . import __version__, health, scheduler
from .backends import IS_WINDOWS, list_drives, open_volume
from .engine import Engine, Options, Report, SsdSkipped, TrimNotApplicable
from .model import AnalysisResult
from .system import Eta, MAX_THREADS, auto_threads, fmt_bytes, guard_reason, shutdown_soon

PHASES = {"scan": "Analisando", "defrag": "Desfragmentando", "compact": "Compactando espaço livre",
          "toend": "Movendo arquivos grandes para o fim", "trim": "Otimizando (TRIM)"}


_last_progress = [0.0]
_eta = Eta()


def _progress(phase: str, done: int, total: int, msg: str) -> None:
    # escrever no console a cada arquivo é lento: no máximo ~15 atualizações por segundo
    now = time.monotonic()
    finished = bool(total) and done >= total
    if not finished and done and now - _last_progress[0] < 0.07:
        return
    _last_progress[0] = now
    label = PHASES.get(phase, phase)
    tail = msg[-48:] if msg else ""
    eta = _eta.text(phase, done, total)
    if eta:
        tail = ("%s · %s" % (eta, tail))[:48]
    cnt = "%d/%d" % (done, total) if total else ("" if phase == "trim" else str(done))
    sys.stdout.write("\r%-34s %-12s %-48s" % (label, cnt, tail))
    sys.stdout.flush()


def print_analysis(r: AnalysisResult, title: str = "Análise") -> None:
    cs = r.cluster_size
    print("\n== %s ==" % title)
    print("Arquivos analisados     : %d (%d não movíveis)" % (r.files, r.unmovable_files))
    print("Arquivos fragmentados   : %d (%d fragmentos no total)" % (r.fragmented_files, r.fragments))
    print("Fragmentação            : %.1f%%" % r.fragmentation_percent)
    print("Tempo da análise        : %.1f s" % r.seconds)
    print("Espaço livre            : %s em %d trechos (maior: %s)" % (
        fmt_bytes(r.free_clusters * cs), r.free_runs, fmt_bytes(r.largest_free_run * cs)))


def print_report(rep: Report) -> None:
    if rep.before:
        print_analysis(rep.before, "Antes")
    if rep.after:
        print_analysis(rep.after, "Depois")
    print("\nDesfragmentados: %d | compactados: %d | movidos para o fim: %d | clusters movidos: %d | tempo: %.1fs"
          % (rep.defragmented, rep.compacted, rep.moved_to_end, rep.clusters_moved, rep.seconds))
    for n in rep.notes:
        print("Nota:", n)
    if rep.cancelled:
        print("Operação cancelada pelo usuário.")
    if rep.skipped:
        print("Ignorados (%d):" % len(rep.skipped))
        for p, why in rep.skipped[:10]:
            print("  - %s: %s" % (p, why))
    if rep.failed:
        print("Falhas (%d):" % len(rep.failed))
        for p, why in rep.failed[:10]:
            print("  - %s: %s" % (p, why))


def _fmt_drive_row(d) -> str:
    pct_free = 100.0 * d.free_bytes / d.total_bytes if d.total_bytes else 0
    return "%s:  %-14s %-6s %-9s %10s  livre %5.1f%%  %s" % (
        d.letter, d.label[:14], d.fs, d.kind, fmt_bytes(d.total_bytes), pct_free, d.note)


def cmd_list(args) -> int:
    for d in list_drives(args.demo):
        print(_fmt_drive_row(d))
    return 0


def _drive_problem(args) -> Optional[str]:
    """Motivo para NÃO mexer nesta unidade (não existe, não é NTFS fixo, falta admin) ou None."""
    if args.demo or not IS_WINDOWS:
        return None
    letter = args.drive.rstrip(":\\/").upper()
    for d in list_drives(False):
        if d.letter == letter:
            if not d.supported:
                return "a unidade %s: não é suportada (%s)." % (letter, d.note)
            break
    else:
        return "a unidade %s: não foi encontrada." % letter
    from .backends.windows import is_admin
    if not is_admin():
        return "execute como Administrador (a API de desfragmentação exige)."
    return None


def _open(args):
    letter = args.drive
    vol = open_volume(letter, demo=args.demo, delay=0.0)
    vol.threads = getattr(args, "threads", 0) or 0
    vol.use_mft = _use_mft(args)
    return vol


def _scan_method(vol) -> str:
    if getattr(vol, "mft_used", False):
        return "Método de análise: leitura direta da MFT"
    err = getattr(vol, "mft_error", None)
    if getattr(vol, "use_mft", False) and err:
        return "Leitura da MFT indisponível (%s); usado o método clássico." % err
    return ""


def cmd_analyze(args) -> int:
    problem = _drive_problem(args)
    if problem:
        print("Não executado: %s" % problem)
        return 2
    with _open(args) as vol:
        eng = Engine(vol, progress=_progress)
        r = eng.analyze(args.path, not args.no_recurse)
        method = _scan_method(vol)
    print_analysis(r)
    if method:
        print(method)
    return 0


def cmd_defrag(args) -> int:
    reason = guard_reason(args.skip_battery, args.exclude or [])
    if reason:
        print("Não executado: %s." % reason)
        _finish_run(args, args.drive, None, "Execução agendada de %s não realizada: %s." % (args.drive.upper().rstrip(":") + ":", reason), False)
        return 3
    problem = _drive_problem(args)
    if problem:
        print("Não executado: %s" % problem)
        return 2
    exts = [e.strip() for e in (args.move_ext or "").split(",") if e.strip()]
    opts = Options(mode=args.mode, root=args.path, recurse=not args.no_recurse,
                   move_large_mb=args.move_large, move_exts=exts, force_ssd=args.force_ssd,
                   min_fragmentation=args.min_frag, full_rescan=args.full_rescan)
    with _open(args) as vol:
        eng = Engine(vol, progress=_progress)
        try:
            rep = eng.defragment(opts)
        except SsdSkipped as exc:
            print("\n%s." % exc)
            _finish_run(args, args.drive, None, "%s." % exc, False)
            return 4
        except KeyboardInterrupt:
            eng.cancel.set()
            print("\nCancelado.")
            return 130
    print()
    print_report(rep)
    _finish_run(args, args.drive, rep, _report_message(args.drive, rep), not rep.failed and not rep.cancelled)
    if args.shutdown and not rep.cancelled:
        shutdown_soon(60)
    return 1 if rep.failed else 0


def cmd_trim(args) -> int:
    """Otimização de SSD (TRIM): a manutenção certa para SSD, no lugar da desfragmentação."""
    d = args.drive.upper().rstrip(":\\/") + ":"
    reason = guard_reason(args.skip_battery, args.exclude or [])
    if reason:
        print("Não executado: %s." % reason)
        _finish_run(args, args.drive, None, "Otimização (TRIM) de %s não realizada: %s." % (d, reason), False)
        return 3
    problem = _drive_problem(args)
    if problem:
        print("Não executado: %s" % problem)
        return 2
    with _open(args) as vol:
        eng = Engine(vol, progress=_progress)
        try:
            rep = eng.trim()
        except TrimNotApplicable as exc:
            print("\n%s." % exc)
            _finish_run(args, args.drive, None, "%s." % exc, False)
            return 4
        except KeyboardInterrupt:
            eng.cancel.set()
            print("\nCancelado.")
            return 130
    print()
    for n in rep.notes:
        print("Nota:", n)
    if rep.cancelled:
        msg, ok = "Otimização (TRIM) de %s cancelada." % d, False
    elif rep.failed:
        msg, ok = "Otimização (TRIM) de %s falhou: %s" % (d, rep.failed[0][1]), False
    else:
        msg, ok = "Otimização (TRIM) de %s concluída em %.0f s." % (d, rep.seconds), True
    print(msg)
    _finish_run(args, args.drive, rep, msg, ok)
    if args.shutdown and ok:
        shutdown_soon(60)
    return 0 if ok else 1


def cmd_health(args) -> int:
    """Saúde dos discos: estado, temperatura, tempo ligado, desgaste e S.M.A.R.T. (como o CrystalDiskInfo)."""
    rep = health.collect(demo=args.demo)
    if args.json:
        print(json.dumps({"discos": [d.to_dict() for d in rep.disks], "erro": rep.error, "aviso": rep.note},
                         ensure_ascii=False, indent=2))
        return 2 if rep.error else (1 if any(d.status in (health.CAUTION, health.BAD) for d in rep.disks) else 0)
    if rep.error:
        print("Não foi possível ler a saúde dos discos: %s." % rep.error)
        return 2
    if not rep.disks:
        print(rep.note or "Nenhum disco encontrado.")
        return 0
    for d in rep.disks:
        print("%s  [%s]" % (d.title, d.kind_label))
        print("  Saúde:           %s" % health.STATUS_LABEL[d.status])
        for why in d.reasons:
            print("                   - %s" % why)
        if d.temperature is not None:
            print("  Temperatura:     %d °C" % d.temperature)
        if d.power_on_hours is not None:
            print("  Tempo ligado:    %s h (%s)" % (health.fmt_int(d.power_on_hours), health.humanize_hours(d.power_on_hours)))
        if d.power_cycles is not None:
            print("  Ciclos de energia: %s" % health.fmt_int(d.power_cycles))
        if d.wear is not None:
            print("  Vida útil gasta: %d %%" % d.wear)
        if d.read_errors is not None or d.write_errors is not None:
            print("  Erros leit./escr.: %s / %s" % (health.fmt_int(d.read_errors or 0), health.fmt_int(d.write_errors or 0)))
        if d.size:
            print("  Capacidade:      %s" % fmt_bytes(d.size))
        if d.serial:
            print("  Série / firmware: %s / %s" % (d.serial, d.firmware or "—"))
        if args.attributes and d.attrs:
            print("  ID  %-34s %5s %5s %6s  %s" % ("Atributo", "Atual", "Pior", "Limite", "Bruto"))
            for a in d.attrs:
                mark = {"caution": "  <- atenção", "bad": "  <- RUIM"}.get(a.status, "")
                print("  %02X  %-34s %5d %5d %6d  %s%s" % (a.id, a.name, a.value, a.worst, a.threshold,
                                                        health.fmt_int(a.raw), mark))
        print()
    if rep.note:
        print("Nota:", rep.note)
    return 1 if any(d.status in (health.CAUTION, health.BAD) for d in rep.disks) else 0


def cmd_startup(args) -> int:
    from . import startup
    if args.action == "status":
        print("ligado" if startup.is_enabled() else "desligado")
        return 0
    if args.action == "repair":
        print("Tarefas migradas: %d" % len(startup.repair_tasks()))
        return 0
    err = startup.enable() if args.action == "enable" else startup.disable()
    if err:
        print("Erro: %s" % err)
        return 1
    print("Início com o Windows %s." % ("ligado" if args.action == "enable" else "desligado"))
    return 0


def _finish_run(args, drive: str, rep: Optional[Report], message: str, ok: bool) -> None:
    """Guarda o resumo da execução e, se pedido (--notify, usado pelas tarefas agendadas), avisa no Windows."""
    from .system import save_last_run
    save_last_run({"when": time.strftime("%Y-%m-%d %H:%M:%S"), "drive": drive.upper().rstrip(":") + ":",
                   "mode": getattr(args, "mode", None) or getattr(args, "cmd", ""), "ok": ok, "message": message,
                   "scheduled": bool(getattr(args, "notify", False))})
    if getattr(args, "notify", False):
        from .notify import toast
        toast(message, "Unfrag Dark" + ("" if ok else " - atenção"))


def _report_message(drive: str, rep: Report) -> str:
    d = drive.upper().rstrip(":") + ":"
    if rep.cancelled:
        return "Desfragmentação de %s cancelada." % d
    b = "%.1f%%" % rep.before.fragmentation_percent if rep.before else "?"
    a = "%.1f%%" % rep.after.fragmentation_percent if rep.after else "?"
    msg = "%s fragmentação %s → %s (%d arquivos desfragmentados em %.0f s)" % (d, b, a, rep.defragmented, rep.seconds)
    if rep.failed:
        msg += "; %d falhas" % len(rep.failed)
    return msg


def cmd_schedule(args) -> int:
    if args.action == "create":
        parts = []
        if args.move_large:
            parts.append("--move-large %d" % args.move_large)
        if args.threads:
            parts.append("--threads %d" % args.threads)
        extra = " ".join(parts)
        argv = scheduler.build_create_args(args.drive, args.mode, args.frequency, args.time, extra)
    else:
        argv = scheduler.build_delete_args(args.drive, args.frequency)
    if args.dry_run or not IS_WINDOWS:
        print(" ".join(argv))
        return 0
    print(scheduler.run(argv))
    return 0


def cmd_gui(args) -> int:
    from .gui import run_gui
    return run_gui(demo=args.demo, start_hidden=getattr(args, "tray", False))


def _use_mft(args) -> bool:
    """--mft liga, --no-mft desliga; sem nenhum dos dois vale UNFRAG_MFT=0/1 ou a configuração salva (padrão: ligado)."""
    if getattr(args, "mft", None) is not None:
        return bool(args.mft)
    if os.environ.get("UNFRAG_MFT") in ("0", "1"):
        return os.environ["UNFRAG_MFT"] == "1"
    from .system import load_settings
    return bool(load_settings().get("use_mft", True))


def _mft_arg(parser: argparse.ArgumentParser) -> None:
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--mft", dest="mft", action="store_true", default=None,
                   help="lê a MFT do NTFS para analisar bem mais rápido (volume inteiro; volta ao método clássico se falhar)")
    g.add_argument("--no-mft", dest="mft", action="store_false", help="não usa a leitura da MFT")


def _threads_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--threads", type=int, default=0, metavar="N",
                        help="threads de leitura na análise, 1-%d (0 = automático: %d neste PC)"
                        % (MAX_THREADS, auto_threads()))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="unfrag", description="Unfrag Dark - desfragmentador NTFS com tema escuro.")
    p.add_argument("--version", action="version", version="unfrag-dark " + __version__)
    p.add_argument("--demo", action="store_true", help="usa volumes simulados (não toca em discos reais)")
    sub = p.add_subparsers(dest="cmd")

    g = sub.add_parser("gui", help="abre a interface gráfica")
    g.add_argument("--tray", action="store_true", help="inicia escondido na bandeja do sistema")
    g.set_defaults(fn=cmd_gui)
    st = sub.add_parser("startup", help="liga/desliga o início com o Windows (minimizado na bandeja)")
    st.add_argument("action", choices=["enable", "disable", "status", "repair"])
    st.set_defaults(fn=cmd_startup)
    sub.add_parser("list", help="lista as unidades").set_defaults(fn=cmd_list)

    a = sub.add_parser("analyze", help="analisa a fragmentação (não altera nada)")
    a.add_argument("drive", help="unidade, ex.: C:")
    a.add_argument("--path", help="analisa só uma pasta ou arquivo")
    a.add_argument("--no-recurse", action="store_true")
    _threads_arg(a)
    _mft_arg(a)
    a.set_defaults(fn=cmd_analyze)

    d = sub.add_parser("defrag", help="desfragmenta")
    d.add_argument("drive")
    d.add_argument("--mode", choices=["defrag", "quick", "freespace"], default="defrag",
                   help="defrag = completo; quick = rápido; freespace = também consolida o espaço livre")
    d.add_argument("--path", help="desfragmenta só uma pasta ou arquivo")
    d.add_argument("--no-recurse", action="store_true")
    d.add_argument("--move-large", type=int, default=0, metavar="MB",
                   help="move arquivos maiores que MB para o fim da unidade")
    d.add_argument("--move-ext", default="", help="extensões para mover ao fim, ex.: .iso,.vhdx")
    d.add_argument("--min-frag", type=float, default=0.0, metavar="PCT",
                   help="só desfragmenta se a fragmentação for pelo menos PCT%%")
    d.add_argument("--force-ssd", action="store_true",
                   help="desfragmenta mesmo sendo SSD (não recomendado: use o comando trim)")
    d.add_argument("--skip-battery", action="store_true", help="não executa se estiver na bateria")
    d.add_argument("--exclude", action="append", metavar="PROC.EXE",
                   help="não executa se este processo estiver rodando (repetível)")
    d.add_argument("--shutdown", action="store_true", help="desliga o PC ao terminar")
    d.add_argument("--full-rescan", action="store_true",
                   help="ao final, reanalisa o volume inteiro (padrão: relê só os arquivos movidos)")
    _threads_arg(d)
    _mft_arg(d)
    d.add_argument("--notify", action="store_true", help="mostra um aviso do Windows ao terminar (usado pelas tarefas agendadas)")
    d.set_defaults(fn=cmd_defrag)

    t = sub.add_parser("trim", help="otimiza um SSD (TRIM do espaço livre), a manutenção certa para SSD")
    t.add_argument("drive", help="unidade, ex.: C:")
    t.add_argument("--skip-battery", action="store_true", help="não executa se estiver na bateria")
    t.add_argument("--exclude", action="append", metavar="PROC.EXE",
                   help="não executa se este processo estiver rodando (repetível)")
    t.add_argument("--shutdown", action="store_true", help="desliga o PC ao terminar")
    t.add_argument("--notify", action="store_true", help="mostra um aviso do Windows ao terminar (usado pelas tarefas agendadas)")
    t.set_defaults(fn=cmd_trim)

    h = sub.add_parser("health", help="saúde dos discos: estado, temperatura, tempo ligado e S.M.A.R.T.")
    h.add_argument("--attributes", "-a", action="store_true", help="mostra também a tabela de atributos S.M.A.R.T.")
    h.add_argument("--json", action="store_true", help="saída em JSON (para scripts)")
    h.set_defaults(fn=cmd_health)

    s = sub.add_parser("schedule", help="cria/remove tarefa agendada (Windows)")
    s.add_argument("action", choices=["create", "delete"])
    s.add_argument("drive")
    s.add_argument("--frequency", choices=list(scheduler.FREQUENCIES), default="semanal",
                   help="inicialização = ao ligar o Windows, antes de os programas abrirem arquivos")
    s.add_argument("--time", default="03:00", help="HH:MM")
    s.add_argument("--mode", choices=list(scheduler.MODES), default="quick",
                   help="trim = otimização de SSD (use em SSD no lugar da desfragmentação)")
    s.add_argument("--move-large", type=int, default=0)
    _threads_arg(s)
    s.add_argument("--dry-run", action="store_true", help="só mostra o comando do schtasks")
    s.set_defaults(fn=cmd_schedule)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    # UnfragDark.exe não tem console: sem isto, qualquer escrita de progresso derrubava a tarefa agendada
    for stream in ("stdout", "stderr"):
        if getattr(sys, stream) is None:
            setattr(sys, stream, open(os.devnull, "w", encoding="utf-8"))
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        args = parser.parse_args((argv or []) + ["gui"])
    try:
        return args.fn(args)
    except (OSError, ValueError) as exc:  # mensagem clara em vez de um traceback
        print("\nErro: %s" % exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
