"""Validação em um Windows de verdade (roda no CI do GitHub: NTFS real, como administrador).

1. Análise clássica x leitura da MFT: mesmo volume, comparação arquivo a arquivo (extents idênticos?)
   e tempo de cada método.
2. Desfragmentação real de uma pasta de teste com arquivos fragmentados de propósito (conteúdo
   conferido por hash antes e depois).
3. Tarefa agendada de início com o Windows (criar / consultar / apagar), verificação de versão e aviso.
4. Detecção de SSD, TRIM real (`defrag /L`), recusa de caminhos de outra unidade, caminho com mais de
   260 caracteres e as checagens de unidade da linha de comando.
5. Janela de verdade: maximizar, esconder (bandeja), restaurar, sair e abrir de novo têm de manter a janela
   maximizada.
6. Saúde dos discos: o PowerShell/WMI de verdade (discos, S.M.A.R.T., temperatura, horas ligado) e o
   formato da resposta.

Os resultados saem no log e como anotações (::notice / ::error), para serem lidos pela API do GitHub."""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import threading
import time
import tempfile
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from unfrag import startup, updater  # noqa: E402
from unfrag.backends import open_volume  # noqa: E402
from unfrag.backends.windows import is_admin  # noqa: E402
from unfrag.engine import Engine, Options  # noqa: E402

LETTER = os.environ.get("VALIDATE_DRIVE", "C")
TESTDIR = None
FAILURES = []
SUMMARY = []


def esc(msg: str) -> str:
    return msg.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


def notice(title: str, msg: str) -> None:
    """Só registra e imprime: o GitHub limita as anotações (10 por passo), então o resumo sai todo junto no fim."""
    print("%s: %s" % (title, msg), flush=True)
    SUMMARY.append("%s: %s" % (title, msg))


def fail(title: str, msg: str) -> None:
    print("::error title=%s::%s" % (title, esc(msg)), flush=True)
    FAILURES.append("%s: %s" % (title, msg))


_STEP = {"name": "", "start": 0}


def group(name: str) -> None:
    print("::group::%s" % name, flush=True)
    _STEP["name"], _STEP["start"] = name, len(SUMMARY)


def endgroup() -> None:
    """Publica as linhas da etapa assim que ela termina (assim, se uma etapa travar, as anteriores já saíram)."""
    lines = SUMMARY[_STEP["start"]:]
    print("::endgroup::", flush=True)
    print("::notice title=%s::%s" % (esc(_STEP["name"]), esc("\n".join(l[:700] for l in lines))), flush=True)


def make_fragmented_files(n: int = 12, rounds: int = 60, chunk: int = 64 * 1024) -> dict:
    """Escreve n arquivos em revezamento (anexando um pedaço de cada vez): o NTFS intercala os clusters."""
    os.makedirs(TESTDIR, exist_ok=True)
    handles = [open(os.path.join(TESTDIR, "frag%02d.bin" % i), "wb", buffering=0) for i in range(n)]
    digests = [hashlib.sha256() for _ in range(n)]
    for r in range(rounds):
        for i, fh in enumerate(handles):
            data = bytes([(i * 31 + r) % 251]) * chunk
            fh.write(data)
            os.fsync(fh.fileno())
            digests[i].update(data)
    for fh in handles:
        fh.close()
    return {os.path.join(TESTDIR, "frag%02d.bin" % i): d.hexdigest() for i, d in enumerate(digests)}


def sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def ext_key(info) -> tuple:
    return tuple((e.vcn, e.lcn, e.length) for e in info.extents)


def analyze(use_mft: bool, root=None):
    vol = open_volume(LETTER, demo=False)
    vol.threads = 0
    vol.use_mft = use_mft
    try:
        eng = Engine(vol)
        t = time.perf_counter()
        res = eng.analyze(root, True)
        dt = time.perf_counter() - t
        return eng, res, dt, getattr(vol, "mft_used", False), getattr(vol, "mft_error", None)
    finally:
        vol.close()


