# OCM Trim Cleaner
When using media management in DaVinci Resolve it renames your files. This undoes that renaming without losing any files. If a file would get overwritten it asks you first. If you change your mind, you can undo it too.

## How to use
1. Run DaVinci Resolve's Media Management to an empty directory
2. Open terminal and type this command `python ./ocm_trim_cleaner.py /path/to/media`
It's that easy!
3. Optionally add `-n` or `--dry-run` first to see what it will do without changing anything
4. Optionally add `-v` or `--verbose` for more info when the program is running

## Arguments:

| Flags                                  | Description                                                     | Optional                                    |
|----------------------------------------|-----------------------------------------------------------------|---------------------------------------------|
| `directory_path`                       | Folder with your media                                          | **Required** (unless using `--undo`)        |
| `-h`, `--help`                         | Show this help message and exit                                 | Optional                                    |
| `-n`, `--dry-run`                      | Show what it will do without changing anything                  | Optional                                    |
| `-r`, `--recursive`                    | Also clean folders inside your media folder                     | Optional (defaults to the top folder only)  |
| `-v`, `--verbose`                      | Give more info while it runs                                    | Optional (defaults to off)                  |
| `-j JOBS`, `--jobs JOBS`               | How many files move at once                                     | Optional (defaults to 8)                    |
| `--suffix SUFFIX`                      | Change the pattern it looks for                                 | Optional (defaults to `_S\d{3}`)            |
| `--manifest MANIFEST`                  | Save the manifest somewhere else                                | Optional (defaults to your media folder)    |
| `--on-conflict MODE`                   | What to do if a file would get overwritten: `ask`, `skip`, `overwrite`, `overwrite-identical`, `keep-both` or `stop` | Optional (defaults to `ask`) |
| `--undo MANIFEST`                      | Put everything back using a manifest                            | Optional                                    |

## If a file would get overwritten
Sometimes a file is already where another one needs to go, or two segments have a file with the same name. When that happens it shows you both files with their size, dates and media info (codec, resolution, frame rate, duration and timecode). Then it asks you what to do:

- `o` overwrite: moves the new one in. The old one isn't deleted, it goes in an `ocm_trim_cleaner_replaced_<date>` folder
- `i` overwrite if identical: if both files have the same size and media info, it checks their MD5 and only overwrites if they match. Dates don't count since copies usually get new dates
- `s` skip: leaves the new one where it is
- `k` keep both: moves the new one in with `_dup1` added to its name
- `a` abort: stops without changing anything

Type a capital letter (`O`, `I`, `S` or `K`) to do the same thing for every file after it. That's handy for image sequences with lots of frames. With `I` it only asks you about the files that don't match.

It asks everything before it moves anything, so aborting is always safe. If you don't want to be asked, use `--on-conflict` to pick one answer for everything. If it can't ask you (like when it's run from another script), it stops before changing anything.

Media info needs `ffprobe`, which comes with ffmpeg. Without it you still get size and dates.

## Undoing it
Every run saves a manifest file in your media folder that lists everything it moved. To put it all back, type this command `python ./ocm_trim_cleaner.py --undo /path/to/media/ocm_trim_cleaner_manifest_<date>.csv`

This also puts back anything that got overwritten. Once you're happy with the results you can delete the `ocm_trim_cleaner_replaced_<date>` folder.

## What it does
- Find any image sequence directory ending in _S###, remove that extension, and consolidate media in those directories.
- Find video files ending in _S### with any extension, creates a folder for each _S### and puts media in there. Then it renames it to its original name
- Find R3D folders ending in _S###.RDC, removes the _S###, and puts them in the matching _S### folder
- Checks everything before moving anything. If a file would get overwritten, it shows you both files and asks what to do
- Never deletes your media. Anything that gets overwritten is set aside so you can get it back

### Before running the script
```
/example_directory
│
├── file_S001.mov
├── file_S002.mov
├── anotherfile_S001.mov
├── r3d_S002.RDC
│   └── rawfile.R3D
├── dir_S001
│   └── subfile.01.dpx
└── dir_S002
    └── subfile.02.dpx
```
### After running the script
```
/example_directory
│
├── S001
│   ├── file.mov
│   └── anotherfile.mov
├── S002
│   ├── file.mov
│   └── r3d.RDC
│       └── rawfile.R3D
├── dir
│   ├── subfile.01.dpx
│   └── subfile.02.dpx
└── ocm_trim_cleaner_manifest_<date>.csv
```
