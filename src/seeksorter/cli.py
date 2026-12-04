from __future__ import annotations

import argparse
import fcntl
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from . import __version__
from .apply import Roots, apply_plan, check_roots, undo_run
from .config import UNTAGGABLE_EXTS, Config
from .group import Grouping, group
from .identify import AMBIGUOUS, API_ERROR, NO_MATCH, Match, identify
from .journal import Journal
from .plan import HELD, READY, REVIEW, build_plan
from .providers.coverart import CoverArt
from .providers.musicbrainz import MusicBrainz
from .report import print_summary, write_csv, write_json
from .scan import scan
from .tag import _fill_art, write_album

DEFAULT_DB = Path("data/seeksorter.db")
DEFAULT_MB_CACHE = Path("data/musicbrainz.db")


def _progress(n: int) -> None:
    if n % 100 == 0:
        print(f"\rreading tags… {n} files", end="", file=sys.stderr, flush=True)


def _scan_group(source: Path):
    config = Config()
    result = scan(source, progress=_progress if sys.stderr.isatty() else None)
    if sys.stderr.isatty():
        print("\r" + " " * 40 + "\r", end="", file=sys.stderr)
    return result, group(result), config


def _user_agent(args: argparse.Namespace) -> str:
    contact = args.contact or os.environ.get("SEEKSORTER_CONTACT")
    return f"seeksorter/{__version__}" + (f" ( {contact} )" if contact else "")


def _match_list(albums, mb_cache: Path, user_agent: str) -> dict[int, Match]:
    # Look every album up on MusicBrainz and cache results
    mb = MusicBrainz(mb_cache, user_agent)
    matches: dict[int, Match] = {}
    try:
        total = len(albums)
        for i, album in enumerate(albums, 1):
            if sys.stderr.isatty():
                print(f"\rmatching albums on MusicBrainz… {i}/{total}", end="", file=sys.stderr, flush=True)
            matches[id(album)] = identify(album, mb)
        if sys.stderr.isatty():
            print("\r" + " " * 50 + "\r", end="", file=sys.stderr)
    finally:
        mb.close()
    return matches


def _write_matched(
    grouping: Grouping, matches: dict[int, Match], covers: CoverArt, skip: set[int] | None = None
) -> tuple[int, dict[int, str]]:
    skip = skip or set()
    targets = []
    for album in grouping.albums:
        match = matches.get(id(album))
        if not match or not match.chosen or id(album) in skip:
            continue
        if any(t.ext in UNTAGGABLE_EXTS for t in album.tracks):
            continue
        targets.append(album)
    failed: dict[int, str] = {}
    tagged = 0
    for i, album in enumerate(targets, 1):
        if sys.stderr.isatty():
            print(f"\rwriting tags… {i}/{len(targets)}", end="", file=sys.stderr, flush=True)
        chosen = matches[id(album)].chosen
        if chosen is None:
            continue
        result = write_album(album, chosen.release, covers, embed=False)
        if result.ok:
            tagged += 1
        else:
            failed[id(album)] = result.failed[0][1]
    if sys.stderr.isatty():
        print("\r" + " " * 40 + "\r", end="", file=sys.stderr)
    pending = [
        album for album in targets
        if id(album) not in failed and any(not track.has_art for track in album.tracks)
    ]
    if pending and sys.stderr.isatty():
        print("\rfetching cover art…", end="", file=sys.stderr, flush=True)
    for album in pending:
        chosen = matches[id(album)].chosen
        if chosen is not None:
            _fill_art(album, chosen.release, covers)
    if pending and sys.stderr.isatty():
        print("\r" + " " * 40 + "\r", end="", file=sys.stderr, flush=True)
    return tagged, failed


def _apply_match_outcomes(plan, failed: dict[int, str]) -> None:
    # Decide from the match now that tags (when there was one) are on the files.
    for album in plan.albums:
        match = album.match
        if match is None:
            continue
        if match.status == API_ERROR:
            album.status = HELD  # leave it, so the next run can try again
            continue
        if id(album.album) in failed:
            album.status = REVIEW
            album.issues.append(f"tag_write_failed: {failed[id(album.album)]}")
            continue
        if match.status in (NO_MATCH, AMBIGUOUS):
            album.status = REVIEW
            album.issues.append(match.status if not match.reason else f"{match.status}: {match.reason}")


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
    result, grouping, config = _scan_group(source)
    matches = {} if args.no_match else _match_list(grouping.albums, args.mb_cache, _user_agent(args))
    plan = build_plan(grouping, result.root, config, library_root=library, matches=matches)
    for album in plan.albums:
        album.match = matches.get(id(album.album))
    _apply_match_outcomes(plan, {})
    counts = {"audio": len(result.tracks), "lyrics": len(result.lyrics), "other": len(result.others)}
    print_summary(plan, counts, sys.stdout, verbose=args.verbose, tree=args.tree)
    _write_reports(args, plan)
    return 0


