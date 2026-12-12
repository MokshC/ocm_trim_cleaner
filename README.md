# OCM Trim Cleaner
When using media management in DaVinci Resolve it renames your files. This undoes that renaming without overwriting files. If you change your mind, you can undo it too.

## How to use
1. Run DaVinci Resolve's Media Management to an empty directory
2. Open terminal and type this command `python ./ocm_trim_cleaner.py /path/to/media`
It's that easy!
3. Optionally add `-n` or `--dry-run` first to see what it will do without changing anything
4. Optionally add `-v` or `--verbose` for more info when the program is running

### Other options
- `-r` or `--recursive` also cleans folders inside your media folder
- `-j` or `--jobs` sets how many files move at once (default is 8)
- `--suffix` changes the pattern it looks for (default is `_S\d{3}`)
- `--manifest` saves the manifest somewhere else

## Undoing it
Every run saves a manifest file in your media folder that lists everything it moved. To put it all back, type this command `python ./ocm_trim_cleaner.py --undo /path/to/media/ocm_trim_cleaner_manifest_<date>.csv`

## What it does
- Find any image sequence directory ending in _S###, remove that extension, and consolidate media in those directories.
- Find video files ending in _S### with any extension, creates a folder for each _S### and puts media in there. Then it renames it to its original name
- Find R3D folders ending in _S###.RDC, removes the _S###, and puts them in the matching _S### folder
- Checks everything before moving anything. If a file would get overwritten, it stops and tells you what's wrong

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
