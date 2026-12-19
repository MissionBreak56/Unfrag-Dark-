import pytest

from unfrag.backends.fake import FakeVolume
from unfrag.engine import Engine, Options
from unfrag.recovery import OperationJournal, RecoveryJournalError


def test_journal_persists_intent_before_and_after_each_chunk(tmp_path):
    journal = OperationJournal(str(tmp_path / "C.json"))
    journal.start("C:", "defrag")
    journal.before_chunk("C:\\file.bin", 0, 100, 2)

    pending = journal.pending()
    assert pending["state"] == "running"
    assert pending["pending_chunk"]["target_lcn"] == 100

    journal.after_chunk()
    pending = journal.pending()
    assert pending["pending_chunk"] is None
    assert pending["completed_chunks"] == 1


def test_corrupt_journal_fails_closed(tmp_path):
    path = tmp_path / "C.json"
    path.write_text("{broken", encoding="utf-8")
    journal = OperationJournal(str(path))
    with pytest.raises(RecoveryJournalError, match="journal"):
        journal.pending()


def test_interrupted_move_is_reconciled_without_replaying_previous_chunk(tmp_path):
    volume = FakeVolume(100)
    volume.add_file("C:\\fragmented.bin", [10, 11, 20, 21])
    journal = OperationJournal(str(tmp_path / "C.json"))
    original_move = volume.move_clusters
    calls = []

    def move_then_crash(path, vcn, lcn, count):
        original_move(path, vcn, lcn, count)
        calls.append((vcn, lcn, count))
        if len(calls) == 1:
            raise SystemExit("simulated power loss")

    volume.move_clusters = move_then_crash
    interrupted = Engine(volume, chunk=2, journal=journal)
    with pytest.raises(SystemExit, match="simulated power loss"):
        interrupted.defragment(Options())

    assert journal.pending()["state"] == "recovery_required"
    assert journal.pending()["pending_chunk"] is not None
    volume.check_invariants()
    first_layout = list(volume.files["C:\\fragmented.bin"])

    volume.move_clusters = original_move
    recovered = Engine(volume, chunk=2, journal=journal)
    report = recovered.defragment(Options())
    assert any("operação anterior foi interrompida" in note for note in report.notes)
    assert volume.files["C:\\fragmented.bin"] != first_layout
    assert journal.pending() is None
    assert journal._read()["state"] == "completed"
    volume.check_invariants()
