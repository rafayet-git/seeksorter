from __future__ import annotations

import argparse
import fcntl
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from . import __version__
from .apply import Roots, apply_plan, check_roots, undo_run
from .config import Config
from .group import group
from .identify import identify
from .journal import Journal
from .plan import build_plan
from .providers.musicbrainz import MusicBrainz
from .report import print_summary, write_csv, write_json
from .scan import scan

DEFAULT_DB = Path("data/seeksorter.db")
DEFAULT_MB_CACHE = Path("data/musicbrainz.db")


def _progress(n: int) -> None:
    if n % 100 == 0:
        print(f"\rreading tags… {n} files", end="", file=sys.stderr, flush=True)


def _make_plan(source: Path, library: Path | None):
    config = Config()
    result = scan(source, progress=_progress if sys.stderr.isatty() else None)
    if sys.stderr.isatty():
        print("\r" + " " * 40 + "\r", end="", file=sys.stderr)
    plan = build_plan(group(result), result.root, config, library_root=library)
    counts = {"audio": len(result.tracks), "lyrics": len(result.lyrics), "other": len(result.others)}
    return plan, counts


def _match_albums(plan, args: argparse.Namespace) -> None:
    # Look every album up on MusicBrainz and cache results
    contact = args.contact or os.environ.get("SEEKSORTER_CONTACT")
    agent = f"seeksorter/{__version__}" + (f" ( {contact} )" if contact else "")
    mb = MusicBrainz(args.mb_cache, agent)
    try:
        total = len(plan.albums)
        for i, album in enumerate(plan.albums, 1):
            if sys.stderr.isatty():
                print(f"\rmatching albums on MusicBrainz… {i}/{total}", end="", file=sys.stderr, flush=True)
            album.match = identify(album.album, mb)
        if sys.stderr.isatty():
            print("\r" + " " * 50 + "\r", end="", file=sys.stderr)
    finally:
        mb.close()


def _folder(path: Path) -> Path:
    return path.expanduser().resolve()


def _write_reports(args: argparse.Namespace, plan) -> None:
    if args.csv:
        write_csv(plan, args.csv)
        print(f"Wrote {args.csv}")
    if args.json:
        write_json(plan, args.json)
        print(f"Wrote {args.json}")


def cmd_scan(args: argparse.Namespace) -> int:
    source = _folder(args.source)
    if not source.is_dir():
        print(f"error: {source} is not a folder", file=sys.stderr)
        return 2
    library = _folder(args.library) if args.library else None
    plan, counts = _make_plan(source, library)
    if not args.no_match:
        _match_albums(plan, args)
    print_summary(plan, counts, sys.stdout, verbose=args.verbose, tree=args.tree)
    _write_reports(args, plan)
    return 0


@contextmanager
def _locked(db_path: Path):
    # Only one run at a time may touch the library
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with open(db_path.with_suffix(".lock"), "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("error: another seeksorter run is already using this journal")
        yield


def cmd_run(args: argparse.Namespace) -> int:
    source = _folder(args.source)
    if not source.is_dir():
        print(f"error: {source} is not a folder", file=sys.stderr)
        return 2
    library = _folder(args.library)
    roots = Roots(
        source=source,
        library=library,
        review=_folder(args.review) if args.review else library.parent / "_review",
    )
    problems = check_roots(roots)
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 2

    plan, counts = _make_plan(source, library)
    title = "seeksorter run" if args.apply else "seeksorter run: read-only mode (add --apply to move files)"
    print_summary(plan, counts, sys.stdout, verbose=args.verbose, tree=args.tree, title=title)
    _write_reports(args, plan)
    if not args.apply:
        return 0

    with _locked(args.db):
        journal = Journal(args.db)
        result = apply_plan(plan, roots, journal)
        journal.close()

    print(f"Run {result.run_id}: moved {result.moved['library']} file(s) to the library, "
          f"{result.moved['review']} to {roots.review.name}/")
    if result.waiting:
        print(f"Left in place because release type unknown (needs a MusicBrainz lookup): {len(result.waiting)} album(s)")
    for label, reason in result.skipped:
        print(f"Skipped {label}: {reason}")
    for error in result.errors:
        print(f"error: {error}", file=sys.stderr)
    print(f"Undo with: seeksorter undo {result.run_id}")
    return 1 if result.errors else 0


def cmd_undo(args: argparse.Namespace) -> int:
    if not args.db.exists():
        print(f"error: no journal at {args.db}", file=sys.stderr)
        return 2
    with _locked(args.db):
        journal = Journal(args.db)
        if args.list:
            for run in journal.runs():
                state = f"undone {run['undone_at']}" if run["undone_at"] else f"{run['files']} file(s)"
                print(f"{run['id']:>4}  {run['started_at']}  {run['source']}  ({state})")
            return 0
        run_id = args.run_id or journal.latest_run_id()
        if run_id is None:
            print("nothing to undo")
            return 0
        restored, problems = undo_run(journal, run_id)
        journal.close()
    print(f"Run {run_id}: restored {restored} file(s)")
    for problem in problems:
        print(f"warning: {problem}", file=sys.stderr)
    return 1 if problems else 0


def _add_report_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--csv", type=Path, help="write a per-album CSV report")
    p.add_argument("--json", type=Path, help="write a full plan (every file move) JSON report")
    p.add_argument("--tree", action="store_true", help="print the resulting library tree")
    p.add_argument("-v", "--verbose", action="store_true", help="show moved files and warnings")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="seeksorter", description=__doc__)
    parser.add_argument("--version", action="version", version=f"seeksorter {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "scan",
        help="dry run: match every album on MusicBrainz and show where it would go (read-only)",
        description="Read tags, group albums, and print the planned library layout. Nothing is moved or modified.",
    )
    p.add_argument("source", type=Path, help="folder to scan, e.g. ~/Music")
    p.add_argument("--library", type=Path, help="existing library folder")
    p.add_argument("--no-match", action="store_true", help="skip the MusicBrainz lookups")
    p.add_argument("--contact", help="contact (email or URL) for the MusicBrainz User-Agent (or set SEEKSORTER_CONTACT)")
    p.add_argument("--mb-cache", type=Path, default=DEFAULT_MB_CACHE, help=f"lookup cache (default: {DEFAULT_MB_CACHE})")
    _add_report_options(p)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser(
        "run",
        help="sort SOURCE into the library (dry run unless --apply)",
        description="Plan how to sort SOURCE into LIBRARY and move the files (with --apply). "
        "Albums that need a human go to _review/",
    )
    p.add_argument("source", type=Path, help="folder to sort, e.g. ~/Music/downloads")
    p.add_argument("--library", type=Path, required=True, help="library folder, e.g. ~/Music/library")
    p.add_argument("--review", type=Path, help="default: _review next to the library folder")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"journal (default: {DEFAULT_DB})")
    p.add_argument("--apply", action="store_true", help="actually move the files")
    _add_report_options(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("undo", help="move the files of a run back where they came from")
    p.add_argument("run_id", type=int, nargs="?", help="ID of the run to undo (default: last run)")
    p.add_argument("--list", action="store_true", help="print alist of past runs")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"journal (default: {DEFAULT_DB})")
    p.set_defaults(func=cmd_undo)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
