"""Applies a LibraryPlan

- Nothing is ever deleted/overwritten, only moved within a disk
- Moves all-or-nothing
- Writes to journal before moving.
- We can undo a run.
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .journal import Journal
from .plan import READY, REVIEW, LibraryPlan


@dataclass
class Roots:
    source: Path
    library: Path
    review: Path
    junk: Path


@dataclass
class PlannedMove:
    src: Path
    dst: Path  # absolute
    root: Path
    kind: str  # library / review / junk
    note: str = ""


@dataclass
class Batch:
    label: str
    moves: list[PlannedMove]


@dataclass
class Result:
    run_id: int | None = None
    moved: Counter = field(default_factory=Counter)  # kind -> files
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (label, reason)
    waiting: list[str] = field(default_factory=list)  # albums whose release type isn't known yet
    errors: list[str] = field(default_factory=list)


def _device(path: Path) -> int:
    while not path.exists():
        path = path.parent
    return path.stat().st_dev


def check_roots(roots: Roots) -> list[str]:
    # Check problems that make a run unsafe
    named = {"source": roots.source, "library": roots.library, "review": roots.review, "junk": roots.junk}
    errors = []
    names = list(named)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            pa, pb = named[a], named[b]
            if pa == pb or pa.is_relative_to(pb) or pb.is_relative_to(pa):
                errors.append(f"{a} and {b} must be separate folders: {pa} / {pb}")
    if not errors:
        source_device = _device(roots.source)
        for name in ("library", "review", "junk"):
            if _device(named[name]) != source_device:
                errors.append(f"{name} folder is on a different filesystem/disk than the source, files can't be moved safely")
    return errors


def _target(root: Path, rel: Path) -> Path:
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"refusing path outside its folder: {rel}")
    return root / rel


def build_batches(plan: LibraryPlan, roots: Roots) -> tuple[list[Batch], list[str]]:
    # Group the plan into moves (batches, albums waiting for a release type)
    batches: list[Batch] = []
    waiting: list[str] = []
    scan_root = plan.scan_root

    for a in plan.albums:
        label = str(a.source.relative_to(scan_root)) + (f" [{a.title}]" if a.title else "")
        if a.status == READY:
            moves = [PlannedMove(m.src, _target(roots.library, m.dst), roots.library, "library", m.note) for m in a.moves]
        elif a.status == REVIEW:
            files = [t.path for t in a.album.tracks] + a.album.lyrics + a.album.others
            note = "; ".join(a.issues)
            moves = [PlannedMove(f, _target(roots.review, f.relative_to(scan_root)), roots.review, "review", note) for f in files]
        else:  # NEEDS_LOOKUP
            waiting.append(label)
            continue
        if moves:
            batches.append(Batch(label, moves))

    # Loose files and junk go one file at a time, so one clash doesn't hold back the rest.
    for m in plan.unassigned:
        batches.append(Batch(str(m.src.relative_to(scan_root)),
                             [PlannedMove(m.src, _target(roots.review, m.dst), roots.review, "review", m.note)]))
    for m in plan.junk:
        batches.append(Batch(str(m.src.relative_to(scan_root)),
                             [PlannedMove(m.src, _target(roots.junk, m.dst), roots.junk, "junk", m.note)]))
    return batches, waiting


def apply_plan(plan: LibraryPlan, roots: Roots, journal: Journal) -> Result:
    batches, waiting = build_batches(plan, roots)
    result = Result(run_id=journal.start_run(roots.source), waiting=waiting)

    for batch in batches:
        clash = next((m for m in batch.moves if os.path.lexists(m.dst)), None)
        if clash:
            result.skipped.append((batch.label, f"{clash.dst.name} already exists in {clash.root.name}"))
            continue

        ids = journal.add_pending(result.run_id, [(m.src, m.dst, m.root, m.kind, m.note) for m in batch.moves])
        for move_id, m in zip(ids, batch.moves):
            try:
                m.dst.parent.mkdir(parents=True, exist_ok=True)
                os.rename(m.src, m.dst)
            except OSError as exc:
                result.errors.append(f"{batch.label}: {exc}")
                break
            journal.set_status(move_id, "done")
            result.moved[m.kind] += 1
        journal.commit()

    _remove_emptied_folders(roots.source, [m.src for b in batches for m in b.moves])
    return result


def _remove_emptied_folders(source_root: Path, moved: list[Path]) -> None:   
    folders = {p.parent for p in moved}
    for folder in sorted(folders, key=lambda f: len(f.parts), reverse=True):
        while folder != source_root and folder.is_relative_to(source_root):
            try:
                folder.rmdir()
            except OSError:
                break
            folder = folder.parent


def undo_run(journal: Journal, run_id: int) -> tuple[int, list[str]]:
    restored = 0
    problems: list[str] = []
    for row in reversed(journal.moves(run_id)):
        src, dst = Path(row["src"]), Path(row["dst"])
        if row["status"] == "undone":
            continue
        if not os.path.lexists(dst):
            if row["status"] == "pending":
                continue  # never moved
            problems.append(f"missing, can't restore: {dst}")
            continue
        if os.path.lexists(src):
            problems.append(f"original location is taken, left in place: {dst}")
            continue
        src.parent.mkdir(parents=True, exist_ok=True)
        os.rename(dst, src)
        journal.set_status(row["id"], "undone")
        restored += 1
        _remove_empty_parents(dst.parent, Path(row["dst_root"]))
    journal.commit()
    if not problems:
        journal.mark_undone(run_id)
    return restored, problems


def _remove_empty_parents(folder: Path, root: Path) -> None:
    # Folders created during the run but are now empty
    while folder != root and folder.is_relative_to(root):
        try:
            folder.rmdir()
        except OSError:
            break
        folder = folder.parent
