"""Tests for etabs_mcp.etabs_client.{backup,oplog,metrics} (work item 1C).

Pure file I/O and state-directory tests — no ETABS, no comtypes, never touches
host %LOCALAPPDATA% (isolated via ETABS_MCP_STATE_DIR autouse fixture).
"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

import etabs_mcp
from etabs_mcp.etabs_client import backup, metrics, oplog
from etabs_mcp.etabs_client.errors import (
    ApiCallError,
    BackupError,
    ComTimeoutError,
    EtabsError,
    InstanceSelectionRequiredError,
    InvalidApiValueError,
    ModelLockedError,
    ModelNotLockedError,
    PartialWriteError,
    RestoreError,
    WorkerBusyError,
    WrongModelError,
)
from etabs_mcp.etabs_client.results import Outcome, WaitStatus


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Force every test to use an isolated temporary state dir, clean backup stat cache, and default metrics state."""
    state = tmp_path / "state"
    monkeypatch.setenv("ETABS_MCP_STATE_DIR", str(state))
    monkeypatch.delenv("ETABS_MCP_METRICS", raising=False)
    backup._clear_stat_cache()
    yield state
    backup._clear_stat_cache()


def _write_model(path: Path, data: bytes) -> None:
    """Write model bytes while ensuring mtime_ns advances even on coarse filesystem ticks."""
    prev_mtime_ns = path.stat().st_mtime_ns if path.exists() else None
    path.write_bytes(data)
    if prev_mtime_ns is not None:
        st = path.stat()
        if st.st_mtime_ns <= prev_mtime_ns:
            os.utime(path, ns=(st.st_atime_ns, prev_mtime_ns + 1_000_000))


def _assert_iso_with_offset(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    assert dt.tzinfo is not None and dt.utcoffset() is not None, f"missing timezone offset: {value!r}"
    return dt


def _jsonl_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.jsonl"))


# ---------------------------------------------------------------------------
# 1. backup.py
# ---------------------------------------------------------------------------


def test_sha256_file_multi_chunk_and_errors(tmp_path: Path) -> None:
    payload = (b"ETABS-MODEL-BLOCK-" * 65_536) + b"tail-bytes-12345"
    assert len(payload) > 1024 * 1024  # > 1 MiB to exercise multi-chunk reading

    model = tmp_path / "Large.EDB"
    model.write_bytes(payload)

    expected = hashlib.sha256(payload).hexdigest()
    digest = backup.sha256_file(str(model))
    assert digest == expected
    assert digest == digest.lower() and len(digest) == 64

    with pytest.raises(BackupError):
        backup.sha256_file(str(tmp_path / "missing.EDB"))

    with pytest.raises(BackupError):
        backup.sha256_file(str(tmp_path))

    with pytest.raises(BackupError):
        backup.sha256_file("")


def test_backup_model_creates_copy_record_and_preserves_original(tmp_path: Path) -> None:
    model = tmp_path / "TowerA.EDB"
    original_bytes = b"saved-edb-content-v1"
    model.write_bytes(original_bytes)

    stale_mtime = 1_577_836_800  # 2020-01-01T00:00:00Z
    os.utime(model, (stale_mtime, stale_mtime))
    stat_before = model.stat()

    op_id = "20261206-153012-0001abcd"
    rec = backup.backup_model(str(model), op_id)

    assert isinstance(rec, backup.BackupRecord)
    assert rec.reused is False
    assert rec.note == backup.NOTE_DISK_STATE_ONLY
    assert rec.source_path == str(model)
    assert rec.operation_id == op_id
    assert rec.size_bytes == len(original_bytes)
    assert rec.backup_disk_sha256 == hashlib.sha256(original_bytes).hexdigest()
    _assert_iso_with_offset(rec.created_at)

    backup_path = Path(rec.backup_path)
    assert backup_path.parent == tmp_path / backup.BACKUP_DIR_NAME
    assert re.fullmatch(
        rf"TowerA_\d{{8}}-\d{{6}}_{re.escape(op_id)}\.edb",
        backup_path.name,
    )
    assert backup_path.is_file()
    assert backup_path.read_bytes() == original_bytes
    assert backup_path.stat().st_mtime > stale_mtime

    # Original file is never modified or overwritten
    assert model.read_bytes() == original_bytes
    assert model.stat().st_mtime_ns == stat_before.st_mtime_ns

    as_dict = rec.to_dict()
    assert as_dict["backup_path"] == rec.backup_path
    assert as_dict["reused"] is False
    assert as_dict["note"] == backup.NOTE_DISK_STATE_ONLY


def test_backup_model_dedup_reuses_identical_hash(tmp_path: Path) -> None:
    model = tmp_path / "Dedup.EDB"
    model.write_bytes(b"identical-disk-state")

    first = backup.backup_model(str(model), "op-001")
    second = backup.backup_model(str(model), "op-002")

    assert first.reused is False
    assert second.reused is True
    assert second.backup_path == first.backup_path
    assert second.backup_disk_sha256 == first.backup_disk_sha256
    assert second.size_bytes == first.size_bytes
    _assert_iso_with_offset(second.created_at)
    assert second.operation_id == first.operation_id
    assert second.note == backup.NOTE_DISK_STATE_ONLY

    backup_dir = tmp_path / backup.BACKUP_DIR_NAME
    edb_files = list(backup_dir.glob("*.edb"))
    assert len(edb_files) == 1
    assert edb_files[0] == Path(first.backup_path)


def test_backup_model_modified_and_same_second_latest_ordering(tmp_path: Path) -> None:
    model = tmp_path / "Rapid.EDB"
    assert backup.latest_backup(str(model)) is None

    # Use lexicographically descending operation IDs so same-second ordering
    # must rely on mtime_ns bumping rather than accidentally passing via name sort.
    created: list[backup.BackupRecord] = []
    for idx, op_id in enumerate(("op-9", "op-5", "op-1"), start=1):
        _write_model(model, f"version-{idx}".encode("ascii"))
        rec = backup.backup_model(str(model), op_id)
        assert rec.reused is False
        created.append(rec)

        latest = backup.latest_backup(str(model))
        assert latest is not None
        assert latest.backup_path == rec.backup_path
        assert latest.backup_disk_sha256 == rec.backup_disk_sha256
        assert latest.operation_id == op_id
        assert latest.reused is False
        _assert_iso_with_offset(latest.created_at)

    assert len({r.backup_path for r in created}) == 3

    # Temporary files in _mcp_backups must be ignored by latest_backup
    backup_dir = tmp_path / backup.BACKUP_DIR_NAME
    (backup_dir / ".tmp_Rapid_99999999-235959_fake.edb").write_bytes(b"incomplete")
    latest = backup.latest_backup(str(model))
    assert latest is not None
    assert latest.backup_path == created[-1].backup_path


def test_backup_multiple_models_same_folder_isolated(tmp_path: Path) -> None:
    building = tmp_path / "Building.EDB"
    building_v2 = tmp_path / "Building_v2.EDB"
    building.write_bytes(b"b1-v1")
    building_v2.write_bytes(b"b2-v1")

    # Back up Building_v2 first; Building must still have no latest backup.
    v2_first = backup.backup_model(str(building_v2), "v2-op1")
    assert backup.latest_backup(str(building)) is None
    assert backup.latest_backup(str(building_v2)) is not None

    _write_model(building_v2, b"b2-v2")
    v2_second = backup.backup_model(str(building_v2), "v2-op2")

    b_recs: list[backup.BackupRecord] = []
    for i in range(3):
        _write_model(building, f"b1-rev-{i}".encode("ascii"))
        b_recs.append(backup.backup_model(str(building), f"b1-op{i}"))

    latest_b = backup.latest_backup(str(building))
    latest_v2 = backup.latest_backup(str(building_v2))
    assert latest_b is not None and latest_b.backup_path == b_recs[-1].backup_path
    assert latest_v2 is not None and latest_v2.backup_path == v2_second.backup_path

    # Rotating Building.EDB must never touch Building_v2 backups.
    moved = backup.rotate(str(building), keep=1)
    assert len(moved) == 2
    assert Path(v2_first.backup_path).is_file()
    assert Path(v2_second.backup_path).is_file()
    assert Path(b_recs[-1].backup_path).is_file()
    assert not Path(b_recs[0].backup_path).exists()
    assert not Path(b_recs[1].backup_path).exists()


def test_rotate_moves_to_old_never_deletes_and_avoids_overwrite(tmp_path: Path) -> None:
    model = tmp_path / "Frame.EDB"
    backup_dir = tmp_path / backup.BACKUP_DIR_NAME
    old_dir = backup_dir / backup.OLD_DIR_NAME

    recs: list[backup.BackupRecord] = []
    for i in range(4):
        _write_model(model, f"state-{i}".encode("ascii"))
        recs.append(backup.backup_model(str(model), f"op-{i}", keep=10))

    assert not old_dir.exists()

    moved = backup.rotate(str(model), keep=2)
    assert len(moved) == 2
    assert old_dir.is_dir()
    for dest in moved:
        dest_path = Path(dest)
        assert dest_path.parent == old_dir
        assert dest_path.is_file()

    # Two newest stay in _mcp_backups; two older were moved, never deleted.
    assert Path(recs[2].backup_path).is_file()
    assert Path(recs[3].backup_path).is_file()
    assert not Path(recs[0].backup_path).exists()
    assert not Path(recs[1].backup_path).exists()
    assert len(list(old_dir.glob("*.edb"))) == 2

    # Pre-seed a filename collision in _old/ for recs[2] and rotate to keep=0.
    collision_name = Path(recs[2].backup_path).name
    existing_old = old_dir / collision_name
    existing_old.write_bytes(b"pre-existing-archive-do-not-overwrite")

    moved_rest = backup.rotate(str(model), keep=0)
    assert len(moved_rest) == 2
    assert existing_old.read_bytes() == b"pre-existing-archive-do-not-overwrite"

    # The collided backup was disambiguated instead of overwriting existing_old.
    moved_paths = [Path(p) for p in moved_rest]
    assert all(p.parent == old_dir and p.is_file() for p in moved_paths)
    assert existing_old not in moved_paths
    moved_contents = {p.read_bytes() for p in moved_paths}
    assert moved_contents == {b"state-2", b"state-3"}

    # latest_backup ignores _old/
    assert backup.latest_backup(str(model)) is None


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "(Untitled)",
        "(Untitled-1)",
    ],
)
def test_backup_model_rejects_invalid_model_paths(bad_path: str) -> None:
    with pytest.raises(BackupError):
        backup.backup_model(bad_path, "op-1")


