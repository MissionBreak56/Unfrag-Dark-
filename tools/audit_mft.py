"""Auditoria somente-leitura: compara extents obtidos pela MFT e pelo método clássico do Windows.

Execute em Prompt/PowerShell elevado: python tools/audit_mft.py D --output mft-audit.json
Não move, altera nem desfragmenta arquivos. A comparação pode demorar em volumes grandes.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def _long(path: str) -> str:
    if path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\" + os.path.abspath(path)


def _snapshot(path: str):
    try:
        st = os.stat(_long(path), follow_symlinks=False)
        return (st.st_size, st.st_mtime_ns, getattr(st, "st_file_attributes", 0))
    except OSError:
        return None


def _signature(extents):
    if extents is None:
        return None
    return [(int(e.vcn), int(e.lcn), int(e.length)) for e in extents]


def _json_extents(value):
    return json.dumps(value, separators=(",", ":")) if value is not None else ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Compara extents MFT x FSCTL_GET_RETRIEVAL_POINTERS sem modificar o volume.")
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
        if not volume.use_mft:
            volume.use_mft = True
        mft_entries = volume._mft_entries()
        mft_map = {p.casefold(): (p, size, attrs, ex) for p, size, attrs, ex in mft_entries if size}
        before = {key: _snapshot(item[0]) for key, item in mft_map.items()}

        classic_map = {}
        for path, size, attrs in volume._walk(f"{letter}:\\", True):
            info = volume._scan(path, size, attrs)
            if info is not None:
                classic_map[path.casefold()] = (path, info.size, attrs, info.extents)

        after = {key: _snapshot(item[0]) for key, item in mft_map.items()}
        rows = []
        counts = {}
        for key in sorted(set(mft_map) | set(classic_map)):
            left = mft_map.get(key)
            right = classic_map.get(key)
            path = (left or right)[0]
            if left is None:
                status = "missing_from_mft"
                a = b = None
            elif right is None:
                status = "missing_from_classic"
                a, b = _signature(left[3]), None
            else:
                a, b = _signature(left[3]), _signature(right[3])
                if before.get(key) != after.get(key) or before.get(key) is None or after.get(key) is None:
                    status = "changed_during_audit"
                elif left[1] != right[1]:
                    status = "size_mismatch"
                elif a is None or b is None:
                    status = "unavailable_extents"
                elif a != b:
                    status = "extent_mismatch"
                else:
                    status = "match"
            counts[status] = counts.get(status, 0) + 1
            rows.append({
                "path": path,
                "status": status,
                "mft_size": left[1] if left else None,
                "classic_size": right[1] if right else None,
                "before_stat": before.get(key),
                "after_stat": after.get(key),
                "mft_extents": a,
                "classic_extents": b,
            })

        report = {
            "schema": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "volume": f"{letter}:",
            "read_only": True,
            "method": "raw MFT scan versus classic per-file FSCTL_GET_RETRIEVAL_POINTERS",
            "counts": counts,
            "total_paths": len(rows),
            "results": rows,
        }
        output = Path(args.output).resolve()
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"output": str(output), "total_paths": len(rows), "counts": counts}, ensure_ascii=False, indent=2))
        return 0
    finally:
        volume.close()


if __name__ == "__main__":
    raise SystemExit(main())
