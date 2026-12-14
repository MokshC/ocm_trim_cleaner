#!/usr/bin/env python3
# Moksh Chitkara
# OCM Trim Cleaner v1.2.0
# Last Updated: Dec 14th 2026
# Copyright (C) 2026  Moksh Chitkara
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>
"""
Cleans up camera-original media trimmed by DaVinci Resolve's Media Management,
which adds a segment suffix (_S001, _S002, ...) to every trimmed clip:

    Name_S001.mov            ->  S001/Name.mov
    Name_S001.RDC/  (R3D)    ->  S001/Name.RDC/
    Name_S001/  (image seq)  ->  Name/        (all segments merged into one folder)

Every move is planned first. If something is already at a destination, or two
items would end up at the same place, it shows both with their size, dates and
media details and asks what to do, before anything is touched. "Overwrite if
identical" only overwrites once an MD5 check shows the two are the same.
Nothing is ever deleted: an item that gets overwritten is set aside in an
ocm_trim_cleaner_replaced_<time> folder. Each real run writes a manifest CSV
that --undo uses to put it all back.
"""

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from functools import lru_cache
from pathlib import Path

DEFAULT_SUFFIX = r"_S\d{3}"
MANIFEST_PREFIX = "ocm_trim_cleaner_manifest"
REPLACED_PREFIX = "ocm_trim_cleaner_replaced"
CONFLICT_MODES = ("ask", "skip", "overwrite", "overwrite-identical", "keep-both", "stop")
CHOICES = {"o": "overwrite", "i": "overwrite-identical", "s": "skip", "k": "keep-both",
           "a": "stop"}
FFPROBE = shutil.which("ffprobe")


class Abort(Exception):
    """The user chose to stop while conflicts were being settled."""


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
    p.add_argument("--on-conflict", choices=CONFLICT_MODES, default="ask",
                   help="When something is already at a destination: ask each time "
                        "(default), or always skip, overwrite, keep-both, or stop. "
                        "overwrite-identical overwrites the ones an MD5 check shows are "
                        "the same and asks about the rest. Without a terminal to ask in, "
                        "anything left to ask about stops the run.")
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

def key(path):
    """Compare paths the way macOS and exFAT volumes do: A.mov and a.MOV are the same."""
    return str(path).casefold()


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
            if name.startswith(REPLACED_PREFIX):  # what an earlier run set aside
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


def parent_problem(src, dst):
    """A file sitting where dst needs a folder, or None."""
    for parent in dst.parents:
        if parent.exists():
            if not parent.is_dir():
                return f"{parent} is a file, but a folder is needed there for {src}"
            return None
    return None


def blocking_problems(moves):
    """Problems that no answer to a question can fix."""
    sources = {key(src) for src, _ in moves}
    problems = []
    for src, dst in moves:
        problem = parent_problem(src, dst)
        if problem:
            problems.append(problem)
        if key(dst) in sources:
            problems.append(f"{dst} is moved by this run and is also where {src} would go")
    return problems


def find_conflicts(moves, vacated=frozenset()):
    """
    Anything that would overwrite, collide, or need a folder where a file sits.
    vacated: keys of paths that will have been moved away before these moves run.
    """
    problems = []
    seen = {}
    for src, dst in moves:
        k = key(dst)
        if k in seen:
            problems.append(f"{src} and {seen[k]} would both end up at {dst}")
        else:
            seen[k] = src
        if k not in vacated and (dst.exists() or dst.is_symlink()):
            problems.append(f"{dst} already exists (would be overwritten by {src})")
        problem = parent_problem(src, dst)
        if problem:
            problems.append(problem)
    return problems


# ---------------------------------------------------------------- describing

def human_size(n, exact=True):
    size = float(n)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            break
        size /= 1000
    if unit == "bytes":
        return f"{n:,} bytes"
    return f"{size:.2f} {unit}" + (f" ({n:,} bytes)" if exact else "")


