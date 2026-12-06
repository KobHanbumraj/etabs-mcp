"""Disk backup of the saved .edb (plan v3, section 2.7). Work item 1C.

Pure file I/O, no COM. Never use SapModel.File.Save(backup_path) (ETABS would
switch the open model to the backup) and never save over the original.
The backup is the last state SAVED ON DISK; unsaved edits are not included.
backup_disk_sha256 is for backup records and dedup only, never for stale-plan checks.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import secrets
import threading

from .errors import BackupError

BACKUP_DIR_NAME = "_mcp_backups"
OLD_DIR_NAME = "_old"
DEFAULT_KEEP = 20
NOTE_DISK_STATE_ONLY = "สำรองสถานะที่บันทึกล่าสุดบนดิสก์ ไม่รวมงานที่ยังไม่ Save"

_CHUNK_SIZE = 1024 * 1024  # 1 MiB
_MTIME_BUMP_NS = 1_000_000  # +1 ms so rapid same-second backups sort newest-first
_INVALID_OP_ID_CHARS = frozenset('/\\:*?"<>|')
_SIDECAR_SUFFIX = ".sha256"
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_STAT_CACHE_MAX = 64


@dataclass(frozen=True)
class BackupRecord:
    source_path: str
    backup_path: str
    backup_disk_sha256: str
    size_bytes: int
    created_at: str  # ISO 8601, local time with offset
    operation_id: str
    reused: bool  # True: hash equal to the latest backup, nothing copied (dedup)
    note: str = NOTE_DISK_STATE_ONLY

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class _BackupEntry:
    path: Path
    filename: str
    timestamp_str: str
    operation_id: str
    stat_result: os.stat_result


@dataclass(frozen=True)
class _StatCacheEntry:
    normalized_source_path: str
    source_size: int
    source_mtime_ns: int
    normalized_backup_path: str
    backup_size_bytes: int
    backup_mtime_ns: int
    backup_disk_sha256: str


_CACHE_LOCK = threading.Lock()
_STAT_CACHE: dict[str, _StatCacheEntry] = {}


def _normalize_path(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _sidecar_path(backup_path: Path) -> Path:
    return backup_path.with_name(f"{backup_path.name}{_SIDECAR_SUFFIX}")


def _get_stat_cache(norm_source: str) -> _StatCacheEntry | None:
    with _CACHE_LOCK:
        return _STAT_CACHE.get(norm_source)


def _set_stat_cache(entry: _StatCacheEntry) -> None:
    with _CACHE_LOCK:
        _STAT_CACHE.pop(entry.normalized_source_path, None)
        _STAT_CACHE[entry.normalized_source_path] = entry
        while len(_STAT_CACHE) > _STAT_CACHE_MAX:
            oldest_key = next(iter(_STAT_CACHE))
            _STAT_CACHE.pop(oldest_key, None)


def _invalidate_stat_cache(norm_source: str) -> None:
    with _CACHE_LOCK:
        _STAT_CACHE.pop(norm_source, None)


def _clear_stat_cache() -> None:
    with _CACHE_LOCK:
        _STAT_CACHE.clear()


def _format_local_iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _mtime_to_local_iso(mtime: float) -> str:
    return _format_local_iso(datetime.fromtimestamp(mtime, tz=timezone.utc).astimezone())


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _validate_operation_id(operation_id: str) -> str:
    if not isinstance(operation_id, str) or not operation_id:
        raise BackupError("Backup failed: operation_id must be a non-empty string.")
    if operation_id == "." or ".." in operation_id:
        raise BackupError(f"Backup failed: unsafe operation_id {operation_id!r}.")
    for ch in operation_id:
        if ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in _INVALID_OP_ID_CHARS:
            raise BackupError(f"Backup failed: unsafe character {ch!r} in operation_id {operation_id!r}.")
    return operation_id


def _validate_keep(keep: int, *, minimum: int) -> int:
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < minimum:
        raise BackupError(f"Invalid backup keep count {keep!r}: must be an integer >= {minimum}.")
    return keep


def _validate_source_model_path(model_path: str) -> Path:
    if not isinstance(model_path, (str, os.PathLike)):
        raise BackupError(f"Backup failed: invalid model_path {model_path!r}.")
    raw = os.fspath(model_path)
    if not isinstance(raw, str):
        raise BackupError(f"Backup failed: model_path must be a string, got {type(raw).__name__}.")
    stripped = raw.strip()
    if not stripped or "\x00" in raw:
        raise BackupError("Backup failed: model has not been saved to disk (empty path).")
    if stripped.startswith("("):
        raise BackupError(
            f"Backup failed: model {raw!r} has not been saved to disk yet. Save the model first."
        )
    source = Path(raw)
    name = source.name
    if not name or not source.stem or name.lower().startswith("(untitled"):
        raise BackupError(
            f"Backup failed: model {raw!r} has not been saved to a valid file path. Save the model first."
        )
    if name.lower().endswith(".$et") or stripped.lower().endswith(".$et"):
        raise BackupError(
            f"Backup failed: refusing to back up temporary ETABS file {raw!r} (*.$et); resolve to the .EDB file first."
        )
    try:
        if not source.exists():
            raise BackupError(
                f"Backup failed: saved model file does not exist on disk ({raw}). Save the model first."
            )
        if not source.is_file():
            raise BackupError(f"Backup failed: model path is not a regular file ({raw}).")
    except BackupError:
        raise
    except (OSError, ValueError) as exc:
        raise BackupError(f"Backup failed: cannot inspect model file {raw!r}: {exc}") from exc
    return source


def _backup_target_info(model_path: str) -> tuple[Path, Path, str] | None:
    """Return (source_path, backup_dir, stem) for querying/rotating backups, or None for unsaved paths."""
    if not isinstance(model_path, (str, os.PathLike)):
        return None
    raw = os.fspath(model_path)
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped or "\x00" in raw or stripped.startswith("("):
        return None
    source = Path(raw)
    name = source.name
    if not name or not source.stem or name.lower().startswith("(untitled"):
        return None
    if name.lower().endswith(".$et") or stripped.lower().endswith(".$et"):
        return None
    return source, source.parent / BACKUP_DIR_NAME, source.stem


def _list_backups(backup_dir: Path, stem: str) -> list[_BackupEntry]:
    """List backups for `stem` directly inside `backup_dir`, sorted newest first."""
    try:
        if not backup_dir.exists():
            return []
        if not backup_dir.is_dir():
            raise BackupError(f"Backup path exists but is not a directory: {backup_dir}")
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(f"Failed to inspect backup directory {backup_dir}: {exc}") from exc

    flags = re.IGNORECASE if os.name == "nt" else 0
    pattern = re.compile(rf"{re.escape(stem)}_(\d{{8}}-\d{{6}})_(.+)\.edb", flags)

    entries: list[_BackupEntry] = []
    try:
        with os.scandir(backup_dir) as it:
            for entry in it:
                name = entry.name
                lower_name = name.lower()
                if (
                    lower_name == OLD_DIR_NAME
                    or lower_name.startswith(".tmp_")
                    or lower_name.endswith(_SIDECAR_SUFFIX)
                ):
                    continue
                match = pattern.fullmatch(name)
                if match is None:
                    continue
                if not entry.is_file():
                    continue
                st = entry.stat()
                entries.append(
                    _BackupEntry(
                        path=Path(entry.path),
                        filename=name,
                        timestamp_str=match.group(1),
                        operation_id=match.group(2),
                        stat_result=st,
                    )
                )
    except OSError as exc:
        raise BackupError(f"Failed to scan backup directory {backup_dir}: {exc}") from exc

    entries.sort(key=lambda e: (e.timestamp_str, e.stat_result.st_mtime_ns, e.filename), reverse=True)
    return entries


def _read_sidecar_sha256(backup_path: Path) -> str | None:
    sidecar = _sidecar_path(backup_path)
    try:
        if not sidecar.is_file():
            return None
        with open(sidecar, "rb") as fh:
            raw = fh.read(256)
        text = raw.decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not _SHA256_HEX_RE.fullmatch(text):
        return None
    return text.lower()


def _create_sidecar_temp(backup_path: Path, digest: str) -> Path:
    sidecar = _sidecar_path(backup_path)
    tmp_path: Path | None = None
    tmp_created = False
    try:
        tmp_path = backup_path.parent / f".tmp_{sidecar.name}_{secrets.token_hex(8)}"
        while tmp_path.exists():
            tmp_path = backup_path.parent / f".tmp_{sidecar.name}_{secrets.token_hex(8)}"
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            tmp_created = True
            fh.write(f"{digest.lower()}\n")
        return tmp_path
    except OSError as exc:
        if tmp_created and tmp_path is not None:
            _unlink_quietly(tmp_path)
        raise BackupError(f"Failed to write SHA-256 sidecar temp file for {sidecar}: {exc}") from exc


def _write_sidecar_sha256(backup_path: Path, digest: str) -> Path:
    sidecar = _sidecar_path(backup_path)
    tmp_path = _create_sidecar_temp(backup_path, digest)
    try:
        os.replace(tmp_path, sidecar)
        return sidecar
    except OSError as exc:
        _unlink_quietly(tmp_path)
        raise BackupError(f"Failed to write SHA-256 sidecar {sidecar}: {exc}") from exc


def _read_or_backfill_sidecar(backup_path: Path) -> str:
    cached_digest = _read_sidecar_sha256(backup_path)
    if cached_digest is not None:
        return cached_digest
    digest = sha256_file(str(backup_path))
    try:
        _write_sidecar_sha256(backup_path, digest)
    except BackupError:
        pass
    return digest


def sha256_file(path: str) -> str:
    """Hex SHA-256 of a file, read in chunks (models are 50-300 MB)."""
    if not isinstance(path, (str, os.PathLike)):
        raise BackupError(f"Cannot compute SHA-256: invalid path {path!r}.")
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise BackupError("Cannot compute SHA-256: file path is empty.")
    target = Path(raw)
    try:
        if not target.exists():
            raise BackupError(f"Cannot compute SHA-256: file does not exist ({raw}).")
        if not target.is_file():
            raise BackupError(f"Cannot compute SHA-256: path is not a regular file ({raw}).")
        hasher = hashlib.sha256()
        with open(target, "rb") as fh:
            while True:
                chunk = fh.read(_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest().lower()
    except BackupError:
        raise
    except (OSError, ValueError) as exc:
        raise BackupError(f"Failed to read file for SHA-256 ({raw}): {exc}") from exc


def backup_model(model_path: str, operation_id: str, *, keep: int = DEFAULT_KEEP) -> BackupRecord:
    """Copy model_path to <dir>/_mcp_backups/<stem>_<yyyymmdd-HHMMSS>_<operation_id>.edb.

    Same hash as latest_backup() -> return a record with reused=True and copy nothing.
    Missing source (never saved) or copy failure -> BackupError (caller must not write).
    Then rotate(keep).
    """
    source = _validate_source_model_path(model_path)
    op_id = _validate_operation_id(operation_id)
    keep_count = _validate_keep(keep, minimum=1)

    try:
        src_stat = source.stat()
    except OSError as exc:
        raise BackupError(f"Backup failed: cannot inspect model file {source}: {exc}") from exc

    source_size = src_stat.st_size
    source_mtime_ns = src_stat.st_mtime_ns
    norm_source = _normalize_path(source)
    backup_dir = source.parent / BACKUP_DIR_NAME

    entries = _list_backups(backup_dir, source.stem)
    newest = entries[0] if entries else None

    # 1. Fast path: in-memory stat cache hit — skip reading source and backup entirely.
    cached = _get_stat_cache(norm_source)
    if (
        cached is not None
        and newest is not None
        and cached.source_size == source_size
        and cached.source_mtime_ns == source_mtime_ns
        and _normalize_path(newest.path) == cached.normalized_backup_path
        and newest.stat_result.st_size == cached.backup_size_bytes
        and newest.stat_result.st_mtime_ns == cached.backup_mtime_ns
    ):
        rotate(str(source), keep_count)
        return BackupRecord(
            source_path=str(source),
            backup_path=str(newest.path),
            backup_disk_sha256=cached.backup_disk_sha256,
            size_bytes=newest.stat_result.st_size,
            created_at=_mtime_to_local_iso(newest.stat_result.st_mtime),
            operation_id=newest.operation_id,
            reused=True,
            note=NOTE_DISK_STATE_ONLY,
        )

    if cached is not None:
        _invalidate_stat_cache(norm_source)

    # 2. Same-size dedup check: hash source once and compare against latest backup's .sha256 sidecar.
    if newest is not None and source_size == newest.stat_result.st_size:
        source_digest = sha256_file(str(source))
        latest_digest = _read_or_backfill_sidecar(newest.path)
        if source_digest == latest_digest and newest.path.is_file():
            try:
                src_stat_after = source.stat()
                newest_stat_after = newest.path.stat()
            except OSError:
                src_stat_after = None
                newest_stat_after = None
            if (
                src_stat_after is not None
                and newest_stat_after is not None
                and src_stat_after.st_size == source_size
                and src_stat_after.st_mtime_ns == source_mtime_ns
            ):
                _set_stat_cache(
                    _StatCacheEntry(
                        normalized_source_path=norm_source,
                        source_size=source_size,
                        source_mtime_ns=source_mtime_ns,
                        normalized_backup_path=_normalize_path(newest.path),
                        backup_size_bytes=newest_stat_after.st_size,
                        backup_mtime_ns=newest_stat_after.st_mtime_ns,
                        backup_disk_sha256=source_digest,
                    )
                )
            rotate(str(source), keep_count)
            return BackupRecord(
                source_path=str(source),
                backup_path=str(newest.path),
                backup_disk_sha256=source_digest,
                size_bytes=newest.stat_result.st_size,
                created_at=_mtime_to_local_iso(newest.stat_result.st_mtime),
                operation_id=newest.operation_id,
                reused=True,
                note=NOTE_DISK_STATE_ONLY,
            )

    # 3. Single-pass stream copy + SHA-256 (no latest backup, size mismatch, or content differs).
    prev_latest_mtime_ns: int | None = newest.stat_result.st_mtime_ns if newest is not None else None

    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError(f"Failed to create backup directory {backup_dir}: {exc}") from exc

    now = datetime.now().astimezone()
    timestamp = now.strftime("%Y%m%d-%H%M%S")
    dest = backup_dir / f"{source.stem}_{timestamp}_{op_id}.edb"
    try:
        if dest.exists():
            raise BackupError(f"Backup target already exists and will not be overwritten: {dest}")
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(f"Failed to check backup target {dest}: {exc}") from exc

    tmp_path: Path | None = None
    tmp_created = False
    tmp_sidecar: Path | None = None
    tmp_sidecar_created = False
    sidecar_dest = _sidecar_path(dest)
    try:
        tmp_path = backup_dir / f".tmp_{dest.name}_{secrets.token_hex(8)}"
        while tmp_path.exists():
            tmp_path = backup_dir / f".tmp_{dest.name}_{secrets.token_hex(8)}"

        copied_hasher = hashlib.sha256()
        copied_size = 0
        with open(source, "rb") as src_fh:
            with open(tmp_path, "wb") as dst_fh:
                tmp_created = True
                while True:
                    chunk = src_fh.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    dst_fh.write(chunk)
                    copied_hasher.update(chunk)
                    copied_size += len(chunk)

        copied_digest = copied_hasher.hexdigest().lower()

        tmp_stat = tmp_path.stat()
        if prev_latest_mtime_ns is not None and tmp_stat.st_mtime_ns <= prev_latest_mtime_ns:
            bumped_ns = prev_latest_mtime_ns + _MTIME_BUMP_NS
            os.utime(tmp_path, ns=(tmp_stat.st_atime_ns, bumped_ns))

        tmp_sidecar = _create_sidecar_temp(dest, copied_digest)
        tmp_sidecar_created = True

        if dest.exists():
            raise BackupError(f"Backup target already exists and will not be overwritten: {dest}")
        os.replace(tmp_path, dest)
        tmp_created = False

        os.replace(tmp_sidecar, sidecar_dest)
        tmp_sidecar_created = False
    except BackupError:
        if tmp_created and tmp_path is not None:
            _unlink_quietly(tmp_path)
        if tmp_sidecar_created and tmp_sidecar is not None:
            _unlink_quietly(tmp_sidecar)
        raise
    except OSError as exc:
        if tmp_created and tmp_path is not None:
            _unlink_quietly(tmp_path)
        if tmp_sidecar_created and tmp_sidecar is not None:
            _unlink_quietly(tmp_sidecar)
        raise BackupError(f"Failed to back up {source} to {dest}: {exc}") from exc

    try:
        src_stat_after = source.stat()
        dest_stat = dest.stat()
    except OSError:
        src_stat_after = None
        dest_stat = None

    if (
        src_stat_after is not None
        and dest_stat is not None
        and src_stat_after.st_size == source_size
        and src_stat_after.st_mtime_ns == source_mtime_ns
        and copied_size == source_size
    ):
        _set_stat_cache(
            _StatCacheEntry(
                normalized_source_path=norm_source,
                source_size=source_size,
                source_mtime_ns=source_mtime_ns,
                normalized_backup_path=_normalize_path(dest),
                backup_size_bytes=dest_stat.st_size,
                backup_mtime_ns=dest_stat.st_mtime_ns,
                backup_disk_sha256=copied_digest,
            )
        )

    rotate(str(source), keep_count)
    return BackupRecord(
        source_path=str(source),
        backup_path=str(dest),
        backup_disk_sha256=copied_digest,
        size_bytes=copied_size,
        created_at=_format_local_iso(now),
        operation_id=op_id,
        reused=False,
        note=NOTE_DISK_STATE_ONLY,
    )


def latest_backup(model_path: str) -> BackupRecord | None:
    """Newest backup of this model (not counting _old/), or None."""
    info = _backup_target_info(model_path)
    if info is None:
        return None
    source, backup_dir, stem = info
    entries = _list_backups(backup_dir, stem)
    if not entries:
        return None
    newest = entries[0]
    digest = _read_or_backfill_sidecar(newest.path)
    return BackupRecord(
        source_path=str(source),
        backup_path=str(newest.path),
        backup_disk_sha256=digest,
        size_bytes=newest.stat_result.st_size,
        created_at=_mtime_to_local_iso(newest.stat_result.st_mtime),
        operation_id=newest.operation_id,
        reused=False,
        note=NOTE_DISK_STATE_ONLY,
    )


def rotate(model_path: str, keep: int = DEFAULT_KEEP) -> list[str]:
    """Move backups beyond `keep` into _mcp_backups/_old/ (never delete); return moved paths."""
    keep_count = _validate_keep(keep, minimum=0)
    info = _backup_target_info(model_path)
    if info is None:
        return []
    _, backup_dir, stem = info
    entries = _list_backups(backup_dir, stem)
    to_move = entries[keep_count:]
    if not to_move:
        return []

    old_dir = backup_dir / OLD_DIR_NAME
    try:
        old_dir.mkdir(parents=True, exist_ok=True)
        if not old_dir.is_dir():
            raise BackupError(f"Backup archive path exists but is not a directory: {old_dir}")
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(f"Failed to create backup archive directory {old_dir}: {exc}") from exc

    moved: list[str] = []
    for entry in to_move:
        sidecar_src = _sidecar_path(entry.path)
        has_sidecar = sidecar_src.is_file()
        counter = 0
        while True:
            if counter == 0:
                candidate_name = entry.filename
            else:
                candidate_name = f"{entry.path.stem}_{counter}{entry.path.suffix}"
            dest = old_dir / candidate_name
            sidecar_dest = _sidecar_path(dest)
            try:
                if dest.exists() or (has_sidecar and sidecar_dest.exists()):
                    counter += 1
                    continue
                os.rename(entry.path, dest)
            except FileExistsError:
                counter += 1
                continue
            except OSError as exc:
                raise BackupError(f"Failed to archive backup {entry.path} to {dest}: {exc}") from exc

            if has_sidecar:
                try:
                    os.rename(sidecar_src, sidecar_dest)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise BackupError(
                        f"Failed to archive backup sidecar {sidecar_src} to {sidecar_dest}: {exc}"
                    ) from exc

            moved.append(str(dest))
            break
    return moved