def test_backup_model_rejects_missing_dir_and_dollar_et(tmp_path: Path) -> None:
    with pytest.raises(BackupError):
        backup.backup_model(str(tmp_path / "never_saved.EDB"), "op-1")

    with pytest.raises(BackupError):
        backup.backup_model(str(tmp_path), "op-1")

    dollar_et = tmp_path / "Model.$et"
    dollar_et.write_bytes(b"text-backup")
    with pytest.raises(BackupError):
        backup.backup_model(str(dollar_et), "op-1")

    dollar_et_upper = tmp_path / "MODEL.$ET"
    dollar_et_upper.write_bytes(b"text-backup")
    with pytest.raises(BackupError):
        backup.backup_model(str(dollar_et_upper), "op-1")


@pytest.mark.parametrize(
    "bad_op_id",
    [
        "",
        "   ",
        "../bad",
        "..\\bad",
        "dir/op",
        "dir\\op",
        "op with space",
        "op:1",
        "op*1",
        "op?1",
    ],
)
def test_backup_model_rejects_invalid_operation_id(tmp_path: Path, bad_op_id: str) -> None:
    model = tmp_path / "Valid.EDB"
    model.write_bytes(b"data")
    with pytest.raises(BackupError):
        backup.backup_model(str(model), bad_op_id)


def test_backup_and_rotate_keep_validation(tmp_path: Path) -> None:
    model = tmp_path / "KeepCheck.EDB"
    model.write_bytes(b"data")

    for bad_keep in (0, -1, False, True):
        with pytest.raises(BackupError):
            backup.backup_model(str(model), "op-1", keep=bad_keep)  # type: ignore[arg-type]

    for bad_rotate_keep in (-1, -5, False, True):
        with pytest.raises(BackupError):
            backup.rotate(str(model), keep=bad_rotate_keep)  # type: ignore[arg-type]


def test_backup_copy_io_failure_leaves_no_temp_or_corrupt_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = tmp_path / "Atomic.EDB"
    model.write_bytes(b"important-model-bytes")

    def _fail_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError("simulated disk full during atomic replace")

    monkeypatch.setattr(os, "replace", _fail_replace)

    with pytest.raises(BackupError):
        backup.backup_model(str(model), "op-fail")

    backup_dir = tmp_path / backup.BACKUP_DIR_NAME
    if backup_dir.exists():
        assert list(backup_dir.glob(".tmp_*")) == []
        assert list(backup_dir.glob("*.edb")) == []
    assert model.read_bytes() == b"important-model-bytes"


def test_backup_stat_cache_hit_skips_source_and_backup_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = tmp_path / "StatCache.EDB"
    payload = b"cached-model-bytes-v1"
    model.write_bytes(payload)

    first = backup.backup_model(str(model), "op-001")
    assert first.reused is False
    sidecar = Path(f"{first.backup_path}.sha256")
    assert sidecar.is_file()
    assert sidecar.read_text(encoding="utf-8") == f"{first.backup_disk_sha256}\n"

    opened_paths: list[str] = []
    real_open = builtins.open

    def _counting_open(file, *args, **kwargs):
        opened_paths.append(os.fspath(file))
        return real_open(file, *args, **kwargs)

    def _forbid_sha256(path: str) -> str:
        raise AssertionError(f"sha256_file should not be called on stat-cache hit: {path}")

    monkeypatch.setattr(backup, "sha256_file", _forbid_sha256)
    monkeypatch.setattr(builtins, "open", _counting_open)

    second = backup.backup_model(str(model), "op-002")
    assert second.reused is True
    assert second.backup_path == first.backup_path
    assert second.backup_disk_sha256 == first.backup_disk_sha256
    assert second.size_bytes == first.size_bytes
    assert second.operation_id == first.operation_id
    assert opened_paths == []

    # Alternate path spelling (forward slashes / lowercase on Windows) still hits the stat cache.
    alt_spelling = str(model).replace("\\", "/")
    if os.name == "nt":
        alt_spelling = alt_spelling.lower()
    third = backup.backup_model(alt_spelling, "op-003")
    assert third.reused is True
    assert os.path.normcase(os.path.abspath(third.backup_path)) == os.path.normcase(
        os.path.abspath(first.backup_path)
    )
    assert opened_paths == []


def test_backup_stat_cache_invalidates_on_mtime_size_removal_or_newer_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = tmp_path / "Invalidate.EDB"
    model.write_bytes(b"same-content-12345")

    first = backup.backup_model(str(model), "op-001")
    assert first.reused is False

    # 1. mtime changes with identical content -> stat cache misses, hashes source once,
    #    reads sidecar without hashing backup, reuses backup, and repopulates stat cache.
    st = model.stat()
    os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

    hashed: list[str] = []
    real_sha256 = backup.sha256_file

    def _spy_sha256(path: str) -> str:
        hashed.append(os.path.normcase(os.path.abspath(path)))
        return real_sha256(path)

    monkeypatch.setattr(backup, "sha256_file", _spy_sha256)
    reused_after_touch = backup.backup_model(str(model), "op-002")
    assert reused_after_touch.reused is True
    assert reused_after_touch.backup_path == first.backup_path
    assert hashed == [os.path.normcase(os.path.abspath(str(model)))]

    # Stat cache is warm again for the new mtime -> zero hashing on next call.
    hashed.clear()
    reused_cached = backup.backup_model(str(model), "op-003")
    assert reused_cached.reused is True
    assert hashed == []

    # 2. Size changes (even if mtime_ns is forcibly restored to the cached value!) -> cache misses.
    prev_mtime_ns = model.stat().st_mtime_ns
    model.write_bytes(b"different-size-payload-999999")
    os.utime(model, ns=(st.st_atime_ns, prev_mtime_ns))
    resized = backup.backup_model(str(model), "op-004")
    assert resized.reused is False
    assert resized.backup_path != first.backup_path
    assert hashed == []  # different-size path uses single-pass copy+hash

    # 3. Cached backup removed (archived via rotate(keep=0)) -> cache misses even if source unchanged.
    backup.rotate(str(model), keep=0)
    recreated = backup.backup_model(str(model), "op-005")
    assert recreated.reused is False
    assert Path(recreated.backup_path).is_file()

    # 4. A newer backup appears externally -> cached backup is no longer latest_backup -> cache misses.
    backup_dir = tmp_path / backup.BACKUP_DIR_NAME
    external = backup_dir / "Invalidate_20991231-235959_external.edb"
    external.write_bytes(b"external-different-content")
    after_external = backup.backup_model(str(model), "op-006")
    assert after_external.reused is False
    assert after_external.backup_path != recreated.backup_path
    assert after_external.backup_path != str(external)