class JournalBusy(RuntimeError):
    """Another seeksorter run is using this journal."""


@contextmanager
def _locked(db_path: Path):
    # Only one run at a time may touch the library
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with open(db_path.with_suffix(".lock"), "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise JournalBusy("another seeksorter run is already using this journal")
        yield


def _confirm(plan, args: argparse.Namespace) -> bool:
    ready = plan.count(READY)
    review = plan.count(REVIEW) + len(plan.unassigned)
    if ready == 0 and review == 0:
        return False
    what = "move files" if args.no_match else "write tags and cover art, then move files"
    question = f"This will {what}:\n\t{ready} album(s) to the library\n\t{review} album(s) to review\nContinue?"
    if args.yes:
        print(question + " yes")
        return True
    if not sys.stdin.isatty():
        print("Not a terminal: pass --yes to go ahead without asking.", file=sys.stderr)
        return False
    return input(question + " [y/N] ").strip().lower() in ("y", "yes")


def _commit(
    source: Path,
    library: Path,
    review: Path,
    db: Path,
    mb_cache: Path,
    user_agent: str,
    grouping: Grouping,
    matches: dict[int, Match],
    *,
    no_match: bool = False,
    skip: set[int] | None = None,
    cover_cache: Path | None = None,
):
    # Write tags and move. Skipped albums are sent to review.
    roots = Roots(source=source, library=library, review=review)
    problems = check_roots(roots)
    if problems:
        raise RuntimeError("; ".join(problems))
    skip = skip or set()
    with _locked(db):
        failed: dict[int, str] = {}
        tagged = 0
        if matches:
            covers = CoverArt(cover_cache or mb_cache.with_name("coverart.db"), user_agent)
            try:
                tagged, failed = _write_matched(grouping, matches, covers, skip=skip)
            finally:
                covers.close()
        plan = build_plan(grouping, source, Config(), library_root=library, matches=matches)
        for album in plan.albums:
            album.match = matches.get(id(album.album))
        if not no_match:
            _apply_match_outcomes(plan, failed)
        for album in plan.albums:
            if id(album.album) in skip:
                album.status = REVIEW
                album.issues = ["incomplete"]
        journal = Journal(db)
        applied = apply_plan(plan, roots, journal)
        journal.close()
    return applied, plan, tagged, failed, roots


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

    result, grouping, config = _scan_group(source)
    counts = {"audio": len(result.tracks), "lyrics": len(result.lyrics), "other": len(result.others)}
    matches = {} if args.no_match else _match_list(grouping.albums, args.mb_cache, _user_agent(args))

    def outcomes(plan, failed: dict[int, str]):
        for album in plan.albums:
            album.match = matches.get(id(album.album))
        if not args.no_match:
            _apply_match_outcomes(plan, failed)

    plan = build_plan(grouping, result.root, config, library_root=library, matches=matches)
    outcomes(plan, {})
    print_summary(plan, counts, sys.stdout, verbose=args.verbose, tree=args.tree)
    _write_reports(args, plan)

    if not _confirm(plan, args):
        print("Nothing was changed.")
        return 0

    applied, plan, tagged, failed, roots = _commit(
        source, library, roots.review, args.db, args.mb_cache, _user_agent(args),
        grouping, matches, no_match=args.no_match, cover_cache=args.cover_cache,
    )
    if matches:
        print(f"Tags: wrote {tagged} album(s)" + (f", {len(failed)} failed" if failed else ""))

    print(f"Run {applied.run_id}: moved {applied.moved['library']} file(s) to the library, "
          f"{applied.moved['review']} to {roots.review.name}/")
    unreachable = [a for a in plan.albums if a.match and a.match.status == API_ERROR]
    held = [a for a in plan.albums if a.status == HELD and a not in unreachable]
    if unreachable:
        print(f"Left in place because MusicBrainz could not be reached: {len(unreachable)} album(s)")
    if held:
        print(f"Left in place because the release type is unknown (run without --no-match): {len(held)} album(s)")
    for label, reason in applied.skipped:
        print(f"Skipped {label}: {reason}")
    for error in applied.errors:
        print(f"error: {error}", file=sys.stderr)
    print(f"Undo with: seeksorter undo {applied.run_id}")
    return 1 if applied.errors else 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import Service, Settings

    library = _folder(args.library)
    downloads = _folder(args.downloads)
    review = _folder(args.review) if args.review else library.parent / "_review"
    problems = check_roots(Roots(source=downloads, library=library, review=review))
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 2
    token = args.token or os.environ.get("SEEKSORTER_TOKEN") or ""
    if not token:
        print("error: set --token or SEEKSORTER_TOKEN", file=sys.stderr)
        return 2
    settings = Settings(
        downloads=downloads,
        downloads_prefix=args.downloads_prefix or str(downloads),
        library=library,
        review=review,
        db=args.db,
        mb_cache=args.mb_cache,
        cover_cache=args.cover_cache,
        user_agent=_user_agent(args),
        token=token,
        settle_minutes=args.settle_minutes,
        retry_minutes=args.retry_minutes,
        give_up_hours=args.give_up_hours,
        sweep_minutes=args.sweep_minutes,
        host=args.host,
        port=args.port,
    )
    print(f"Listening on http://{args.host}:{args.port}/hook")
    Service(settings).serve()
    return 0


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
    p.add_argument("--contact", help="contact (email or URL) for the MusicBrainz User-Agent (or set SEEKSORTER_CONTACT as an environment variable)")
    p.add_argument("--mb-cache", type=Path, default=DEFAULT_MB_CACHE, help=f"lookup cache (default: {DEFAULT_MB_CACHE})")
    _add_report_options(p)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser(
        "run",
        help="sort SOURCE into the library (shows the plan, then asks before changing anything)",
        description="Look each album up on MusicBrainz, show the plan, write tags, and move the files."
        "Albums that need a human go to _review/.",
    )
    p.add_argument("source", type=Path, help="folder to sort, e.g. ~/Music/downloads")
    p.add_argument("--library", type=Path, required=True, help="library folder, e.g. ~/Music/library")
    p.add_argument("--review", type=Path, help="default: _review next to the library folder")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"journal (default: {DEFAULT_DB})")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    p.add_argument("--no-match", action="store_true", help="skip the MusicBrainz lookups and tag writing")
    p.add_argument("--contact", help="contact (email or URL) for the MusicBrainz User-Agent (or set SEEKSORTER_CONTACT as an environment variable)")
    p.add_argument("--mb-cache", type=Path, default=DEFAULT_MB_CACHE, help=f"lookup cache (default: {DEFAULT_MB_CACHE})")
    p.add_argument("--cover-cache", type=Path, help="cover-art lookup cache (default: coverart.db next to --mb-cache)")
    _add_report_options(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser(
        "serve",
        help="watch an slskd downloads folder and sort it",
        description="Listen for slskd's DownloadDirectoryComplete webhook and sort the album from the folder. "
        "The downloads folder is also scanned every 30 minutes if a webhook is missed. "
        "An album that is missing tracks inside a disc that is present waits up to 24 hours, then goes to review.",
    )
    p.add_argument("--downloads", type=Path, required=True, help="the folder that albums are downloaded into")
    p.add_argument("--downloads-prefix", help="path slskd uses for the downloads folder in the webhook (default: the same as --downloads)")
    p.add_argument("--library", type=Path, required=True, help="library folder")
    p.add_argument("--review", type=Path, help="default: _review next to the library folder")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"journal (default: {DEFAULT_DB})")
    p.add_argument("--token", help="shared secret slskd sends in the X-Seeksorter-Token header (or set SEEKSORTER_TOKEN as an environment variable)")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8123)
    p.add_argument("--settle-minutes", type=float, default=2, help="how long a folder must sit unchanged before it is sorted")
    p.add_argument("--retry-minutes", type=float, default=30, help="how often a short album is tried again")
    p.add_argument("--give-up-hours", type=float, default=24, help="after this, a short album goes to review")
    p.add_argument("--sweep-minutes", type=float, default=30, help="how often folders with no webhook are picked up")
    p.add_argument("--contact", help="contact (email or URL) for the MusicBrainz User-Agent (or set SEEKSORTER_CONTACT as an environment variable)")
    p.add_argument("--mb-cache", type=Path, default=DEFAULT_MB_CACHE, help=f"lookup cache (default: {DEFAULT_MB_CACHE})")
    p.add_argument("--cover-cache", type=Path, help="cover-art lookup cache (default: coverart.db next to --mb-cache)")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("undo", help="move the files of a run back where they came from")
    p.add_argument("run_id", type=int, nargs="?", help="ID of the run to undo (default: last run)")
    p.add_argument("--list", action="store_true", help="print a list of past runs")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"journal (default: {DEFAULT_DB})")
    p.set_defaults(func=cmd_undo)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except JournalBusy as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
