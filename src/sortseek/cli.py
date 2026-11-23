from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .config import Config
from .group import group
from .plan import build_plan
from .report import print_summary, write_csv, write_json
from .scan import scan


def _progress(n: int) -> None:
    if n % 100 == 0:
        print(f"\rreading tags… {n} files", end="", file=sys.stderr, flush=True)


def cmd_scan(args: argparse.Namespace) -> int:
    source: Path = args.source.expanduser().resolve()
    if not source.is_dir():
        print(f"error: {source} is not a folder", file=sys.stderr)
        return 2

    config = Config()
    result = scan(source, config, progress=_progress if sys.stderr.isatty() else None)
    if sys.stderr.isatty():
        print("\r" + " " * 40 + "\r", end="", file=sys.stderr)

    grouping = group(result)
    library = args.library.expanduser().resolve() if args.library else None
    plan = build_plan(grouping, result.root, result.junk, config, library_root=library)

    counts = {
        "audio": len(result.tracks),
        "lyrics": len(result.lyrics),
        "other": len(result.others),
        "junk": len(result.junk),
    }
    print_summary(plan, counts, sys.stdout, verbose=args.verbose, tree=args.tree)

    if args.csv:
        write_csv(plan, args.csv)
        print(f"Wrote {args.csv}")
    if args.json:
        write_json(plan, args.json)
        print(f"Wrote {args.json}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sortseek", description=__doc__)
    parser.add_argument("--version", action="version", version=f"sortseek {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "scan",
        help="dry run: show where every album in a folder would go (read-only)",
        description="Read tags in SOURCE, group files into albums and print the planned "
        "library layout. Nothing is moved or modified.",
    )
    p.add_argument("source", type=Path, help="folder to scan, e.g. ~/Music")
    p.add_argument("--library", type=Path, help="existing library folder")
    p.add_argument("--csv", type=Path, help="write a per-album CSV report")
    p.add_argument("--json", type=Path, help="write a full plan (every file move) JSON report")
    p.add_argument("--tree", action="store_true", help="print the resulting library tree")
    p.add_argument("-v", "--verbose", action="store_true", help="show moved files and warnings")
    p.set_defaults(func=cmd_scan)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