def test_backup_sidecar_reuse_backfill_and_corrupt_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = tmp_path / "Sidecar.EDB"
    payload = b"sidecar-payload-abcdef"
    model.write_bytes(payload)
    expected_hash = hashlib.sha256(payload).hexdigest()

    first = backup.backup_model(str(model), "op-001")
    backup_path = Path(first.backup_path)
    sidecar_path = Path(f"{first.backup_path}.sha256")
    assert sidecar_path.is_file()
    assert sidecar_path.read_bytes() == f"{expected_hash}\n".encode("utf-8")

    # Simulate fresh process (cold in-memory stat cache): latest_backup and backup_model
    # must read the .sha256 sidecar instead of re-hashing the backup .edb file.
    backup._clear_stat_cache()
    opened_for_read: list[str] = []
    hashed_paths: list[str] = []
    real_open = builtins.open
    real_sha256 = backup.sha256_file

    def _spy_open(file, mode="r", *args, **kwargs):
        if "r" in mode:
            opened_for_read.append(os.path.normcase(os.path.abspath(os.fspath(file))))
        return real_open(file, mode, *args, **kwargs)

    def _spy_sha256(path: str) -> str:
        hashed_paths.append(os.path.normcase(os.path.abspath(path)))
        return real_sha256(path)

    monkeypatch.setattr(builtins, "open", _spy_open)
    monkeypatch.setattr(backup, "sha256_file", _spy_sha256)

    norm_backup = os.path.normcase(os.path.abspath(str(backup_path)))
    norm_sidecar = os.path.normcase(os.path.abspath(str(sidecar_path)))
    norm_model = os.path.normcase(os.path.abspath(str(model)))

    latest = backup.latest_backup(str(model))
    assert latest is not None
    assert latest.backup_disk_sha256 == expected_hash
    assert hashed_paths == []
    assert norm_backup not in opened_for_read
    assert norm_sidecar in opened_for_read

    opened_for_read.clear()
    reused = backup.backup_model(str(model), "op-002")
    assert reused.reused is True
    assert reused.backup_path == str(backup_path)
    assert hashed_paths == [norm_model]
    assert norm_backup not in opened_for_read
    assert norm_sidecar in opened_for_read

    # Missing sidecar -> computes sha256_file(latest_backup) and backfills .sha256.
    sidecar_path.unlink()
    backup._clear_stat_cache()
    hashed_paths.clear()
    latest_after_delete = backup.latest_backup(str(model))
    assert latest_after_delete is not None
    assert latest_after_delete.backup_disk_sha256 == expected_hash
    assert hashed_paths == [norm_backup]
    assert sidecar_path.is_file()
    assert sidecar_path.read_text(encoding="utf-8").strip() == expected_hash

    # Corrupt sidecar (bad text and invalid UTF-8/ASCII bytes) -> recomputes and repairs sidecar.
    for corrupt_bytes in (b"not-a-valid-sha256\n", b"\xff\xfe\x00corrupt"):
        sidecar_path.write_bytes(corrupt_bytes)
        backup._clear_stat_cache()
        hashed_paths.clear()
        reused_repaired = backup.backup_model(str(model), "op-003")
        assert reused_repaired.reused is True
        assert reused_repaired.backup_disk_sha256 == expected_hash
        assert hashed_paths == [norm_model, norm_backup]
        assert sidecar_path.read_text(encoding="utf-8").strip() == expected_hash


def test_backup_sidecar_write_failure_cleans_up_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = tmp_path / "SidecarFail.EDB"
    model.write_bytes(b"payload-for-sidecar-fail")

    real_replace = os.replace
    calls = {"count": 0}

    def _fail_second_replace(src, dst):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("simulated failure replacing sidecar")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_second_replace)
    with pytest.raises(BackupError):
        backup.backup_model(str(model), "op-fail-sidecar")

    backup_dir = tmp_path / backup.BACKUP_DIR_NAME
    assert list(backup_dir.glob(".tmp_*")) == []
    # Never delete an already-committed .edb backup.
    assert len(list(backup_dir.glob("*.edb"))) == 1


def test_backup_different_size_uses_single_pass_copy_and_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = tmp_path / "SinglePass.EDB"
    v1 = b"short-v1"
    model.write_bytes(v1)

    norm_model = os.path.normcase(os.path.abspath(str(model)))
    opened_reads: list[str] = []
    real_open = builtins.open

    def _spy_open(file, mode="r", *args, **kwargs):
        if "r" in mode:
            opened_reads.append(os.path.normcase(os.path.abspath(os.fspath(file))))
        return real_open(file, mode, *args, **kwargs)

    def _forbid_sha256(path: str) -> str:
        raise AssertionError(f"sha256_file must not be called for no-latest or different-size copy: {path}")

    monkeypatch.setattr(builtins, "open", _spy_open)
    monkeypatch.setattr(backup, "sha256_file", _forbid_sha256)

    # First-ever backup: single pass over source, zero sha256_file calls.
    first = backup.backup_model(str(model), "op-001")
    assert first.reused is False
    assert first.backup_disk_sha256 == hashlib.sha256(v1).hexdigest()
    assert opened_reads == [norm_model]
    assert Path(f"{first.backup_path}.sha256").read_text(encoding="utf-8").strip() == first.backup_disk_sha256

    # Different-size modification: skips reading latest backup & sidecar, single pass over source.
    v2 = b"much-longer-model-content-version-2" * 10
    _write_model(model, v2)
    opened_reads.clear()

    second = backup.backup_model(str(model), "op-002")
    assert second.reused is False
    assert second.backup_path != first.backup_path
    assert second.size_bytes == len(v2)
    assert second.backup_disk_sha256 == hashlib.sha256(v2).hexdigest()
    assert opened_reads == [norm_model]
    assert Path(f"{second.backup_path}.sha256").read_text(encoding="utf-8").strip() == second.backup_disk_sha256


def test_backup_same_size_different_content_replaces_without_rehashing_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = tmp_path / "SameSizeDiff.EDB"
    model.write_bytes(b"aaaa1111")
    first = backup.backup_model(str(model), "op-001")

    _write_model(model, b"bbbb2222")
    hashed: list[str] = []
    real_sha256 = backup.sha256_file

    def _spy_sha256(path: str) -> str:
        hashed.append(os.path.normcase(os.path.abspath(path)))
        return real_sha256(path)

    monkeypatch.setattr(backup, "sha256_file", _spy_sha256)
    second = backup.backup_model(str(model), "op-002")
    assert second.reused is False
    assert second.backup_path != first.backup_path
    assert second.backup_disk_sha256 == hashlib.sha256(b"bbbb2222").hexdigest()
    assert hashed == [os.path.normcase(os.path.abspath(str(model)))]
    assert Path(f"{second.backup_path}.sha256").read_text(encoding="utf-8").strip() == second.backup_disk_sha256


def test_backup_list_and_latest_ignore_sidecar_files(tmp_path: Path) -> None:
    model = tmp_path / "IgnoreSidecar.EDB"
    model.write_bytes(b"model-data")
    rec = backup.backup_model(str(model), "op-001")

    backup_dir = tmp_path / backup.BACKUP_DIR_NAME
    # Add an orphan newer-looking .sha256 file with no corresponding .edb.
    orphan_sidecar = backup_dir / "IgnoreSidecar_20991231-235959_orphan.edb.sha256"
    orphan_sidecar.write_text(("a" * 64) + "\n", encoding="utf-8")

    entries = backup._list_backups(backup_dir, "IgnoreSidecar")
    assert [e.path for e in entries] == [Path(rec.backup_path)]

    latest = backup.latest_backup(str(model))
    assert latest is not None
    assert latest.backup_path == rec.backup_path

    # Removing the real .edb leaves only .sha256 files -> no backups reported.
    Path(rec.backup_path).unlink()
    assert backup._list_backups(backup_dir, "IgnoreSidecar") == []
    assert backup.latest_backup(str(model)) is None