def step_compare() -> None:
    group("1. Análise clássica x MFT (volume inteiro)")
    try:
        files = make_fragmented_files()
        notice("Pasta de teste", "%d arquivos criados em %s" % (len(files), TESTDIR))
        eng_c, res_c, t_c, _used, _err = analyze(False)
        eng_m, res_m, t_m, used, err = analyze(True)
        notice("Tempo da análise (volume %s:)" % LETTER,
               "clássico %.1f s | MFT %.1f s (%.1fx) | MFT usada: %s%s" % (
                   t_c, t_m, t_c / max(t_m, 0.001), used, "" if used else " (motivo: %s)" % err))
        notice("Totais", "clássico: %d arquivos, %d fragmentados, %d fragmentos | MFT: %d arquivos, %d fragmentados, %d fragmentos" % (
            res_c.files, res_c.fragmented_files, res_c.fragments, res_m.files, res_m.fragmented_files, res_m.fragments))
        if not used:
            fail("MFT não foi usada", str(err))
            return
        fc = {p.lower(): f for p, f in eng_c.files.items()}
        fm = {p.lower(): f for p, f in eng_m.files.items()}
        only_c = sorted(set(fc) - set(fm))
        only_m = sorted(set(fm) - set(fc))
        common = set(fc) & set(fm)
        mism = sorted(p for p in common if ext_key(fc[p]) != ext_key(fm[p]))
        notice("Comparação", "em comum: %d | só no clássico: %d | só na MFT: %d | extents diferentes: %d" % (
            len(common), len(only_c), len(only_m), len(mism)))
        for title, lst in (("só no clássico", only_c), ("só na MFT", only_m)):
            if lst:
                notice("Amostra " + title, "\n".join(lst[:25]))
        if mism:
            lines = ["%s\n   clássico=%s\n   MFT=%s" % (p, ext_key(fc[p])[:6], ext_key(fm[p])[:6]) for p in mism[:12]]
            notice("Amostra extents diferentes", "\n".join(lines))
        # a pasta de teste foi criada antes das duas análises e não mudou: tem que ser idêntica
        pref = TESTDIR.lower() + "\\"
        in_c = {p: ext_key(f) for p, f in fc.items() if p.startswith(pref)}
        in_m = {p: ext_key(f) for p, f in fm.items() if p.startswith(pref)}
        frag = sum(1 for k in in_c.values() if len(k) > 1)
        notice("Pasta de teste", "%d arquivos; %d com mais de 1 extent (fragmentados)" % (len(in_c), frag))
        if in_c != in_m:
            fail("Pasta de teste difere entre clássico e MFT", "clássico=%s\nMFT=%s" % (
                {k[-12:]: v[:4] for k, v in in_c.items()}, {k[-12:]: v[:4] for k, v in in_m.items()}))
        elif not in_c:
            fail("Pasta de teste vazia", "nenhum arquivo da pasta de teste apareceu na análise")
        total = max(1, len(common))
        if len(mism) / total > 0.01:
            fail("Muitos extents diferentes", "%.2f%% dos arquivos em comum" % (100.0 * len(mism) / total))
        if (len(only_c) + len(only_m)) / max(1, len(fc)) > 0.05:
            fail("Muitos arquivos só em um método", "clássico=%d MFT=%d" % (len(only_c), len(only_m)))
    except Exception:
        fail("Comparação falhou com exceção", traceback.format_exc()[-1500:])
    finally:
        endgroup()


