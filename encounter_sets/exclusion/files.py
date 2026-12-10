"""Move an excluded encounter's files out of the live file tree and back."""
from __future__ import annotations

import shutil
from pathlib import Path

from models import BASE_DIR

from .errors import ExclusionConflict

QUARANTINE_REL = Path("files") / "excluded_encounters"


def _safe_rel(rel: str) -> Path:
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        raise ExclusionConflict(f"Refusing unsafe stored path {rel!r}.")
    return path


def _candidate_files(row: dict, *, name_keys: tuple[str, ...]) -> list[Path]:
    folder = row.get("folder_rel")
    if not folder:
        return []
    base = _safe_rel(folder)
    paths = []
    for key in name_keys:
        name = row.get(key)
        if name:
            paths.append(base / _safe_rel(name))
    thumb = row.get("thumbnail_filename")
    if thumb:
        paths.append(base / "thumbnails" / _safe_rel(thumb))
    return paths


def plan_file_moves(encounter_id: int, exclusion_uuid: str, snapshots: dict[str, list[tuple[int, dict]]]) -> list[dict]:
    """Whole encounter folders when dedicated to this encounter, else single files."""
    rows: list[tuple[dict, tuple[str, ...]]] = []
    rows += [(row, ("original_filename", "edited_filename")) for _, row in snapshots.get("encounter_set_images", [])]
    rows += [(row, ("stored_filename", "original_filename")) for _, row in snapshots.get("encounter_set_attachments", [])]

    target_root = QUARANTINE_REL / exclusion_uuid
    sources: list[Path] = []
    for row, keys in rows:
        folder = row.get("folder_rel")
        if not folder:
            continue
        folder_path = _safe_rel(folder)
        # Encounter-set folders are named after the encounter id; move them whole.
        if folder_path.name == str(encounter_id):
            sources.append(folder_path)
        else:
            sources.extend(_candidate_files(row, name_keys=keys))
    unique = list(dict.fromkeys(sources))
    return [{"from": s.as_posix(), "to": (target_root / s).as_posix()} for s in unique]


def apply_moves(moves: list[dict], *, reverse: bool = False, base_dir: Path | None = None) -> list[dict]:
    """Move existing paths; return the moves actually done (for rollback)."""
    base_dir = base_dir or BASE_DIR
    done: list[dict] = []
    try:
        for move in moves:
            src, dst = (move["to"], move["from"]) if reverse else (move["from"], move["to"])
            src_path, dst_path = base_dir / src, base_dir / dst
            if not src_path.exists():
                continue
            if dst_path.exists():
                raise ExclusionConflict(f"Cannot move {src}: {dst} already exists.")
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_path), str(dst_path))
            done.append(move)
    except Exception:
        undo_moves(done, reverse=reverse, base_dir=base_dir)
        raise
    return done


def undo_moves(done: list[dict], *, reverse: bool = False, base_dir: Path | None = None) -> None:
    base_dir = base_dir or BASE_DIR
    for move in reversed(done):
        src, dst = (move["from"], move["to"]) if reverse else (move["to"], move["from"])
        src_path, dst_path = base_dir / src, base_dir / dst
        if src_path.exists() and not dst_path.exists():
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_path), str(dst_path))