def test_rotate_moves_sidecars_together_including_collision_rename_and_legacy_without_sidecar(
    tmp_path: Path,
) -> None:
    model = tmp_path / "RotateSidecar.EDB"
    backup_dir = tmp_path / backup.BACKUP_DIR_NAME
    old_dir = backup_dir / backup.OLD_DIR_NAME

    recs: list[backup.BackupRecord] = []
    for i in range(4):
        _write_model(model, f"payload-{i}".encode("ascii"))
        recs.append(backup.backup_model(str(model), f"op-{i}", keep=10))

    # Delete sidecar on recs[0] to ensure legacy backups without .sha256 still rotate cleanly.
    Path(f"{recs[0].backup_path}.sha256").unlink()

    moved = backup.rotate(str(model), keep=2)
    assert len(moved) == 2
    moved_paths = [Path(p) for p in moved]
    assert all(p.suffix.lower() == ".edb" for p in moved_paths)

    # recs[1] moved along with its .sha256 sidecar; original sidecar removed from _mcp_backups.
    r1_name = Path(recs[1].backup_path).name
    assert (old_dir / r1_name).is_file()
    assert (old_dir / f"{r1_name}.sha256").is_file()
    assert (old_dir / f"{r1_name}.sha256").read_text(encoding="utf-8").strip() == recs[1].backup_disk_sha256
    assert not Path(f"{recs[1].backup_path}.sha256").exists()

    # Pre-seed collision in _old/ for recs[2] (.edb and .edb.sha256) and sidecar-only collision for recs[3].
    r2_path = Path(recs[2].backup_path)
    (old_dir / r2_path.name).write_bytes(b"existing-archive-edb")
    (old_dir / f"{r2_path.name}.sha256").write_text("existing-archive-sha\n", encoding="utf-8")

    r3_path = Path(recs[3].backup_path)
    (old_dir / f"{r3_path.name}.sha256").write_text("existing-orphan-sha\n", encoding="utf-8")

    moved_rest = backup.rotate(str(model), keep=0)
    assert len(moved_rest) == 2

    # Pre-existing files in _old/ were never overwritten.
    assert (old_dir / r2_path.name).read_bytes() == b"existing-archive-edb"
    assert (old_dir / f"{r2_path.name}.sha256").read_text(encoding="utf-8") == "existing-archive-sha\n"
    assert (old_dir / f"{r3_path.name}.sha256").read_text(encoding="utf-8") == "existing-orphan-sha\n"

    # Both recs[2] and recs[3] got _1 suffix on BOTH .edb and .edb.sha256!
    r2_renamed = old_dir / f"{r2_path.stem}_1{r2_path.suffix}"
    r2_renamed_sha = Path(f"{r2_renamed}.sha256")
    assert r2_renamed.is_file()
    assert r2_renamed.read_bytes() == b"payload-2"
    assert r2_renamed_sha.is_file()
    assert r2_renamed_sha.read_text(encoding="utf-8").strip() == recs[2].backup_disk_sha256

    r3_renamed = old_dir / f"{r3_path.stem}_1{r3_path.suffix}"
    r3_renamed_sha = Path(f"{r3_renamed}.sha256")
    assert r3_renamed.is_file()
    assert r3_renamed.read_bytes() == b"payload-3"
    assert r3_renamed_sha.is_file()
    assert r3_renamed_sha.read_text(encoding="utf-8").strip() == recs[3].backup_disk_sha256

    # Nothing left in _mcp_backups/ for this model.
    assert list(backup_dir.glob("*.edb")) == []
    assert list(backup_dir.glob("*.sha256")) == []


# ---------------------------------------------------------------------------
# 2. oplog.py
# ---------------------------------------------------------------------------