def step_defrag() -> None:
    group("2. Desfragmentação real da pasta de teste")
    try:
        before_hash = {os.path.join(TESTDIR, n): sha(os.path.join(TESTDIR, n)) for n in os.listdir(TESTDIR)}
        eng0, res0, _t, _u, _e = analyze(False, TESTDIR)
        f0 = {p.lower(): len(ext_key(f)) for p, f in eng0.files.items()}
        vol = open_volume(LETTER, demo=False)
        vol.threads = 0
        try:
            rep = Engine(vol).defragment(Options(mode="defrag", root=TESTDIR, force_ssd=True))
        finally:
            vol.close()
        notice("Desfragmentação", "desfragmentados=%d | falhas=%d | ignorados=%d | clusters movidos=%d | tempo=%.1fs" % (
            rep.defragmented, len(rep.failed), len(rep.skipped), rep.clusters_moved, rep.seconds))
        if rep.failed:
            fail("Falhas na desfragmentação", "\n".join("%s: %s" % x for x in rep.failed[:10]))
        eng1, res1, _t, _u, _e = analyze(False, TESTDIR)
        f1 = {p.lower(): len(ext_key(f)) for p, f in eng1.files.items()}
        notice("Fragmentos na pasta de teste", "antes=%d depois=%d (arquivos fragmentados: %d -> %d)" % (
            sum(f0.values()), sum(f1.values()), sum(1 for v in f0.values() if v > 1), sum(1 for v in f1.values() if v > 1)))
        if sum(f1.values()) > sum(f0.values()):
            fail("A desfragmentação aumentou os fragmentos", "%d -> %d" % (sum(f0.values()), sum(f1.values())))
        bad = [os.path.basename(p) for p, h in before_hash.items() if sha(p) != h]
        if bad:
            fail("CONTEÚDO ALTERADO pela desfragmentação", ", ".join(bad))
        else:
            notice("Integridade", "o conteúdo (SHA-256) dos %d arquivos continua idêntico" % len(before_hash))
    except Exception:
        fail("Desfragmentação falhou com exceção", traceback.format_exc()[-1500:])
    finally:
        endgroup()


def step_misc() -> None:
    group("3. Tarefa de início, atualização e aviso")
    try:
        err = startup.enable([sys.executable, "-m", "unfrag", "gui", "--tray"])
        on = startup.is_enabled()
        notice("Início com o Windows", "criar: %s | consulta após criar: %s" % (err or "ok", on))
        if err or not on:
            fail("Tarefa de início não foi criada", str(err))
        err = startup.disable()
        off = not startup.is_enabled()
        notice("Início com o Windows", "apagar: %s | consulta após apagar (ausente): %s" % (err or "ok", off))
        if err or not off:
            fail("Tarefa de início não foi apagada", str(err))
    except Exception:
        fail("Teste da tarefa de início falhou", traceback.format_exc()[-1500:])
    try:
        kind, tag, url = updater.status("0.0.1")
        notice("Verificação de atualização", "%s %s %s" % (kind, tag, url))
        if kind != "newer":
            fail("Verificação de versão não funcionou", "%s %s" % (kind, tag))
    except Exception:
        fail("Verificação de versão falhou", traceback.format_exc()[-1500:])
    try:
        from unfrag import notify
        t = time.perf_counter()
        ok = notify.toast("Teste de notificação do Unfrag Dark (CI)", seconds=2.0)
        notice("Aviso do Windows (toast)", "resultado=%s em %.1fs (sem sessão gráfica no CI, False é esperado)" % (ok, time.perf_counter() - t))
    except Exception:
        notice("Aviso do Windows (toast)", "exceção (esperada no CI):\n" + traceback.format_exc()[-500:])
    finally:
        endgroup()


