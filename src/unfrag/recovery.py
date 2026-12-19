"""Journal durável para recuperar operações de disco interrompidas.

O journal registra a intenção ANTES de cada bloco de movimentação. Na próxima execução,
o motor não repete movimentos: reanalisa o volume inteiro e reconcilia o estado real.
"""
from __future__ import annotations

import json
import os
import time
from typing import Optional


class RecoveryJournalError(RuntimeError):
    """Journal indisponível ou corrompido; operações de escrita devem parar."""


class OperationJournal:
    SCHEMA = 1
    ACTIVE_STATES = {"running", "recovery_required"}
    TERMINAL_STATES = {"completed", "cancelled", "recovered"}

    def __init__(self, path: str):
        self.path = os.path.abspath(path)

    @classmethod
    def for_backend(cls, backend) -> Optional["OperationJournal"]:
        letter = getattr(backend, "letter", None)
        if not letter:
            return None
        base = (os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
                or os.path.join(os.path.expanduser("~"), ".local", "share"))
        safe_letter = str(letter).rstrip(":\\/").upper()
        if not safe_letter or len(safe_letter) != 1 or not safe_letter.isalpha():
            raise RecoveryJournalError("letra de unidade inválida para o journal de recuperação")
        return cls(os.path.join(base, "UnfragDark", "recovery", safe_letter + ".json"))

    def _read(self) -> Optional[dict]:
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError) as exc:
            raise RecoveryJournalError("não foi possível ler o journal de recuperação: %s" % exc) from exc
        if (not isinstance(data, dict) or data.get("schema") != self.SCHEMA
                or data.get("state") not in self.ACTIVE_STATES | self.TERMINAL_STATES
                or not isinstance(data.get("volume"), str)):
            raise RecoveryJournalError("journal de recuperação inválido; preserve o arquivo e verifique o disco")
        pending = data.get("pending_chunk")
        if pending is not None and not isinstance(pending, dict):
            raise RecoveryJournalError("journal contém um checkpoint inválido")
        return data

    def pending(self) -> Optional[dict]:
        """Devolve uma execução incompleta, sem alterar o journal."""
        data = self._read()
        if data and data["state"] in self.ACTIVE_STATES:
            return data
        return None

    def _write(self, data: dict) -> None:
        directory = os.path.dirname(self.path)
        tmp = self.path + ".tmp"
        try:
            os.makedirs(directory, exist_ok=True)
            with open(tmp, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(data, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            if os.name != "nt":
                try:
                    fd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                except OSError:
                    pass
        except OSError as exc:
            raise RecoveryJournalError("não foi possível gravar o journal de recuperação: %s" % exc) from exc

    def start(self, volume: str, mode: str) -> None:
        now = time.time()
        self._write({
            "schema": self.SCHEMA, "volume": volume, "mode": mode, "state": "running",
            "started_at": now, "updated_at": now, "completed_chunks": 0, "pending_chunk": None,
        })

    def before_chunk(self, path: str, vcn: int, target_lcn: int, count: int) -> None:
        data = self._read()
        if not data or data.get("state") not in self.ACTIVE_STATES:
            raise RecoveryJournalError("journal ausente antes de movimentar dados")
        data["state"] = "running"
        data["pending_chunk"] = {
            "path": path, "vcn": int(vcn), "target_lcn": int(target_lcn),
            "count": int(count), "started_at": time.time(),
        }
        data["updated_at"] = time.time()
        self._write(data)

    def after_chunk(self) -> None:
        data = self._read()
        if not data or data.get("state") not in self.ACTIVE_STATES or not data.get("pending_chunk"):
            raise RecoveryJournalError("checkpoint de movimentação não encontrado")
        data["completed_chunks"] = int(data.get("completed_chunks", 0)) + 1
        data["last_completed_chunk"] = data["pending_chunk"]
        data["pending_chunk"] = None
        data["updated_at"] = time.time()
        self._write(data)

    def reconcile(self, note: str = "") -> None:
        """Limpa uma intenção ambígua somente depois de uma releitura bem-sucedida do volume."""
        data = self._read()
        if not data or data.get("state") not in self.ACTIVE_STATES:
            raise RecoveryJournalError("não há operação ativa para reconciliar")
        data["pending_chunk"] = None
        data["last_reconciled_at"] = time.time()
        if note:
            data["reconciliation"] = str(note)[:500]
        data["updated_at"] = time.time()
        self._write(data)

    def mark_recovery_required(self, error: str = "") -> None:
        data = self._read()
        if not data or data.get("state") not in self.ACTIVE_STATES:
            return
        data["state"] = "recovery_required"
        data["error"] = str(error)[:1000]
        data["updated_at"] = time.time()
        self._write(data)

    def finish(self, state: str = "completed") -> None:
        if state not in self.TERMINAL_STATES:
            raise ValueError("estado final de journal inválido: %s" % state)
        data = self._read()
        if not data:
            return
        data["state"] = state
        data["pending_chunk"] = None
        data["finished_at"] = time.time()
        data["updated_at"] = time.time()
        self._write(data)
