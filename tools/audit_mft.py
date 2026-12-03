"""Auditoria somente-leitura das entradas MFT versus FSCTL_GET_RETRIEVAL_POINTERS.

A enumeração de referência inclui arquivos pequenos, para que os dois métodos comparem
o mesmo escopo. O JSON de saída é gravado no caminho indicado; prefira salvá-lo fora
do volume auditado para manter a coleta da origem sem gravações.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path


def _long(path: str) -> str:
    if path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\" + os.path.abspath(path)


def _signature(extents):
    if extents is None:
        return None
    return [(int(e.vcn), int(e.lcn), int(e.length)) for e in extents]


def _error_record(path: str, operation: str, exc: OSError) -> dict:
    return {
        "path": path,
        "operation": operation,
        "error_type": type(exc).__name__,
        "winerror": getattr(exc, "winerror", None),
        "errno": exc.errno,
        "message": str(exc),
    }


def _walk_all(root: str, errors: list) -> dict:
    """Enumera todos os arquivos não vazios sem seguir diretórios de reanálise.

    Diferentemente do walker de otimização, não elimina arquivos <= um cluster.
    Retorna metadados da primeira fotografia e registra falhas de enumeração/stat.
    """
    found = {}
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            iterator = os.scandir(directory)
        except OSError as exc:
            errors.append(_error_record(directory, "scandir", exc))
            continue
        with iterator:
            for entry in iterator:
                try:
                    st = entry.stat(follow_symlinks=False)
                    attrs = getattr(st, "st_file_attributes", 0)
                    if entry.is_dir(follow_symlinks=False):
                        if attrs & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
                            continue
                        stack.append(entry.path)
                        continue
                    if st.st_size:
                        found[entry.path.casefold()] = (
                            entry.path, st.st_size, attrs,
                            (st.st_size, st.st_mtime_ns, attrs),
                        )
                except OSError as exc:
                    errors.append(_error_record(entry.path, "stat", exc))
    return found


def _is_under_error(path: str, errors: list) -> bool:
    candidate = os.path.normcase(os.path.abspath(path))
    for item in errors:
        if item.get("operation") != "scandir":
            continue
        parent = os.path.normcase(os.path.abspath(item["path"]))
        try:
            if os.path.commonpath((candidate, parent)) == parent:
                return True
        except ValueError:
            continue
    return False


def _classify(left, right, before, after, path, directory_errors, file_errors=None):
    """Classifica sem confundir falha de coleta com divergência entre métodos."""
    file_errors = file_errors or []
    if any(os.path.normcase(os.path.abspath(e["path"])) ==
           os.path.normcase(os.path.abspath(path)) for e in file_errors):
        return "not_compared"
    if before is None or after is None or before != after:
        return "changed_during_audit"
    if _is_under_error(path, directory_errors):
        return "not_compared"
    if left is None:
        return "missing_from_mft"
    if right is None:
        return "missing_from_classic"
    if left[1] != right[1]:
        return "size_mismatch"
    if left[3] is None or right[3] is None:
        return "unavailable_extents"
    if left[3] != right[3]:
        return "extent_mismatch"
    return "match"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compara extents MFT x FSCTL_GET_RETRIEVAL_POINTERS sem modificar arquivos de origem.")
    parser.add_argument("drive", help="Letra do volume NTFS, por exemplo D ou D:")
    parser.add_argument("--output", default="mft-audit.json", help="Arquivo JSON de saída")
    args = parser.parse_args()

    if sys.platform != "win32":
        parser.error("esta auditoria precisa ser executada no Windows")
    try:
        import ctypes
        if not ctypes.windll.shell32.IsUserAnAdmin():
            parser.error("execute o terminal como Administrador")
    except AttributeError:
        parser.error("não foi possível verificar privilégios de administrador")

    from unfrag.backends.windows import WindowsVolume

    letter = args.drive.rstrip(":\\/").upper()
    if len(letter) != 1 or not letter.isalpha():
        parser.error("informe uma única letra de unidade")

    volume = WindowsVolume(letter)
    try:
        root = f"{letter}:\\"
        directory_errors = []
        before_map = _walk_all(root, directory_errors)
        volume.use_mft = True
        mft_entries = volume._mft_entries()
        mft_map = {
            p.casefold(): (p, size, attrs, _signature(extents))
            for p, size, attrs, extents in mft_entries if size
        }

        classic_map = {}
        file_errors = []
        after_errors = []
        after_map = _walk_all(root, after_errors)
        directory_errors.extend(after_errors)
        file_errors.extend(e for e in directory_errors if e.get("operation") == "stat")
        for key, (path, size, attrs, _snapshot_value) in after_map.items():
            info = volume._scan(path, size, attrs)
            if info is None:
                file_errors.append({"path": path, "operation": "scan",
                                    "error_type": "NoFileInfo", "winerror": None,
                                    "errno": None, "message": "consulta não retornou informações"})
                continue
            failure = info.skip or ""
            if failure.startswith(("inacessível:", "erro:")):
                match = re.search(r"(?:erro Win32\\s+|\\[Errno\\s+)(\\d+)", failure, re.IGNORECASE)
                native_code = int(match.group(1)) if match else None
                file_errors.append({"path": path, "operation": "FSCTL_GET_RETRIEVAL_POINTERS",
                                    "error_type": "OSError", "winerror": native_code,
                                    "errno": native_code, "message": failure})
                extents = None
            else:
                extents = _signature(info.extents)
            classic_map[key] = (path, info.size, attrs, extents)

        rows = []
        counts = {}
        keys = sorted(set(mft_map) | set(classic_map) | set(before_map) | set(after_map))
        for key in keys:
            left, right = mft_map.get(key), classic_map.get(key)
            prior, later = before_map.get(key), after_map.get(key)
            path = (left or right or prior or later)[0]
            before = prior[3] if prior else None
            after = later[3] if later else None
            status = _classify(left, right, before, after, path, directory_errors, file_errors)
            counts[status] = counts.get(status, 0) + 1
            rows.append({
                "path": path,
                "status": status,
                "mft_size": left[1] if left else None,
                "classic_size": right[1] if right else None,
                "before_stat": before,
                "after_stat": after,
                "mft_extents": left[3] if left else None,
                "classic_extents": right[3] if right else None,
            })

        output = Path(args.output).resolve()
        report = {
            "schema": 2,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "volume": f"{letter}:",
            "read_only": True,
            "source_read_only": True,
            "output_path": str(output),
            "method": "pre-scan snapshot + raw MFT scan + full classic per-file FSCTL_GET_RETRIEVAL_POINTERS",
            "comparison_scope": "all non-empty files; no one-cluster size exclusion; reparse directories are not traversed",
            "counts": counts,
            "total_paths": len(rows),
            "directory_errors": directory_errors,
            "file_errors": file_errors,
            "results": rows,
        }
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "output": str(output),
            "total_paths": len(rows),
            "counts": counts,
            "directory_errors": len(directory_errors),
            "file_errors": len(file_errors),
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        volume.close()


if __name__ == "__main__":
    raise SystemExit(main())
