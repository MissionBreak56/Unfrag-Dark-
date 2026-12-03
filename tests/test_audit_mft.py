import errno
import importlib.util
from pathlib import Path

_audit_path = Path(__file__).resolve().parents[1] / "tools" / "audit_mft.py"
_audit_spec = importlib.util.spec_from_file_location("audit_mft", _audit_path)
_audit_module = importlib.util.module_from_spec(_audit_spec)
_audit_spec.loader.exec_module(_audit_module)
_classify = _audit_module._classify
_is_under_error = _audit_module._is_under_error
_walk_all = _audit_module._walk_all


def test_walk_all_includes_small_and_large_files(tmp_path):
    small = tmp_path / "small.txt"
    large = tmp_path / "large.bin"
    small.write_bytes(b"x")
    large.write_bytes(b"x" * 8192)
    errors = []

    found = _walk_all(str(tmp_path), errors)

    assert {row[0] for row in found.values()} == {str(small), str(large)}
    assert not errors


def test_walk_all_records_directory_enumeration_errors(monkeypatch, tmp_path):
    import os

    original = os.scandir

    def failing(path):
        if os.fspath(path) == str(tmp_path):
            raise PermissionError(errno.EACCES, "access denied", str(path))
        return original(path)

    monkeypatch.setattr(os, "scandir", failing)
    errors = []
    assert _walk_all(str(tmp_path), errors) == {}
    assert errors[0]["operation"] == "scandir"
    assert errors[0]["errno"] == errno.EACCES


def test_classify_requires_stable_before_and_after_snapshot():
    stable = (1024, 100, 0)
    changed = (2048, 200, 0)
    left = ("C:\\a.bin", 1024, 0, [(0, 10, 1)])
    right = ("C:\\a.bin", 1024, 0, [(0, 10, 1)])

    assert _classify(left, right, stable, changed, "C:\\a.bin", []) == "changed_during_audit"
    assert _classify(left, right, stable, stable, "C:\\a.bin", []) == "match"


def test_classify_preserves_unavailable_extents_and_size_mismatch():
    stable = (1024, 100, 0)
    left = ("C:\\a.bin", 1024, 0, None)
    right = ("C:\\a.bin", 1024, 0, [(0, 10, 1)])
    assert _classify(left, right, stable, stable, "C:\\a.bin", []) == "unavailable_extents"

    right = ("C:\\a.bin", 2048, 0, [(0, 10, 1)])
    assert _classify(left, right, stable, stable, "C:\\a.bin", []) == "size_mismatch"


def test_missing_path_under_failed_directory_is_not_compared(tmp_path):
    private = tmp_path / "private"
    public = tmp_path / "public"
    errors = [{"path": str(private), "operation": "scandir"}]
    assert _is_under_error(str(private / "a.bin"), errors)
    assert not _is_under_error(str(public / "a.bin"), errors)
    stable = (1024, 100, 0)
    assert _classify(None, None, stable, stable, str(private / "a.bin"), errors) == "not_compared"


def test_file_query_failure_is_not_reported_as_missing_from_classic():
    stable = (1024, 100, 0)
    left = ("C:\\a.bin", 1024, 0, [(0, 10, 1)])
    errors = [{"path": "C:\\a.bin", "operation": "FSCTL_GET_RETRIEVAL_POINTERS"}]
    assert _classify(left, None, stable, stable, "C:\\a.bin", [], errors) == "not_compared"