def step_ssd_trim() -> None:
    group("4. SSD, TRIM e validação de caminho")
    try:
        import types

        from unfrag import cli

        vol = open_volume(LETTER, demo=False)
        try:
            notice("Tipo de mídia", "is_ssd=%r | supports_trim=%r" % (vol.is_ssd, vol.supports_trim))
            other = "Z" if LETTER.upper() != "Z" else "Y"
            try:
                list(vol.iter_files("%s:\\x" % other, True))
                fail("Caminho de outra unidade foi aceito", other)
            except ValueError as exc:
                notice("Caminho de outra unidade", "recusado: %s" % exc)
            try:
                list(vol.iter_files("%s:\\unfrag_nao_existe_%d" % (LETTER, os.getpid()), True))
                fail("Caminho inexistente foi aceito", "")
            except FileNotFoundError as exc:
                notice("Caminho inexistente", "recusado: %s" % exc)
            # caminho com mais de 260 caracteres (precisa do prefixo \\?\ para existir)
            deep = os.path.join(TESTDIR, *["pasta_com_nome_bem_longo_%02d" % i for i in range(12)])
            deep_file = os.path.join(deep, "arquivo_profundo.bin")
            try:
                os.makedirs("\\\\?\\" + deep, exist_ok=True)
                with open("\\\\?\\" + deep_file, "wb") as fh:
                    fh.write(os.urandom(64 * 1024))
                info = vol.get_file(deep_file)
                notice("Caminho longo", "%d caracteres | get_file achou: %s | extents=%s" % (
                    len(deep_file), info is not None, len(info.extents) if info else "-"))
                if info is None:
                    fail("get_file falhou em caminho longo", deep_file)
            finally:
                shutil.rmtree("\\\\?\\" + os.path.join(TESTDIR, "pasta_com_nome_bem_longo_00"), ignore_errors=True)
            # checagens de unidade da linha de comando
            ok = cli._drive_problem(types.SimpleNamespace(demo=False, drive="%s:" % LETTER))
            bad = cli._drive_problem(types.SimpleNamespace(demo=False, drive="Q:"))
            notice("CLI: unidade válida", "problema=%r (esperado: None)" % ok)
            notice("CLI: unidade inexistente", "problema=%r" % bad)
            if ok is not None:
                fail("A unidade de teste foi recusada pela CLI", str(ok))
            if not bad:
                fail("Unidade inexistente não foi recusada pela CLI", "")
            # TRIM de verdade (o runner pode ser HDD virtual: então o motor recusa)
            from unfrag.engine import TrimNotApplicable
            eng = Engine(vol)
            timer = threading.Timer(600, eng.cancel.set)  # nunca prende o CI: cancela o TRIM após 10 min
            timer.start()
            try:
                rep = eng.trim()
                notice("TRIM", "trimmed=%s | cancelado=%s | falhas=%s | notas=%s | %.1fs" % (
                    rep.trimmed, rep.cancelled, rep.failed, rep.notes, rep.seconds))
            except TrimNotApplicable as exc:
                notice("TRIM", "não se aplica: %s" % exc)
            finally:
                timer.cancel()
        finally:
            vol.close()
    except Exception:
        fail("Etapa de SSD/TRIM falhou com exceção", traceback.format_exc()[-1500:])
    finally:
        endgroup()


def step_window_state() -> None:
    group("5. Janela: maximizada, bandeja e reabertura")
    try:
        import tempfile
        import tkinter as tk

        os.environ["APPDATA"] = tempfile.mkdtemp()  # configurações isoladas
        os.environ["UNFRAG_TRAY"] = "0"
        from unfrag import gui, system

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            notice("Janela", "sem sessão gráfica no CI (%s): etapa pulada" % exc)
            return

        def settle(sec: float = 0.6) -> None:
            end = time.time() + sec
            while time.time() < end:
                root.update()
                time.sleep(0.05)

        notice("Monitores", "área virtual=%s | monitor do ponto (100,100)=%r" % (
            gui._virtual_screen(root), gui._monitor_of(100, 100)))
        app = gui.App(root, demo=True)
        settle(1.0)
        import ctypes
        u = ctypes.WinDLL("user32")
        u.GetAncestor.restype = ctypes.c_void_p
        u.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        u.SendMessageW.restype = ctypes.c_void_p
        big = u.SendMessageW(u.GetAncestor(ctypes.c_void_p(root.winfo_id()), 2), 0x7F, 1, 0)  # WM_GETICON
        notice("Ícone grande", "definido=%s" % bool(big))
        if not big:
            fail("O ícone grande da janela não foi definido", "")
        root.state("zoomed")
        settle()
        notice("Maximizada", "state=%s | _is_zoomed=%s | app._zoomed=%s" % (root.state(), gui._is_zoomed(root), app._zoomed))
        if not (gui._is_zoomed(root) and app._zoomed):
            fail("Janela maximizada não foi detectada", "state=%s" % root.state())
        # "fechar para a bandeja": esconde; depois um salvamento adiado, como o de 1,5 s depois de mexer na janela
        root.withdraw()
        app._hidden = True
        settle()
        app._persist()
        saved = system.load_settings().get("window", {})
        notice("Escondida na bandeja", "state=%s | salvo: zoomed=%s" % (root.state(), saved.get("zoomed")))
        if not saved.get("zoomed"):
            fail("Estado maximizado perdido ao esconder", str(saved))
        app.restore()  # abrir pelo ícone da bandeja
        settle()
        notice("Restaurada da bandeja", "state=%s | _is_zoomed=%s" % (root.state(), gui._is_zoomed(root)))
        if not gui._is_zoomed(root):
            fail("Janela voltou em modo janela ao abrir da bandeja", "state=%s" % root.state())
        app.quit_app()
        saved = system.load_settings().get("window", {})
        notice("Fechada de vez", "salvo: zoomed=%s w=%s h=%s x=%s y=%s" % tuple(
            saved.get(k) for k in ("zoomed", "w", "h", "x", "y")))
        if not saved.get("zoomed"):
            fail("Estado maximizado perdido ao fechar", str(saved))
        root2 = tk.Tk()
        app2 = gui.App(root2, demo=True)
        end = time.time() + 1.5
        while time.time() < end:
            root2.update()
            time.sleep(0.05)
        notice("Reaberta", "state=%s | _is_zoomed=%s" % (root2.state(), gui._is_zoomed(root2)))
        if not gui._is_zoomed(root2):
            fail("Programa reabriu em modo janela", "state=%s" % root2.state())
        app2.quit_app()
    except Exception:
        fail("Etapa da janela falhou com exceção", traceback.format_exc()[-1500:])
    finally:
        endgroup()


