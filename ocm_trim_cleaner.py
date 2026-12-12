#!/usr/bin/env python3
# Moksh Chitkara
# OCM Trim Cleaner v1.1.0
# Last Updated: Dec 11th 2026
# Copyright (C) 2026  Moksh Chitkara
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>
"""
Cleans up camera-original media trimmed by DaVinci Resolve's Media Management,
which adds a segment suffix (_S001, _S002, ...) to every trimmed clip:

    Name_S001.mov            ->  S001/Name.mov
    Name_S001.RDC/  (R3D)    ->  S001/Name.RDC/
    Name_S001/  (image seq)  ->  Name/        (all segments merged into one folder)

Every move is planned first. If anything would overwrite or collide, nothing is
touched. Each real run writes a manifest CSV that --undo uses to put it all back.
"""

import argparse
import csv
import os
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

DEFAULT_SUFFIX = r"_S\d{3}"
MANIFEST_PREFIX = "ocm_trim_cleaner_manifest"


# ---------------------------------------------------------------- arguments

def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="ocm_trim_cleaner", description="OCM Trim Cleaner")
    p.add_argument("directory_path", nargs="?", type=Path, help="Directory to clean")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="Show what would happen without changing anything")
    p.add_argument("-r", "--recursive", action="store_true",
                   help="Also clean inside subfolders (e.g. card or day folders)")
    p.add_argument("-v", "--verbose", action="store_true", help="Enable verbose output")
    p.add_argument("-j", "--jobs", type=int, default=8,
                   help="Moves to run at once (default: %(default)s; 1 = one at a time)")
    p.add_argument("--suffix", default=DEFAULT_SUFFIX,
                   help="Regex for the segment suffix (default: %(default)s)")
    p.add_argument("--manifest", type=Path,
                   help="Where to write the manifest CSV (default: inside directory_path)")
    p.add_argument("--undo", type=Path, metavar="MANIFEST",
                   help="Put everything back using a manifest from an earlier run")
    args = p.parse_args(argv)

    if args.undo is not None:
        if not args.undo.is_file():
            p.error(f"manifest '{args.undo}' does not exist")
    else:
        if args.directory_path is None:
            p.error("directory_path is required (unless using --undo)")
        if not args.directory_path.is_dir():
            p.error(f"'{args.directory_path}' does not exist or is not a directory")
    if args.jobs < 1:
        p.error("--jobs must be at least 1")
    try:
        re.compile(args.suffix)
    except re.error as e:
        p.error(f"--suffix is not a valid regex: {e}")
    return args


# ---------------------------------------------------------------- planning

def segment_folder(seg):
    """'_S001' -> 'S001'"""
    return seg.lstrip("_-. ") or seg


def plan(root, suffix, recursive):
    """
    Walk root and work out every move without touching anything.
    Returns (ops, skipped, errors). Each op is a dict:
        label     human-readable 'src -> dst' line
        moves     list of (src, dst) file/folder moves
        rmdir     source folder to delete once emptied, or None
    """
    # stem + segment suffix + optional extension of any length (.mov, .braw, .tiff, .R3D)
    name_re = re.compile(rf"^(?P<stem>.+)(?P<seg>{suffix})(?P<ext>\.[A-Za-z0-9]+)?$")
    ops, skipped, errors = [], [], []

    def visit(folder):
        try:
            entries = sorted(folder.iterdir(), key=lambda e: e.name)
        except OSError as e:
            errors.append(f"Could not read {folder}: {e}")
            return

        for entry in entries:
            name = entry.name
            if name.startswith("."):            # .DS_Store, ._AppleDouble files, etc.
                continue
            m = name_re.match(name)
            if m is None:
                if recursive and entry.is_dir() and not entry.is_symlink():
                    visit(entry)
                continue
            if entry.is_symlink():
                skipped.append(f"{entry} (symlink)")
                continue

            stem, seg, ext = m["stem"], m["seg"], m["ext"] or ""

            if entry.is_dir():
                if ext.upper() == ".RDC":                   # R3D clip folder
                    dest_dir = folder / segment_folder(seg) / (stem + ext)
                elif not ext:                               # image sequence
                    dest_dir = folder / stem
                else:
                    skipped.append(f"{entry} (folder with unexpected extension)")
                    continue
                try:
                    children = sorted(entry.iterdir(), key=lambda e: e.name)
                except OSError as e:
                    errors.append(f"Could not read {entry}: {e}")
                    continue
                ops.append({
                    "label": f"{entry.relative_to(root)}/ ({len(children)} items) -> "
                             f"{dest_dir.relative_to(root)}/",
                    "moves": [(c, dest_dir / c.name) for c in children],
                    "rmdir": entry,
                })
            elif entry.is_file():
                if not ext:
                    skipped.append(f"{entry} (file with no extension)")
                    continue
                dst = folder / segment_folder(seg) / (stem + ext)
                ops.append({
                    "label": f"{entry.relative_to(root)} -> {dst.relative_to(root)}",
                    "moves": [(entry, dst)],
                    "rmdir": None,
                })

    visit(root)
    return ops, skipped, errors