def test_oplog_state_dir_env_and_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "custom_state"
    monkeypatch.setenv("ETABS_MCP_STATE_DIR", str(custom))
    assert oplog.state_dir() == custom

    fake_local = tmp_path / "fake_localappdata"
    monkeypatch.delenv("ETABS_MCP_STATE_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    assert oplog.state_dir() == fake_local / "etabs-mcp"

    monkeypatch.setenv("ETABS_MCP_STATE_DIR", "   ")
    assert oplog.state_dir() == fake_local / "etabs-mcp"

    monkeypatch.delenv("ETABS_MCP_STATE_DIR", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert oplog.state_dir() == Path.home() / ".local" / "share" / "etabs-mcp"


def test_oplog_new_operation_id_unique_and_sortable_in_burst() -> None:
    ids = [oplog.new_operation_id() for _ in range(50)]
    assert len(set(ids)) == len(ids)
    assert ids == sorted(ids)
    assert all(a < b for a, b in zip(ids, ids[1:]))
    for op_id in ids:
        assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]+", op_id)


def test_oplog_start_writes_jsonl_and_unfinished_is_unknown(tmp_path: Path) -> None:
    op_id = oplog.new_operation_id()
    oplog.start(
        op_id,
        action="apply_plan",
        pid=9876,
        model_path="C:/Projects/Tower.EDB",
        plan_id="plan-42",
        standards_version="ACI318-19",
    )

    oplog_dir = tmp_path / "state" / "oplog"
    files = _jsonl_files(oplog_dir)
    assert len(files) == 1
    assert re.fullmatch(r"\d{6}\.jsonl", files[0].name)

    raw_lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 1
    row = json.loads(raw_lines[0])
    assert row["event"] == "start"
    assert row["operation_id"] == op_id
    assert row["outcome"] == Outcome.UNKNOWN.value
    assert row["wait_status"] is None
    assert row["server_version"] == etabs_mcp.__version__
    assert row["pid"] == 9876
    assert row["model_path"] == "C:/Projects/Tower.EDB"
    assert row["action"] == "apply_plan"
    assert row["plan_id"] == "plan-42"
    assert row["standards_version"] == "ACI318-19"
    _assert_iso_with_offset(row["started_at"])

    # Unfinished start (simulating crash or hang) appears in read_recent as UNKNOWN.
    recent = oplog.read_recent(5)
    assert len(recent) == 1
    rec = recent[0]
    assert "event" not in rec
    assert rec["operation_id"] == op_id
    assert rec["outcome"] == "UNKNOWN"
    assert rec["wait_status"] is None
    assert rec["finished_at"] is None
    assert rec["plan_id"] == "plan-42"
    assert rec["standards_version"] == "ACI318-19"


def test_oplog_start_finish_merge_order_limit_and_edge_cases() -> None:
    # Missing directory -> []
    assert oplog.read_recent(5) == []
    assert oplog.read_recent(0) == []
    assert oplog.read_recent(-1) == []

    op1 = oplog.new_operation_id()
    oplog.start(op1, action="add_frames", pid=10, model_path="C:/m.EDB", plan_id="p1")
    oplog.finish(
        op1,
        wait_status=WaitStatus.COMPLETED,
        outcome=Outcome.SUCCESS,
        backup_path="C:/_mcp_backups/m_1.edb",
        affected_ids=["B1", "B2"],
    )

    op2 = oplog.new_operation_id()
    oplog.start(op2, action="delete_frames", pid=10, model_path="C:/m.EDB", plan_id="p2")
    oplog.finish(op2, wait_status=WaitStatus.COMPLETED, outcome=Outcome.FAILED, error_type="ModelLockedError")

    op3 = oplog.new_operation_id()
    oplog.start(op3, action="run_analysis", pid=10, model_path="C:/m.EDB", plan_id="p3")

    assert oplog.read_recent(0) == []
    assert oplog.read_recent(-5) == []

    top2 = oplog.read_recent(2)
    assert [r["operation_id"] for r in top2] == [op3, op2]
    assert all("event" not in r for r in top2)
    assert top2[0]["outcome"] == "UNKNOWN"
    assert top2[0]["finished_at"] is None
    assert top2[1]["outcome"] == "FAILED"
    assert top2[1]["wait_status"] == "COMPLETED"
    assert top2[1]["error_type"] == "ModelLockedError"
    _assert_iso_with_offset(top2[1]["finished_at"])

    all_recs = oplog.read_recent(10)
    assert [r["operation_id"] for r in all_recs] == [op3, op2, op1]
    first_op = all_recs[2]
    assert first_op["action"] == "add_frames"
    assert first_op["plan_id"] == "p1"
    assert first_op["wait_status"] == "COMPLETED"
    assert first_op["outcome"] == "SUCCESS"
    assert first_op["backup_path"] == "C:/_mcp_backups/m_1.edb"
    assert first_op["affected_ids"] == ["B1", "B2"]
    assert "event" not in first_op


def test_oplog_month_boundary_merge(tmp_path: Path) -> None:
    oplog_dir = tmp_path / "state" / "oplog"
    oplog_dir.mkdir(parents=True, exist_ok=True)

    op_id = "20261130-235958-0001cafe"
    start_row = {
        "event": "start",
        "operation_id": op_id,
        "started_at": "2026-11-30T23:59:58+07:00",
        "server_version": etabs_mcp.__version__,
        "action": "run_analysis",
        "pid": 555,
        "model_path": "C:/Models/MonthSpan.EDB",
        "wait_status": None,
        "outcome": "UNKNOWN",
        "plan_id": "plan-nov",
    }
    finish_row = {
        "event": "finish",
        "operation_id": op_id,
        "finished_at": "2026-12-01T00:00:15+07:00",
        "server_version": etabs_mcp.__version__,
        "wait_status": "COMPLETED",
        "outcome": "SUCCESS",
        "backup_path": "C:/Models/_mcp_backups/MonthSpan.edb",
    }
    (oplog_dir / "202611.jsonl").write_text(json.dumps(start_row) + "\n", encoding="utf-8")
    (oplog_dir / "202612.jsonl").write_text(json.dumps(finish_row) + "\n", encoding="utf-8")

    recent = oplog.read_recent(5)
    assert len(recent) == 1
    rec = recent[0]
    assert "event" not in rec
    assert rec["operation_id"] == op_id
    assert rec["started_at"] == "2026-11-30T23:59:58+07:00"
    assert rec["finished_at"] == "2026-12-01T00:00:15+07:00"
    assert rec["action"] == "run_analysis"
    assert rec["plan_id"] == "plan-nov"
    assert rec["wait_status"] == "COMPLETED"
    assert rec["outcome"] == "SUCCESS"
    assert rec["backup_path"] == "C:/Models/_mcp_backups/MonthSpan.edb"


def test_oplog_tolerates_corrupted_jsonl_lines(tmp_path: Path) -> None:
    oplog_dir = tmp_path / "state" / "oplog"
    oplog_dir.mkdir(parents=True, exist_ok=True)

    valid_start = json.dumps(
        {
            "event": "start",
            "operation_id": "20261206-100000-0001aaaa",
            "started_at": "2026-12-06T10:00:00+07:00",
            "server_version": etabs_mcp.__version__,
            "action": "add_frames",
            "pid": 1,
            "model_path": "C:/m.EDB",
            "wait_status": None,
            "outcome": "UNKNOWN",
        }
    )
    valid_finish = json.dumps(
        {
            "event": "finish",
            "operation_id": "20261206-100000-0001aaaa",
            "finished_at": "2026-12-06T10:00:02+07:00",
            "server_version": etabs_mcp.__version__,
            "wait_status": "COMPLETED",
            "outcome": "SUCCESS",
        }
    )
    corrupted_content = "\n".join(
        [
            valid_start,
            '{"event": "start", "operation_id": "truncated-line',
            "",
            "[1, 2, 3]",
            valid_finish,
            "not json at all",
        ]
    ) + "\n"
    (oplog_dir / "202612.jsonl").write_text(corrupted_content, encoding="utf-8")

    recent = oplog.read_recent(5)
    assert len(recent) == 1
    assert recent[0]["operation_id"] == "20261206-100000-0001aaaa"
    assert recent[0]["outcome"] == "SUCCESS"
    assert recent[0]["wait_status"] == "COMPLETED"


def test_oplog_classify_exception_and_review_item_1_behavior() -> None:
    # write_started is a required keyword-only parameter.
    with pytest.raises(TypeError):
        oplog.classify_exception(ApiCallError("FrameObj.AddByCoord", 1))  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        oplog.classify_exception(ApiCallError("FrameObj.AddByCoord", 1), True)  # type: ignore[misc]

    # 1B Review Item #1: WorkerBusyError (queued/not started, nothing changed)
    # MUST map to (WaitStatus.COMPLETED, Outcome.FAILED) — NOT TIMEOUT, NOT UNKNOWN — regardless of write_started.
    busy_exc = WorkerBusyError(
        "ETABS COM worker is still busy; this operation was not started and nothing was changed."
    )
    ws_busy, oc_busy = oplog.classify_exception(busy_exc, write_started=False)
    assert (ws_busy, oc_busy) == (WaitStatus.COMPLETED, Outcome.FAILED)
    assert oplog.classify_exception(busy_exc, write_started=True) == (
        WaitStatus.COMPLETED,
        Outcome.FAILED,
    )

    op_busy = oplog.new_operation_id()
    oplog.start(op_busy, action="add_frames", pid=77, model_path="C:/m.EDB")
    oplog.finish(op_busy, wait_status=ws_busy, outcome=oc_busy, error_type=type(busy_exc).__name__)

    busy_rec = oplog.read_recent(1)[0]
    assert busy_rec["operation_id"] == op_busy
    assert busy_rec["wait_status"] == "COMPLETED"
    assert busy_rec["outcome"] == "FAILED"
    assert busy_rec["error_type"] == "WorkerBusyError"

    # ComTimeoutError (started, still running) -> (TIMEOUT, UNKNOWN) always, followed by a
    # later second finish() once the shielded COM call completes -> (TIMEOUT, SUCCESS).
    op_timeout = oplog.new_operation_id()
    timeout_exc = ComTimeoutError("run_analysis", 60, operation_id=op_timeout)
    ws_to, oc_to = oplog.classify_exception(timeout_exc, write_started=True)
    assert (ws_to, oc_to) == (WaitStatus.TIMEOUT, Outcome.UNKNOWN)
    assert oplog.classify_exception(timeout_exc, write_started=False) == (
        WaitStatus.TIMEOUT,
        Outcome.UNKNOWN,
    )

    oplog.start(op_timeout, action="run_analysis", pid=77, model_path="C:/m.EDB")
    oplog.finish(op_timeout, wait_status=ws_to, outcome=oc_to, error_type=type(timeout_exc).__name__)

    timed_out_rec = oplog.read_recent(1)[0]
    assert timed_out_rec["operation_id"] == op_timeout
    assert timed_out_rec["wait_status"] == "TIMEOUT"
    assert timed_out_rec["outcome"] == "UNKNOWN"
    assert timed_out_rec["error_type"] == "ComTimeoutError"

    oplog.finish(
        op_timeout,
        wait_status=WaitStatus.TIMEOUT,
        outcome=Outcome.SUCCESS,
        completed_after_timeout=True,
    )
    all_after = oplog.read_recent(10)
    assert len(all_after) == 2
    resolved_rec = all_after[0]
    assert resolved_rec["operation_id"] == op_timeout
    assert resolved_rec["action"] == "run_analysis"
    assert resolved_rec["wait_status"] == "TIMEOUT"
    assert resolved_rec["outcome"] == "SUCCESS"
    assert resolved_rec["completed_after_timeout"] is True

    # PartialWriteError and RestoreError keep their explicit outcomes regardless of write_started.
    for started in (False, True):
        assert oplog.classify_exception(
            PartialWriteError("add_frames", done=["1"], failed_index=1, cause="ret 1", rolled_back=False),
            write_started=started,
        ) == (WaitStatus.COMPLETED, Outcome.PARTIAL)
        assert oplog.classify_exception(
            PartialWriteError("add_frames", done=["1"], failed_index=1, cause="ret 1", rolled_back=True),
            write_started=started,
        ) == (WaitStatus.COMPLETED, Outcome.ROLLED_BACK)
        assert oplog.classify_exception(
            RestoreError("present units", "ret 1", change_applied=True),
            write_started=started,
        ) == (WaitStatus.COMPLETED, Outcome.SUCCESS)
        assert oplog.classify_exception(
            RestoreError("present units", "ret 1", change_applied=False),
            write_started=started,
        ) == (WaitStatus.COMPLETED, Outcome.FAILED)

    # All other exceptions: write_started=False -> (COMPLETED, FAILED);
    # write_started=True -> (COMPLETED, UNKNOWN) because partial writes cannot be ruled out.
    class _FakeCOMError(OSError):
        pass

    other_errors: list[BaseException] = [
        ModelLockedError(),
        ModelNotLockedError("not locked"),
        WrongModelError("wrong model"),
        InstanceSelectionRequiredError([100, 200]),
        BackupError("backup failed"),
        InvalidApiValueError("GetPresentUnits_2", -1, "preset"),
        ApiCallError("FrameObj.AddByCoord", 1),
        EtabsError("generic etabs error"),
        _FakeCOMError("RPC_E_SERVERFAULT"),
        RuntimeError("unexpected runtime error"),
        ZeroDivisionError("python bug mid-write"),
        Exception("generic exception"),
    ]
    for exc in other_errors:
        assert oplog.classify_exception(exc, write_started=False) == (
            WaitStatus.COMPLETED,
            Outcome.FAILED,
        ), f"expected FAILED for {type(exc).__name__} with write_started=False"
        assert oplog.classify_exception(exc, write_started=True) == (
            WaitStatus.COMPLETED,
            Outcome.UNKNOWN,
        ), f"expected UNKNOWN for {type(exc).__name__} with write_started=True"


def _make_start_row(op_id: str, started_at: str, action: str = "add_frames", **extra: object) -> dict:
    row: dict = {
        "event": "start",
        "operation_id": op_id,
        "started_at": started_at,
        "server_version": etabs_mcp.__version__,
        "action": action,
        "pid": 100,
        "model_path": "C:/Models/M.EDB",
        "wait_status": None,
        "outcome": "UNKNOWN",
    }
    row.update(extra)
    return row


def _make_finish_row(
    op_id: str,
    finished_at: str,
    *,
    wait_status: str = "COMPLETED",
    outcome: str = "SUCCESS",
    **extra: object,
) -> dict:
    row: dict = {
        "event": "finish",
        "operation_id": op_id,
        "finished_at": finished_at,
        "server_version": etabs_mcp.__version__,
        "wait_status": wait_status,
        "outcome": outcome,
    }
    row.update(extra)
    return row


def _reference_full_forward_read_recent(oplog_dir: Path, n: int) -> list[dict]:
    """Reference implementation matching the original full-forward scan over all monthly JSONL files."""
    if n <= 0 or not oplog_dir.is_dir():
        return []
    ops: dict[str, dict] = {}
    for path in sorted((p for p in oplog_dir.glob("*.jsonl") if p.is_file()), key=lambda p: p.name):
        for raw_line in path.read_bytes().splitlines():
            if not raw_line.strip():
                continue
            try:
                item = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(item, dict):
                continue
            op_id = item.get("operation_id")
            if not isinstance(op_id, str) or not op_id.strip():
                continue
            oplog._apply_oplog_record(ops, op_id.strip(), item)
    return list(reversed(ops.values()))[:n]


def test_oplog_read_recent_stops_early_without_opening_older_months(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oplog_dir = tmp_path / "state" / "oplog"
    oplog_dir.mkdir(parents=True, exist_ok=True)

    month_payloads = {
        "202609.jsonl": [
            _make_start_row("op-1", "2026-09-10T10:00:00+07:00"),
            _make_finish_row("op-1", "2026-09-10T10:00:05+07:00"),
        ],
        "202610.jsonl": [
            _make_start_row("op-2", "2026-10-10T10:00:00+07:00"),
            _make_finish_row("op-2", "2026-10-10T10:00:05+07:00"),
            _make_start_row("op-3", "2026-10-12T10:00:00+07:00"),
            _make_finish_row("op-3", "2026-10-12T10:00:05+07:00"),
        ],
        "202611.jsonl": [
            _make_start_row("op-4", "2026-11-10T10:00:00+07:00"),
            _make_finish_row("op-4", "2026-11-10T10:00:05+07:00"),
            _make_start_row("op-5", "2026-11-20T10:00:00+07:00"),
            _make_finish_row("op-5", "2026-11-20T10:00:05+07:00"),
        ],
        "202612.jsonl": [
            _make_start_row("op-6", "2026-12-01T10:00:00+07:00"),
            _make_finish_row("op-6", "2026-12-01T10:00:05+07:00"),
            _make_start_row("op-7", "2026-12-02T10:00:00+07:00"),
            _make_finish_row("op-7", "2026-12-02T10:00:05+07:00"),
            _make_start_row("op-8", "2026-12-03T10:00:00+07:00"),
            _make_finish_row("op-8", "2026-12-03T10:00:05+07:00"),
        ],
    }
    for filename, rows in month_payloads.items():
        (oplog_dir / filename).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    opened: list[str] = []
    real_path_open = Path.open

    def _spy_open(self: Path, *args, **kwargs):
        if self.parent == oplog_dir:
            opened.append(self.name)
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _spy_open)

    # Newest month already has 3 started records -> older months are NEVER opened.
    top3 = oplog.read_recent(3)
    assert [r["operation_id"] for r in top3] == ["op-8", "op-7", "op-6"]
    assert opened == ["202612.jsonl"]
    assert top3 == _reference_full_forward_read_recent(oplog_dir, 3)

    # Requesting 4 needs 202612 (3) + 202611 (2) -> stops before 202610 and 202609.
    opened.clear()
    top4 = oplog.read_recent(4)
    assert [r["operation_id"] for r in top4] == ["op-8", "op-7", "op-6", "op-5"]
    assert opened == ["202612.jsonl", "202611.jsonl"]
    assert top4 == _reference_full_forward_read_recent(oplog_dir, 4)

    # Requesting more than total reads all months newest-first and matches full scan.
    opened.clear()
    all_ops = oplog.read_recent(20)
    assert [r["operation_id"] for r in all_ops] == [f"op-{i}" for i in range(8, 0, -1)]
    assert opened == ["202612.jsonl", "202611.jsonl", "202610.jsonl", "202609.jsonl"]
    assert all_ops == _reference_full_forward_read_recent(oplog_dir, 20)


def test_oplog_read_recent_cross_month_late_finish_and_timeout_resolution_equivalence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oplog_dir = tmp_path / "state" / "oplog"
    oplog_dir.mkdir(parents=True, exist_ok=True)

    # op-3 starts in Nov, times out in Nov, and its final TIMEOUT/SUCCESS finish arrives
    # in Dec AFTER op-4 and op-5 have already started and finished!
    (oplog_dir / "202610.jsonl").write_text(
        "\n".join(
            [
                json.dumps(_make_start_row("op-1", "2026-10-30T10:00:00+07:00", plan_id="p1")),
                json.dumps(_make_finish_row("op-1", "2026-10-30T10:00:05+07:00")),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (oplog_dir / "202611.jsonl").write_text(
        "\n".join(
            [
                json.dumps(_make_start_row("op-2", "2026-11-15T10:00:00+07:00", plan_id="p2")),
                json.dumps(_make_finish_row("op-2", "2026-11-15T10:00:05+07:00")),
                json.dumps(_make_start_row("op-3", "2026-11-30T23:55:00+07:00", action="run_analysis", plan_id="p3")),
                json.dumps(
                    _make_finish_row(
                        "op-3",
                        "2026-11-30T23:56:00+07:00",
                        wait_status="TIMEOUT",
                        outcome="UNKNOWN",
                        error_type="ComTimeoutError",
                    )
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (oplog_dir / "202612.jsonl").write_text(
        "\n".join(
            [
                "",
                "not-valid-json",
                json.dumps(_make_start_row("op-4", "2026-12-01T00:01:00+07:00", plan_id="p4")),
                json.dumps(_make_finish_row("op-4", "2026-12-01T00:01:05+07:00")),
                json.dumps(_make_start_row("op-5", "2026-12-01T00:02:00+07:00", plan_id="p5")),
                json.dumps(_make_finish_row("op-5", "2026-12-01T00:02:05+07:00")),
                json.dumps(
                    _make_finish_row(
                        "op-3",
                        "2026-12-01T00:05:00+07:00",
                        wait_status="TIMEOUT",
                        outcome="SUCCESS",
                        completed_after_timeout=True,
                    )
                ),
                '{"event": "start", "operation_id": "broken',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    opened: list[str] = []
    real_path_open = Path.open

    def _spy_open(self: Path, *args, **kwargs):
        if self.parent == oplog_dir:
            opened.append(self.name)
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _spy_open)

    # n=2: stops at 202612.jsonl; late finish(op-3) must NOT displace op-4 or op-5.
    top2 = oplog.read_recent(2)
    assert opened == ["202612.jsonl"]
    assert [r["operation_id"] for r in top2] == ["op-5", "op-4"]
    assert all("event" not in r for r in top2)

    # n=3: opens 202612 and 202611 (NOT 202610) and fully merges op-3 across months + 2 finishes.
    opened.clear()
    top3 = oplog.read_recent(3)
    assert opened == ["202612.jsonl", "202611.jsonl"]
    assert [r["operation_id"] for r in top3] == ["op-5", "op-4", "op-3"]
    op3 = top3[2]
    assert op3["started_at"] == "2026-11-30T23:55:00+07:00"
    assert op3["finished_at"] == "2026-12-01T00:05:00+07:00"
    assert op3["action"] == "run_analysis"
    assert op3["plan_id"] == "p3"
    assert op3["wait_status"] == "TIMEOUT"
    assert op3["outcome"] == "SUCCESS"
    assert op3["error_type"] == "ComTimeoutError"
    assert op3["completed_after_timeout"] is True
    assert "event" not in op3

    # Exact equivalence against full-forward scan for every n from 1..7.
    for n in range(1, 8):
        assert oplog.read_recent(n) == _reference_full_forward_read_recent(oplog_dir, n)


def test_oplog_read_recent_finish_only_newest_month_and_empty_corrupt_months(tmp_path: Path) -> None:
    oplog_dir = tmp_path / "state" / "oplog"
    oplog_dir.mkdir(parents=True, exist_ok=True)

    # 202612 has only a finish for op-2 (0 starts) and duplicate starts for op-3 -> still only 1 started op in 202612;
    # 202611 is corrupt/empty; 202610 holds op-1 and op-2 starts.
    (oplog_dir / "202610.jsonl").write_text(
        "\n".join(
            [
                json.dumps(_make_start_row("op-1", "2026-10-01T10:00:00+07:00")),
                json.dumps(_make_finish_row("op-1", "2026-10-01T10:00:05+07:00")),
                json.dumps(_make_start_row("op-2", "2026-10-31T23:59:50+07:00", action="run_analysis")),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (oplog_dir / "202611.jsonl").write_text("\nnot-json\n[1, 2]\n", encoding="utf-8")
    (oplog_dir / "202612.jsonl").write_text(
        "\n".join(
            [
                json.dumps(_make_finish_row("op-2", "2026-12-01T00:00:10+07:00")),
                json.dumps(_make_start_row("op-3", "2026-12-02T10:00:00+07:00")),
                json.dumps(_make_start_row("op-3", "2026-12-02T10:00:00+07:00")),
                json.dumps(_make_finish_row("op-3", "2026-12-02T10:00:02+07:00")),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    recent2 = oplog.read_recent(2)
    assert [r["operation_id"] for r in recent2] == ["op-3", "op-2"]
    assert recent2[1]["action"] == "run_analysis"
    assert recent2[1]["started_at"] == "2026-10-31T23:59:50+07:00"
    assert recent2[1]["finished_at"] == "2026-12-01T00:00:10+07:00"
    assert recent2 == _reference_full_forward_read_recent(oplog_dir, 2)


def test_oplog_validates_required_arguments() -> None:
    with pytest.raises(EtabsError):
        oplog.start("", action="add_frames", pid=1, model_path=None)
    with pytest.raises(EtabsError):
        oplog.start("op-1", action="", pid=1, model_path=None)
    with pytest.raises(EtabsError):
        oplog.finish("", wait_status=WaitStatus.COMPLETED, outcome=Outcome.SUCCESS)
    with pytest.raises(EtabsError):
        oplog.finish("op-1", wait_status="NOT_A_STATUS", outcome=Outcome.SUCCESS)  # type: ignore[arg-type]
    with pytest.raises(EtabsError):
        oplog.finish("op-1", wait_status=WaitStatus.COMPLETED, outcome="NOT_AN_OUTCOME")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 3. metrics.py
# ---------------------------------------------------------------------------


def test_metrics_enabled_env_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ETABS_MCP_METRICS", raising=False)
    assert metrics.enabled() is True

    for falsy in ("0", "false", "FALSE", "no", " No ", " 0 "):
        monkeypatch.setenv("ETABS_MCP_METRICS", falsy)
        assert metrics.enabled() is False, f"expected False for {falsy!r}"

    for truthy in ("1", "true", "TRUE", "yes", ""):
        monkeypatch.setenv("ETABS_MCP_METRICS", truthy)
        assert metrics.enabled() is True, f"expected True for {truthy!r}"


def test_metrics_record_writes_jsonl_schema(tmp_path: Path) -> None:
    op_id = "20261206-153012-0001abcd"
    metrics.record(
        "get_frames",
        duration_s=0.125,
        wait_status=WaitStatus.COMPLETED,
        error_type=None,
        response_bytes=2048,
        response_chars=2000,
        operation_id=op_id,
    )

    metrics_dir = tmp_path / "state" / "metrics"
    files = _jsonl_files(metrics_dir)
    assert len(files) == 1
    assert re.fullmatch(r"\d{6}\.jsonl", files[0].name)

    lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert set(row.keys()) == {
        "timestamp",
        "server_version",
        "tool",
        "duration_s",
        "wait_status",
        "error_type",
        "response_bytes",
        "response_chars",
        "operation_id",
    }
    _assert_iso_with_offset(row["timestamp"])
    assert row["server_version"] == etabs_mcp.__version__
    assert row["tool"] == "get_frames"
    assert row["duration_s"] == pytest.approx(0.125)
    assert row["wait_status"] == "COMPLETED"
    assert row["error_type"] is None
    assert row["response_bytes"] == 2048
    assert row["response_chars"] == 2000
    assert row["operation_id"] == op_id


def test_metrics_disabled_writes_nothing_and_creates_no_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ETABS_MCP_METRICS", "0")
    metrics.record(
        "get_context",
        duration_s=0.05,
        wait_status=WaitStatus.COMPLETED,
        error_type=None,
        response_bytes=120,
        response_chars=120,
    )
    assert not (tmp_path / "state" / "metrics").exists()


def test_metrics_record_swallows_io_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Case 1: ETABS_MCP_STATE_DIR points to a regular file instead of a directory.
    blocker = tmp_path / "state_is_a_file"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setenv("ETABS_MCP_STATE_DIR", str(blocker))

    metrics.record(
        "get_frames",
        duration_s=0.1,
        wait_status=WaitStatus.COMPLETED,
        error_type=None,
        response_bytes=10,
        response_chars=10,
    )

    # Case 2: Valid state dir, but open() raises PermissionError / OSError.
    monkeypatch.setenv("ETABS_MCP_STATE_DIR", str(tmp_path / "state2"))

    def _deny_open(*args, **kwargs):
        raise PermissionError("simulated permission denied")

    monkeypatch.setattr(builtins, "open", _deny_open)
    monkeypatch.setattr(Path, "open", _deny_open)

    metrics.record(
        "get_frames",
        duration_s=0.2,
        wait_status=WaitStatus.COMPLETED,
        error_type="ApiCallError",
        response_bytes=20,
        response_chars=20,
    )


def test_metrics_privacy_sanitizes_error_type(tmp_path: Path) -> None:
    metrics.record(
        "add_frames",
        duration_s=0.3,
        wait_status=WaitStatus.COMPLETED,
        error_type="ApiCallError: C:\\Projects\\999ZZ9_Secret.EDB beam B16 failed",
        response_bytes=128,
        response_chars=128,
    )
    metrics.record(
        "add_frames",
        duration_s=0.4,
        wait_status=WaitStatus.COMPLETED,
        error_type="etabs_mcp.etabs_client.errors.ModelLockedError",
        response_bytes=64,
        response_chars=64,
    )
    metrics.record(
        "add_frames",
        duration_s=0.5,
        wait_status=WaitStatus.COMPLETED,
        error_type="123/Projects/999ZZ9_Secret.EDB beam B16 failed",
        response_bytes=64,
        response_chars=64,
    )

    files = _jsonl_files(tmp_path / "state" / "metrics")
    assert len(files) == 1
    raw_text = files[0].read_text(encoding="utf-8")

    for forbidden in ("999ZZ9", "Secret", "B16", "C:\\", "C:\\\\", "Projects"):
        assert forbidden not in raw_text

    rows = [json.loads(line) for line in raw_text.splitlines()]
    assert rows[0]["error_type"] == "ApiCallError"
    assert rows[1]["error_type"] == "ModelLockedError"
    assert rows[2]["error_type"] == "UnknownError"


def test_metrics_error_helpers_review_item_1() -> None:
    busy = WorkerBusyError("queued call was not started; nothing was changed")
    assert metrics.wait_status_for_error(busy) == WaitStatus.COMPLETED
    assert metrics.error_type_name(busy) == "WorkerBusyError"

    timeout = ComTimeoutError("run_analysis", 60)
    assert metrics.wait_status_for_error(timeout) == WaitStatus.TIMEOUT
    assert metrics.error_type_name(timeout) == "ComTimeoutError"

    assert metrics.wait_status_for_error(None) == WaitStatus.COMPLETED
    assert metrics.error_type_name(None) is None

    api_err = ApiCallError("FrameObj.AddByCoord", 1)
    assert metrics.wait_status_for_error(api_err) == WaitStatus.COMPLETED
    assert metrics.error_type_name(api_err) == "ApiCallError"


def test_metrics_summary_calculations_review_item_1_and_normalization(tmp_path: Path) -> None:
    metrics_dir = tmp_path / "state" / "metrics"
    metrics_dir.mkdir(parents=True, exist_ok=True)

    rows = [
        # run_analysis: 1 success, 1 WorkerBusyError (COMPLETED -> error, NOT timeout),
        # 1 ComTimeoutError (TIMEOUT -> error AND timeout)
        {
            "timestamp": "2026-12-06T10:00:00+07:00",
            "server_version": "0.1.0",
            "tool": "run_analysis",
            "duration_s": 10.0,
            "wait_status": "COMPLETED",
            "error_type": None,
            "response_bytes": 200,
            "response_chars": 180,
            "operation_id": "op-1",
        },
        {
            "timestamp": "2026-12-06T10:01:00+07:00",
            "server_version": "0.1.0",
            "tool": "run_analysis",
            "duration_s": 5.0,
            "wait_status": "COMPLETED",
            "error_type": "WorkerBusyError",
            "response_bytes": 150,
            "response_chars": 150,
            "operation_id": "op-2",
        },
        {
            "timestamp": "2026-12-06T10:02:00+07:00",
            "server_version": "0.1.0",
            "tool": "run_analysis",
            "duration_s": 60.0,
            "wait_status": "TIMEOUT",
            "error_type": "ComTimeoutError",
            "response_bytes": 250,
            "response_chars": 210,
            "operation_id": "op-3",
        },
        # get_frames: 5 calls with unsorted durations [4, 1, 5, 2, 3]
        # linear interpolation -> p50=3.0, p95=4.8, max=5.0
        # response_bytes [100..500] -> mean=300.0, max=500
        # response_chars [80..480]  -> mean=280.0, max=480
        {
            "timestamp": "2026-12-06T10:03:00+07:00",
            "server_version": "0.1.0",
            "tool": "get_frames",
            "duration_s": 4.0,
            "wait_status": "COMPLETED",
            "error_type": None,
            "response_bytes": 400,
            "response_chars": 380,
            "operation_id": None,
        },
        {
            "timestamp": "2026-12-06T10:03:01+07:00",
            "server_version": "0.1.0",
            "tool": "get_frames",
            "duration_s": 1.0,
            "wait_status": "COMPLETED",
            "error_type": None,
            "response_bytes": 100,
            "response_chars": 80,
            "operation_id": None,
        },
        {
            "timestamp": "2026-12-06T10:03:02+07:00",
            "server_version": "0.1.0",
            "tool": "get_frames",
            "duration_s": 5.0,
            "wait_status": "COMPLETED",
            "error_type": None,
            "response_bytes": 500,
            "response_chars": 480,
            "operation_id": None,
        },
        {
            "timestamp": "2026-12-06T10:03:03+07:00",
            "server_version": "0.1.0",
            "tool": "get_frames",
            "duration_s": 2.0,
            "wait_status": "COMPLETED",
            "error_type": None,
            "response_bytes": 200,
            "response_chars": 180,
            "operation_id": None,
        },
        {
            "timestamp": "2026-12-06T10:03:04+07:00",
            "server_version": "0.1.0",
            "tool": "get_frames",
            "duration_s": 3.0,
            "wait_status": "COMPLETED",
            "error_type": None,
            "response_bytes": 300,
            "response_chars": 280,
            "operation_id": None,
        },
    ]

    # Include corrupted and blank lines to ensure summary tolerates them.
    lines = [json.dumps(r) for r in rows]
    lines.insert(2, '{"tool": "broken-truncated')
    lines.insert(4, "")
    lines.append("[1, 2, 3]")
    (metrics_dir / "202612.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Verify YYYY-MM normalization as well as YYYYMM
    s = metrics.summary("2026-12")
    assert s == metrics.summary("202612")

    assert set(s.keys()) == {"month", "total_calls", "total_errors", "total_timeouts", "tools"}
    assert s["month"] == "202612"
    assert s["total_calls"] == 8
    assert s["total_errors"] == 2
    assert s["total_timeouts"] == 1
    assert list(s["tools"].keys()) == ["get_frames", "run_analysis"]

    ra = s["tools"]["run_analysis"]
    assert set(ra.keys()) == {
        "calls",
        "errors",
        "error_rate",
        "timeouts",
        "error_types",
        "duration_s",
        "response_bytes",
        "response_chars",
    }
    assert ra["calls"] == 3
    assert ra["errors"] == 2
    assert ra["error_rate"] == pytest.approx(2 / 3)
    assert ra["timeouts"] == 1
    assert ra["error_types"] == {"ComTimeoutError": 1, "WorkerBusyError": 1}
    assert set(ra["duration_s"].keys()) == {"p50", "p95", "max"}
    assert ra["duration_s"]["p50"] == pytest.approx(10.0)
    assert ra["duration_s"]["p95"] == pytest.approx(55.0)
    assert ra["duration_s"]["max"] == pytest.approx(60.0)
    assert set(ra["response_bytes"].keys()) == {"mean", "max"}
    assert ra["response_bytes"]["mean"] == pytest.approx(200.0)
    assert ra["response_bytes"]["max"] == 250
    assert set(ra["response_chars"].keys()) == {"mean", "max"}
    assert ra["response_chars"]["mean"] == pytest.approx(180.0)
    assert ra["response_chars"]["max"] == 210

    gf = s["tools"]["get_frames"]
    assert gf["calls"] == 5
    assert gf["errors"] == 0
    assert gf["error_rate"] == pytest.approx(0.0)
    assert gf["timeouts"] == 0
    assert gf["error_types"] == {}
    assert gf["duration_s"]["p50"] == pytest.approx(3.0)
    assert gf["duration_s"]["p95"] == pytest.approx(4.8)
    assert gf["duration_s"]["max"] == pytest.approx(5.0)
    assert gf["response_bytes"]["mean"] == pytest.approx(300.0)
    assert gf["response_bytes"]["max"] == 500
    assert gf["response_chars"]["mean"] == pytest.approx(280.0)
    assert gf["response_chars"]["max"] == 480


def test_metrics_summary_default_missing_and_invalid_month() -> None:
    empty = metrics.summary("209901")
    assert empty == {
        "month": "209901",
        "total_calls": 0,
        "total_errors": 0,
        "total_timeouts": 0,
        "tools": {},
    }

    # Default month=None summarizes current month records
    metrics.record(
        "get_context",
        duration_s=0.25,
        wait_status=WaitStatus.COMPLETED,
        error_type=None,
        response_bytes=320,
        response_chars=300,
    )
    current = metrics.summary()
    assert re.fullmatch(r"\d{6}", current["month"])
    assert current["total_calls"] == 1
    assert current["total_errors"] == 0
    assert current["total_timeouts"] == 0
    assert current["tools"]["get_context"]["duration_s"] == {
        "p50": pytest.approx(0.25),
        "p95": pytest.approx(0.25),
        "max": pytest.approx(0.25),
    }

    for bad_month in ("../202612", "202613", "202600", "2026-00", "2026-13", "20261", "abcdef", "", "2026/12"):
        with pytest.raises(EtabsError):
            metrics.summary(bad_month)