def step_health() -> None:
    group("6. Saúde dos discos (PowerShell e WMI)")
    try:
        from unfrag import health

        t0 = time.time()
        rep = health.collect()
        notice("Leitura", "%.1f s | discos=%d | erro=%r | nota=%r" % (time.time() - t0, len(rep.disks), rep.error, rep.note))
        for d in rep.disks:
            notice("Disco %d" % d.number, (
                "%s | %s | %s | unidades=%s | saúde do Windows=%s/%s | estado=%s %s | temp=%s | horas=%s | "
                "ciclos=%s | desgaste=%s | erros=%s/%s | S.M.A.R.T.=%d atributos | prevê falha=%s | série=%s | firmware=%s") % (
                d.model, d.kind_label, d.size, d.letters, d.health, d.operational, health.STATUS_LABEL[d.status],
                d.reasons, d.temperature, d.power_on_hours, d.power_cycles, d.wear, d.read_errors, d.write_errors,
                len(d.attrs), d.predict_failure, d.serial, d.firmware))
        code, out, err = health._run_powershell(health.PS_SCRIPT)
        notice("PowerShell bruto", "código=%s | stderr=%s | saída=%s" % (code, err.strip()[:300], out[:1800]))
        if rep.error:
            fail("A leitura de saúde dos discos falhou", rep.error)
        if not rep.disks:
            fail("Nenhum disco físico foi listado", rep.note)
    except Exception:
        fail("Etapa de saúde dos discos falhou com exceção", traceback.format_exc()[-1500:])
    finally:
        endgroup()


def main() -> int:
    notice("Ambiente", "Python %s | administrador: %s | unidade %s:" % (sys.version.split()[0], is_admin(), LETTER))
    if not is_admin():
        fail("Sem administrador", "a validação precisa de administrador")
        return 1
    global TESTDIR
    TESTDIR = tempfile.mkdtemp(prefix="unfrag_validate_", dir="%s:\\" % LETTER)
    notice("Pasta isolada", TESTDIR)
    step_compare()
    if os.path.isdir(TESTDIR):
        step_defrag()
    step_misc()
    step_ssd_trim()
    step_window_state()
    step_health()
    shutil.rmtree(TESTDIR, ignore_errors=True)
    print("\n===== RESUMO =====")
    print("\n".join(SUMMARY))
    if FAILURES:
        print("\n===== FALHAS =====")
        print("\n".join(FAILURES))
        return 1
    print("\nTudo validado.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