def find_conflicts(moves):
    """Anything that would overwrite, collide, or need a folder where a file sits."""
    problems = []
    seen = {}
    for src, dst in moves:
        # casefold: macOS and exFAT volumes usually treat A.mov and a.MOV as the same file
        key = str(dst).casefold()
        if key in seen:
            problems.append(f"{src} and {seen[key]} would both end up at {dst}")
        else:
            seen[key] = src
        if dst.exists() or dst.is_symlink():
            problems.append(f"{dst} already exists (would be overwritten by {src})")
        for parent in dst.parents:
            if parent.exists():
                if not parent.is_dir():
                    problems.append(f"{parent} is a file, but a folder is needed there for {src}")
                break
    return problems


# ---------------------------------------------------------------- doing

def move_one(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():          # re-check right before moving
        raise FileExistsError(f"{dst} already exists")
    shutil.move(str(src), str(dst))


def run_moves(moves, jobs, verbose, on_done):
    """Run moves in parallel. Calls on_done(src, dst) for each success. Returns error list."""
    errors = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(move_one, s, d): (s, d) for s, d in moves}
        for fut in as_completed(futures):
            src, dst = futures[fut]
            try:
                fut.result()
            except Exception as e:                  # surface thread errors instead of losing them
                errors.append(f"Failed to move {src} -> {dst}: {e}")
            else:
                on_done(src, dst)
                if verbose:
                    print(f"  moved {src} -> {dst}")
    return errors


def clean(args):
    root = args.directory_path.resolve()
    ops, skipped, errors = plan(root, args.suffix, args.recursive)

    for s in skipped:
        print(f"Skipping {s}")
    if errors:
        for e in errors:
            print(e, file=sys.stderr)
        return 1
    if not ops:
        print("Nothing to clean.")
        return 0

    moves = [mv for op in ops for mv in op["moves"]]
    if args.dry_run or args.verbose:
        for op in ops:
            print(op["label"])
    print(f"{len(ops)} clips/sequences, {len(moves)} items to move.")

    problems = find_conflicts(moves)
    if problems:
        print("\nStopped before changing anything:", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 2

    if args.dry_run:
        print("Dry run: nothing was changed.")
        return 0

    manifest = args.manifest or root / f"{MANIFEST_PREFIX}_{datetime.now():%Y%m%d-%H%M%S}.csv"
    with open(manifest, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["source", "destination"])

        def record(src, dst):
            writer.writerow([str(src), str(dst)])
            fh.flush()                              # usable for --undo even after a crash

        errors = run_moves(moves, args.jobs, args.verbose, record)

    for op in ops:
        if op["rmdir"] is not None:
            try:
                op["rmdir"].rmdir()
            except OSError:
                errors.append(f"Left {op['rmdir']} in place (not empty)")

    print(f"Manifest: {manifest}")
    if errors:
        for e in errors:
            print(e, file=sys.stderr)
        print(f"Finished with {len(errors)} problem(s).", file=sys.stderr)
        return 1
    print("Done!")
    return 0


def undo(args):
    with open(args.undo, newline="") as fh:
        rows = list(csv.DictReader(fh))
    moves = [(Path(r["destination"]), Path(r["source"])) for r in rows]
    if not moves:
        print("Manifest is empty; nothing to undo.")
        return 0

    problems = [f"{src} is missing" for src, _ in moves if not src.exists()]
    problems += find_conflicts(moves)
    if problems:
        print("Stopped before changing anything:", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 2

    print(f"{len(moves)} items to put back.")
    if args.dry_run:
        for src, dst in moves:
            print(f"  {src} -> {dst}")
        print("Dry run: nothing was changed.")
        return 0

    errors = run_moves(moves, args.jobs, args.verbose, lambda s, d: None)

    # remove the S### / merged / .RDC folders the clean run created, if now empty
    emptied = set()
    for created, _ in moves:
        emptied.add(created.parent)
        if created.parent.suffix.upper() == ".RDC":
            emptied.add(created.parent.parent)
    for d in sorted(emptied, key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass

    if errors:
        for e in errors:
            print(e, file=sys.stderr)
        return 1
    print("Undo complete.")
    return 0


def main(argv=None):
    args = parse_args(argv)
    return undo(args) if args.undo else clean(args)


if __name__ == "__main__":
    sys.exit(main())
