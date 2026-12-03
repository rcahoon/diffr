# diffr

Side-by-side terminal diff viewer for two or more files. No dependencies beyond Python 3.8+ (`curses`).

```
python3 diffr.py old.c new.c
python3 diffr.py base.txt v1.txt v2.txt     # N-way, all compared against the first file
pip install .  &&  diffr a b                 # optional install
```

- Files are aligned line-by-line (filler `╱` marks missing lines) and scroll together.
- Colors are relative to the first file: red = line differs/removed, green = added/changed;
  brighter highlight marks the changed words within a line.
- A map in the right-hand column shows where differences are (click to jump).

Keys: `j/k` `↑/↓` line, `d/u` half page, `space/b` page, `g/G` top/bottom, `h/l` `←/→` horizontal,
`0` line start, `n/N` next/prev difference, `r` reload, `?` help, `q` quit. Mouse wheel scrolls
(use `--no-mouse` to keep terminal text selection). `-t N` sets tab width.

Exit status: 0 if files are identical, 1 if they differ.

## Merge mode / git

`diffr --merge MERGED LOCAL REMOTE BASE` shows LOCAL | MERGED | REMOTE | BASE, aligned to MERGED and
colored relative to BASE (yellow = unresolved conflict). On the highlighted conflict: `c/C` next/prev,
`1`/`3`/`4` take LOCAL/REMOTE/BASE, `a`/`A` take both (either order), `e` edit MERGED in `$EDITOR`, `U` undo.
Every change (including undo) is written to MERGED immediately. Exits 0 only if MERGED has no conflict markers. File bytes (tabs, CRLF, encoding) are preserved.

```
git config --global difftool.diffr.cmd '/path/to/diffr.py "$LOCAL" "$REMOTE"'
git config --global mergetool.diffr.cmd '/path/to/diffr.py --merge "$MERGED" "$LOCAL" "$REMOTE" "$BASE"'
git config --global mergetool.diffr.trustExitCode true
git difftool -t diffr      # git mergetool -t diffr
```

Tests: `python3 -m unittest`