def fmt_time(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def fmt_duration(seconds):
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{int(h):02}:{int(m):02}:{s:05.2f}"


def probe(path):
    """Codec, resolution, frame rate, duration and timecode, if ffprobe is installed."""
    if FFPROBE is None or not path.is_file():
        return None
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=30)
        data = json.loads(out.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None

    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    format_name = fmt.get("format_name", "")
    still = format_name == "image2" or format_name.endswith("_pipe")   # one frame of a sequence

    parts = []
    if video.get("codec_name"):
        parts.append(video["codec_name"])
    if video.get("width") and video.get("height"):
        parts.append(f"{video['width']}x{video['height']}")
    if not still:
        num, _, den = (video.get("avg_frame_rate") or "").partition("/")
        try:
            parts.append(f"{float(num) / float(den or 1):.3f}".rstrip("0").rstrip(".") + " fps")
        except (ValueError, ZeroDivisionError):
            pass
        try:
            parts.append(fmt_duration(float(fmt["duration"])))
        except (KeyError, ValueError):
            pass
    for tags in [s.get("tags", {}) for s in streams] + [fmt.get("tags", {})]:
        if tags.get("timecode"):
            parts.append(f"TC {tags['timecode']}")
            break
    return ", ".join(parts) or None


@lru_cache(maxsize=None)
def path_info(path):
    """Size, dates and media details for one file or folder."""
    try:
        st = path.lstat()
    except OSError as e:
        return {"error": str(e)}
    info = {"modified": st.st_mtime,
            "created": getattr(st, "st_birthtime", None),   # macOS and Windows only
            "media": None}
    if path.is_symlink():
        info["kind"] = f"link to {os.readlink(path)}"
        info["size"] = None
    elif path.is_dir():
        count = total = 0
        for dirpath, _, filenames in os.walk(path):
            count += len(filenames)
            for f in filenames:
                try:
                    total += os.lstat(os.path.join(dirpath, f)).st_size
                except OSError:
                    pass
        info["kind"] = f"folder of {count:,} files"
        info["size"] = total
    else:
        info["kind"] = "file"
        info["size"] = st.st_size
        info["media"] = probe(path)
    return info


def info_lines(info):
    if "error" in info:
        return [f"Could not read it: {info['error']}"]
    lines = []
    if info["kind"] != "file":
        lines.append(f"Type      {info['kind']}")
    if info["size"] is not None:
        lines.append(f"Size      {human_size(info['size'])}")
    lines.append(f"Modified  {fmt_time(info['modified'])}")
    if info["created"]:
        lines.append(f"Created   {fmt_time(info['created'])}")
    if info["media"]:
        lines.append(f"Media     {info['media']}")
    return lines


def comparison(old, new):
    """One line on how the incoming item differs from the one in its way."""
    if "error" in old or "error" in new:
        return None
    notes = []
    if old["size"] is not None and new["size"] is not None:
        diff = new["size"] - old["size"]
        if diff == 0:
            notes.append("same size")
        else:
            notes.append(f"incoming is {human_size(abs(diff), exact=False)} "
                         f"{'larger' if diff > 0 else 'smaller'}")
    dt = new["modified"] - old["modified"]
    if abs(dt) < 1:
        notes.append("same modified time")
    else:
        notes.append(f"incoming was modified {'later' if dt > 0 else 'earlier'}")
    if old["media"] and new["media"]:
        notes.append("same media details" if old["media"] == new["media"]
                     else "different media details")
    text = "; ".join(notes)
    return text[:1].upper() + text[1:]


@lru_cache(maxsize=None)
def md5_of(path):
    """MD5 of a file, the same as md5sum gives. For a folder, one MD5 over the
    relative path and MD5 of every file in it. None for a link."""
    if path.is_symlink():
        return None
    h = hashlib.md5()
    if path.is_dir():
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames.sort()
            for f in sorted(filenames):
                p = Path(dirpath, f)
                h.update(f"{p.relative_to(path).as_posix()}\0{md5_of(p)}\n".encode())
        return h.hexdigest()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_identical(a, b, label):
    """
    Whether a and b are the same, printing one line that says so. Only reads them
    for an MD5 when type, size and media details already match. Dates are not
    compared: a copy of a file usually gets new dates.
    """
    old, new = path_info(a), path_info(b)
    why = None
    if "error" in old or "error" in new:
        why = "one of them could not be read"
    elif old["size"] is None or new["size"] is None:
        why = "links are not compared"
    elif old["kind"] != new["kind"]:
        why = f"{old['kind']} vs {new['kind']}"
    elif old["size"] != new["size"]:
        why = "sizes differ"
    elif old["media"] != new["media"]:
        why = "media details differ"
    if why:
        print(f"{label}: not identical ({why})")
        return False

    print(f"{label}: same metadata, checking MD5 ({human_size(old['size'], exact=False)} "
          "each)...", end="", flush=True)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:     # both at once: they may be on
            ha, hb = pool.map(md5_of, (a, b))              # different drives
    except OSError as e:
        print(f" could not read them: {e}")
        return False
    if ha is None or hb is None or ha != hb:
        print(f" different (MD5 {ha} vs {hb})")
        return False
    print(f" identical (MD5 {ha}), will overwrite")
    return True


def show_conflict(where, root, occupant, planned, incoming):
    old, new = path_info(occupant), path_info(incoming)
    print(f"\n{where}")
    label = "Also moving there" if planned else "Already there"
    for title, path, info in ((label, occupant, old), ("Incoming", incoming, new)):
        print(f"  {title}: {path.relative_to(root)}")
        for line in info_lines(info):
            print(f"      {line}")
    note = comparison(old, new)
    if note:
        print(f"  {note}.")


# ---------------------------------------------------------------- deciding

def ask_choice(replaced_name, dup_name, show_options=True):
    """Ask what to do with one conflict. Returns (choice, applies_to_all_remaining)."""
    if show_options:
        print(f"    o  overwrite              move the incoming one in; the other one goes to "
              f"{replaced_name}/ (not deleted)")
        print("    i  overwrite if identical check MD5 first; overwrite only if they match")
        print("    s  skip                   leave the incoming one where it is")
        print(f"    k  keep both              move the incoming one in as {dup_name}")
        print("    a  abort                  stop now; nothing has been changed yet")
        print("    Capital O, I, S or K does that for this and every remaining conflict.")
    while True:
        try:
            answer = input("  Choice: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return "stop", False
        if answer in ("O", "I", "S", "K"):
            return CHOICES[answer.lower()], True
        if answer.lower() in CHOICES:
            return CHOICES[answer.lower()], False
        print("  Type o, i, s, k or a (or O, I, S, K for every remaining conflict).")


def unique_path(path, taken, try_plain=False):
    """path, or path with _dup1, _dup2 ... before the extension, wherever nothing is."""
    candidates = [path] if try_plain else []
    n = 1
    while True:
        candidates.append(path.with_name(f"{path.stem}_dup{n}{path.suffix}"))
        for cand in candidates:
            if key(cand) not in taken and not (cand.exists() or cand.is_symlink()):
                return cand
        candidates.clear()
        n += 1


def count_conflicts(moves):
    seen, n = set(), 0
    for _, dst in moves:
        k = key(dst)
        if k in seen or dst.exists() or dst.is_symlink():
            n += 1
        seen.add(k)
    return n


def resolve_conflicts(moves, root, replaced_root, policy, can_ask):
    """
    Settle every destination that is taken, before anything is moved. A destination
    is taken when something is already there, or when an earlier item of this run
    is headed for the same place.

    policy   None to decide each one, or skip, overwrite, keep-both or
             overwrite-identical to settle them all that way (overwrite-identical
             only settles the ones an MD5 check shows are the same)
    can_ask  whether to ask about the rest; if not, they are listed and left out
    Returns (set_aside, moves, left, unresolved, identical):
        set_aside   (existing, replaced_path) moves to run before all the others
        moves       the (src, dst) moves to run, with every destination settled
        left        sources that stay where they are
        unresolved  conflicts that were listed because there was no one to ask
        identical   how many of the overwrites an MD5 check showed were identical
    Raises Abort if the answer is to stop.
    """
    total = count_conflicts(moves)
    final = []              # [src, dst] in plan order
    planned = {}            # key(dst) -> index into final
    taken = set()           # keys of every destination in use, replaced folder included
    set_aside, set_aside_keys = [], set()
    left = []
    unresolved = identical = number = 0
    remembered = policy

    def place(src, dst):
        planned[key(dst)] = len(final)
        taken.add(key(dst))
        final.append([src, dst])

    def replaced_path(dst):
        path = unique_path(replaced_root / dst.relative_to(root), taken, try_plain=True)
        taken.add(key(path))
        return path

    for src, dst in moves:
        k = key(dst)
        if k in planned:
            occupant, is_planned = final[planned[k]][0], True
        elif k not in set_aside_keys and (dst.exists() or dst.is_symlink()):
            occupant, is_planned = dst, False
        else:
            place(src, dst)
            continue

        number += 1
        where = f"Conflict {number} of {max(total, number)}: {dst.relative_to(root)}"
        dup = unique_path(dst, taken)
        choice, same = None, False
        if remembered == "overwrite-identical":
            same = check_identical(occupant, src, where)
            if same:
                choice = "overwrite"
        elif remembered:
            choice = remembered
            print(f"{where}: {choice}"
                  + (f" (incoming becomes {dup.name})" if choice == "keep-both" else ""))

        if choice is None:
            show_conflict(where, root, occupant, is_planned, src)
            if not can_ask:
                unresolved += 1
                choice = "skip"         # leave it out so later conflicts are still found
            show_options = True
            while choice is None:
                answer, for_all = ask_choice(replaced_root.name, dup.name, show_options)
                if for_all:
                    remembered = answer
                if answer != "overwrite-identical":
                    choice = answer
                elif check_identical(occupant, src, "  Overwrite if identical"):
                    choice, same = "overwrite", True
                else:
                    print("  So it was not overwritten. Choose again.")
                    show_options = False

        if choice == "stop":
            raise Abort()
        if choice == "skip":
            left.append(src)
        elif choice == "keep-both":
            place(src, dup)
        elif choice == "overwrite":
            identical += same
            if is_planned:      # the other one is from this run: send it aside instead
                final[planned.pop(k)][1] = replaced_path(dst)
            else:
                set_aside.append((dst, replaced_path(dst)))
                set_aside_keys.add(k)
            place(src, dst)

    return set_aside, [tuple(m) for m in final], left, unresolved, identical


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


def stop(problems):
    sys.stdout.flush()                              # keep the report above this when piped
    print("\nStopped before changing anything:", file=sys.stderr)
    for p in problems:
        print(f"  {p}", file=sys.stderr)
    return 2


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

    problems = blocking_problems(moves)
    if problems:
        return stop(problems)

    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    replaced_root = root / f"{REPLACED_PREFIX}_{stamp}"
    can_ask = (sys.stdin is not None and sys.stdin.isatty() and not args.dry_run
               and args.on_conflict != "stop")
    policy = None if args.on_conflict in ("ask", "stop") else args.on_conflict
    try:
        set_aside, moves, left, unresolved, identical = resolve_conflicts(
            moves, root, replaced_root, policy, can_ask)
    except (Abort, KeyboardInterrupt):
        print("\nStopped before changing anything.", file=sys.stderr)
        return 2

    if unresolved:
        if args.dry_run and args.on_conflict != "stop":
            print(f"\n{unresolved} conflict(s): a real run will ask what to do with each.")
        else:
            if args.on_conflict == "stop":
                why, how = "--on-conflict is stop", "Leave it out to be asked about each one"
            else:
                why, how = "there is no terminal to ask in", "Run it in a terminal to be asked"
            return stop([f"{unresolved} conflict(s), and {why}.",
                         f"{how}, or pick --on-conflict skip, overwrite or keep-both "
                         "to settle them all the same way."])

    # every destination should now be free; check again before touching anything
    problems = find_conflicts(set_aside + moves, vacated={key(s) for s, _ in set_aside})
    if problems:
        return stop(problems)

    n_replaced = len(set_aside) + sum(1 for _, d in moves if replaced_root in d.parents)
    if n_replaced:
        same = f" ({identical} of them identical, checked by MD5)" if identical else ""
        print(f"{n_replaced} item(s) being overwritten will be set aside in "
              f"{replaced_root.name}/{same}.")
    if left and not unresolved:
        print(f"{len(left)} item(s) will be left where they are.")

    if args.dry_run:
        print("Dry run: nothing was changed.")
        return 0

    manifest = args.manifest or root / f"{MANIFEST_PREFIX}_{stamp}.csv"
    with open(manifest, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["source", "destination", "kind"])

        def recorder(kind):
            def record(src, dst):
                writer.writerow([str(src), str(dst), kind])
                fh.flush()                          # usable for --undo even after a crash
            return record

        # move what is in the way first, so the incoming items have somewhere to go
        errors = run_moves(set_aside, args.jobs, args.verbose, recorder("set-aside"))
        set_aside_failed = bool(errors)
        if not set_aside_failed:
            errors = run_moves(moves, args.jobs, args.verbose, recorder("move"))

    print(f"Manifest: {manifest}")
    if set_aside_failed:
        errors.append("Nothing else was moved, because something in the way "
                      "could not be set aside.")

    kept = {key(src.parent) for src in left}
    for op in ([] if set_aside_failed else ops):
        if op["rmdir"] is not None:
            try:
                op["rmdir"].rmdir()
            except OSError:
                if key(op["rmdir"]) in kept:
                    print(f"Kept {op['rmdir']} (it still holds skipped items)")
                else:
                    errors.append(f"Left {op['rmdir']} in place (not empty)")

    if n_replaced:
        print(f"Overwritten items are in {replaced_root} "
              "(delete it once you're happy, or use --undo to put everything back).")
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
    # manifests from before v1.2.0 have no kind column: everything in them is a plain move
    moves = [(Path(r["destination"]), Path(r["source"])) for r in rows
             if (r.get("kind") or "move") != "set-aside"]
    restores = [(Path(r["destination"]), Path(r["source"])) for r in rows
                if r.get("kind") == "set-aside"]
    everything = moves + restores
    if not everything:
        print("Manifest is empty; nothing to undo.")
        return 0

    problems = [f"{src} is missing" for src, _ in everything
                if not (src.exists() or src.is_symlink())]
    # the set-aside items go back where the moved items are now, once those have moved out
    problems += find_conflicts(everything, vacated={key(cur) for cur, _ in moves})
    if problems:
        return stop(problems)

    print(f"{len(everything)} items to put back.")
    if args.dry_run:
        for src, dst in everything:
            print(f"  {src} -> {dst}")
        print("Dry run: nothing was changed.")
        return 0

    errors = run_moves(moves, args.jobs, args.verbose, lambda s, d: None)
    errors += run_moves(restores, args.jobs, args.verbose, lambda s, d: None)

    # remove the S### / merged / .RDC / replaced folders the clean run created, if now empty
    emptied = set()
    for created, _ in everything:
        emptied.add(created.parent)
        if created.parent.suffix.upper() == ".RDC":
            emptied.add(created.parent.parent)
        for parent in created.parents:
            if parent.name.startswith(REPLACED_PREFIX):
                emptied.update(p for p in created.parents if len(p.parts) >= len(parent.parts))
                break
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
