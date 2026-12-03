#!/usr/bin/env python3
"""diffr: side-by-side terminal diff viewer and merge tool."""

import argparse
import curses
import difflib
import locale
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from collections import namedtuple
from itertools import zip_longest

__version__ = "0.2.0"

SIM_THRESHOLD = 0.5
DP_LIMIT = 10_000
TOKEN_LIMIT = 4_000
CONTEXT = 3

EQUAL, SAME, DEL, ADD, FILL, CONFLICT, MARKER = range(7)

PLUS_LINE_EDITORS = {"vi", "vim", "nvim", "gvim", "mvim", "view", "nano", "pico", "emacs", "emacsclient",
                     "micro", "kak", "joe", "jed", "mg", "ne", "ed", "gedit", "mcedit"}
GOTO_LINE_EDITORS = {"code", "code-insiders", "codium", "cursor"}
COLON_LINE_EDITORS = {"subl", "hx", "helix", "zed"}

_TOKEN_RE = re.compile(r"\w+|\s+|[^\w\s]")
_CONFLICT_START_RE = re.compile(r"(<{7,})(?: |$)")

Conflict = namedtuple("Conflict", "start base sep end")


def sanitize(line):
    if line.isprintable():
        return line
    return "".join(c if c.isprintable() else "�" for c in line)


def strip_eol(line):
    parts = line.splitlines()
    return parts[0] if parts else ""


def read_raw(path):
    with open(path, "rb") as f:
        return f.read().decode("utf-8", errors="surrogateescape").splitlines(True)


def write_raw(path, lines):
    with open(path, "wb") as f:
        f.write("".join(lines).encode("utf-8", errors="surrogateescape"))


def to_display(raw, tab_size):
    return [sanitize(strip_eol(line).expandtabs(tab_size)) for line in raw]


def read_lines(path, tab_size):
    return to_display(read_raw(path), tab_size)


def _is_marker(line, ch, size):
    return line.startswith(ch * size) and (len(line) == size or line[size] == " ")


def parse_conflicts(lines):
    """Find git conflict blocks (<<<<<<< [||||||| ] ======= >>>>>>>) in stripped lines."""
    conflicts = []
    i, n = 0, len(lines)
    while i < n:
        m = _CONFLICT_START_RE.match(lines[i])
        if m:
            size = len(m.group(1))
            base = sep = None
            for j in range(i + 1, n):
                t = lines[j]
                if _is_marker(t, "<", size):
                    break
                if sep is None:
                    if base is None and _is_marker(t, "|", size):
                        base = j
                    elif _is_marker(t, "=", size):
                        sep = j
                elif _is_marker(t, ">", size):
                    conflicts.append(Conflict(i, base, sep, j))
                    i = j
                    break
        i += 1
    return conflicts


def _align_replace(a, b, a1, a2, b1, b2):
    k, m = a2 - a1, b2 - b1
    anchors = []
    if k * m <= DP_LIMIT:
        sim = [[0.0] * m for _ in range(k)]
        sm = difflib.SequenceMatcher(None, autojunk=False)
        for j in range(m):
            sm.set_seq2(b[b1 + j])
            for i in range(k):
                sm.set_seq1(a[a1 + i])
                if sm.real_quick_ratio() >= SIM_THRESHOLD and sm.quick_ratio() >= SIM_THRESHOLD:
                    r = sm.ratio()
                    if r >= SIM_THRESHOLD:
                        sim[i][j] = r
        score = [[0.0] * (m + 1) for _ in range(k + 1)]
        for i in range(1, k + 1):
            for j in range(1, m + 1):
                best = max(score[i - 1][j], score[i][j - 1])
                s = sim[i - 1][j - 1]
                if s and score[i - 1][j - 1] + s > best:
                    best = score[i - 1][j - 1] + s
                score[i][j] = best
        i, j = k, m
        while i > 0 and j > 0:
            s = sim[i - 1][j - 1]
            if s and score[i][j] == score[i - 1][j - 1] + s:
                anchors.append((i - 1, j - 1))
                i -= 1
                j -= 1
            elif score[i][j] == score[i - 1][j]:
                i -= 1
            else:
                j -= 1
        anchors.reverse()

    out = []
    pi = pj = 0
    for ai, aj in anchors + [(k, m)]:
        for x, y in zip_longest(range(pi, ai), range(pj, aj)):
            out.append((None if x is None else a1 + x, None if y is None else b1 + y))
        if ai < k:
            out.append((a1 + ai, b1 + aj))
        pi, pj = ai + 1, aj + 1
    return out


def align_pair(a, b):
    """Align two lists of lines into (index_in_a | None, index_in_b | None) pairs."""
    out = []
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for tag, a1, a2, b1, b2 in sm.get_opcodes():
        if tag == "equal":
            out.extend(zip(range(a1, a2), range(b1, b2)))
        elif tag == "delete":
            out.extend((i, None) for i in range(a1, a2))
        elif tag == "insert":
            out.extend((None, j) for j in range(b1, b2))
        else:
            out.extend(_align_replace(a, b, a1, a2, b1, b2))
    return out


def _build_rows(files):
    base = files[0]
    n0 = len(base)
    others = range(1, len(files))
    ins = {f: [[] for _ in range(n0 + 1)] for f in others}
    match = {f: [None] * n0 for f in others}
    for f in others:
        cur = 0
        for i, j in align_pair(base, files[f]):
            if i is None:
                ins[f][cur].append(j)
            else:
                match[f][i] = j
                cur = i + 1

    rows = []
    for jb in range(n0 + 1):
        height = max((len(ins[f][jb]) for f in others), default=0)
        for r in range(height):
            rows.append(tuple([None] + [ins[f][jb][r] if r < len(ins[f][jb]) else None for f in others]))
        if jb < n0:
            rows.append(tuple([jb] + [match[f][jb] for f in others]))
    return rows


def build_rows(files, ref=0):
    """Align N files against files[ref]; return rows of per-file line indices (or None)."""
    order = [ref] + [f for f in range(len(files)) if f != ref]
    rows = _build_rows([files[f] for f in order])
    if ref == 0:
        return rows
    out = []
    for row in rows:
        cells = [None] * len(files)
        for k, f in enumerate(order):
            cells[f] = row[k]
        out.append(tuple(cells))
    return out


def changed_mask(a, b):
    """Return a per-character bool list for `a`, True where `a` differs from `b` (word-level)."""
    ta, tb = _TOKEN_RE.findall(a), _TOKEN_RE.findall(b)
    mask = [False] * len(a)
    offsets = [0]
    for t in ta:
        offsets.append(offsets[-1] + len(t))

    lim = min(len(ta), len(tb))
    p = 0
    while p < lim and ta[p] == tb[p]:
        p += 1
    s = 0
    while s < lim - p and ta[-1 - s] == tb[-1 - s]:
        s += 1
    mid_a, mid_b = ta[p:len(ta) - s], tb[p:len(tb) - s]

    changed = [False] * len(ta)
    for i in range(p, len(ta) - s):
        changed[i] = True
    if mid_a and mid_b and len(mid_a) + len(mid_b) <= TOKEN_LIMIT:
        sm = difflib.SequenceMatcher(None, mid_a, mid_b, autojunk=False)
        for blk in sm.get_matching_blocks():
            for i in range(blk.a, blk.a + blk.size):
                changed[p + i] = False

    for i, c in enumerate(changed):
        if c:
            for k in range(offsets[i], offsets[i + 1]):
                mask[k] = True
    return mask


def _prefix_sums(flags):
    out = [0]
    for x in flags:
        out.append(out[-1] + x)
    return out


class DiffModel:
    """Aligned rows across files. Lines are aligned to files[align_ref], colored relative to files[color_ref].

    `special` maps a file index to a per-line list of kinds (CONFLICT/MARKER) or None, overriding coloring.
    """

    def __init__(self, names, files, align_ref=0, color_ref=0, special=None):
        self.names = names
        self.align_ref = align_ref
        self.color_ref = color_ref
        self.update(files, special)

    def update(self, files, special=None):
        self.files = files
        self.special = special or {}
        self.rows = build_rows(files, self.align_ref)
        self.line_rows = [[0] * len(lines) for lines in files]
        self.diff = []
        special_rows = []
        for r, row in enumerate(self.rows):
            sp = False
            for f, i in enumerate(row):
                if i is not None:
                    self.line_rows[f][i] = r
                    if f in self.special and self.special[f][i] is not None:
                        sp = True
            special_rows.append(sp)
            self.diff.append(sp or not self._row_equal(row))
        self.hunks = []
        start = None
        for r, d in enumerate(self.diff + [False]):
            if d and start is None:
                start = r
            elif not d and start is not None:
                self.hunks.append((start, r))
                start = None
        self.diff_prefix = _prefix_sums(self.diff)
        self.special_prefix = _prefix_sums(special_rows)
        self.max_width = max((len(l) for lines in files for l in lines), default=0)
        self.gutter_digits = len(str(max(len(lines) for lines in files)))
        self._cells = {}

    def _row_equal(self, row):
        if None in row:
            return False
        first = self.files[0][row[0]]
        return all(self.files[f][i] == first for f, i in enumerate(row))

    def text(self, r, f):
        i = self.rows[r][f]
        return None if i is None else self.files[f][i]

    def _special(self, r, f):
        kinds = self.special.get(f)
        i = self.rows[r][f]
        return None if kinds is None or i is None else kinds[i]

    def cells(self, r):
        """Return [(kind, mask)] for each file in row r."""
        cached = self._cells.get(r)
        if cached is not None:
            return cached
        n = len(self.files)
        if not self.diff[r]:
            result = [(EQUAL, None)] * n
        else:
            ref = self.color_ref
            texts = [self.text(r, f) for f in range(n)]
            sp = [self._special(r, f) for f in range(n)]
            base = texts[ref]
            result = []
            for f, t in enumerate(texts):
                if sp[f] is not None:
                    result.append((sp[f], None))
                elif t is None:
                    result.append((FILL, None))
                elif f == ref:
                    mask = None
                    for o, s in zip(texts, sp):
                        if o is not None and s is None and o != t:
                            m = changed_mask(t, o)
                            mask = m if mask is None else [x or y for x, y in zip(mask, m)]
                    result.append((DEL, mask))
                elif t == base:
                    result.append((SAME, None))
                elif base is None:
                    result.append((ADD, None))
                else:
                    result.append((ADD, changed_mask(t, base)))
        if len(self._cells) > 5000:
            self._cells.clear()
        self._cells[r] = result
        return result


class MergeSession:
    """Conflict resolution of git's MERGED file, shown as LOCAL | MERGED | REMOTE | BASE."""

    LABELS = ("LOCAL", "MERGED", "REMOTE", "BASE")
    MERGED = 1

    def __init__(self, local, remote, base, merged, tab_size=4):
        self.paths = [local, merged, remote, base]
        self.tab_size = tab_size
        self.model = None
        self.load()

    @property
    def merged_path(self):
        return self.paths[self.MERGED]

    def load(self):
        local, merged, remote, base = self.paths
        self.inputs = {f: read_lines(p, self.tab_size) for f, p in ((0, local), (2, remote), (3, base))}
        self.merged = read_raw(merged)
        self.saved = list(self.merged)
        self.history = []
        self.refresh()

    def refresh(self):
        self.conflicts = parse_conflicts([strip_eol(l) for l in self.merged])
        kinds = [None] * len(self.merged)
        for c in self.conflicts:
            for i in range(c.start, c.end + 1):
                kinds[i] = CONFLICT
            for i in (c.start, c.base, c.sep, c.end):
                if i is not None:
                    kinds[i] = MARKER
        files = [self.inputs[0], to_display(self.merged, self.tab_size), self.inputs[2], self.inputs[3]]
        special = {self.MERGED: kinds}
        if self.model is None:
            self.model = DiffModel(self.paths, files, align_ref=self.MERGED, color_ref=3, special=special)
        else:
            self.model.update(files, special)

    @property
    def modified(self):
        return self.merged != self.saved

    @property
    def resolved_on_disk(self):
        return not parse_conflicts([strip_eol(l) for l in self.saved])

    def set_merged(self, lines):
        if lines == self.merged:
            return False
        self.history.append(self.merged)
        self.merged = lines
        self.refresh()
        return True

    def sections(self, k):
        c = self.conflicts[k]
        m = self.merged
        ours = m[c.start + 1:c.sep if c.base is None else c.base]
        base = None if c.base is None else m[c.base + 1:c.sep]
        theirs = m[c.sep + 1:c.end]
        return ours, base, theirs

    def resolve(self, k, how):
        ours, base, theirs = self.sections(k)
        pick = {"local": ours, "remote": theirs, "base": base,
                "local+remote": None if ours is None else ours + theirs,
                "remote+local": theirs + ours}[how]
        if pick is None:
            return False
        c = self.conflicts[k]
        return self.set_merged(self.merged[:c.start] + pick + self.merged[c.end + 1:]) or True

    def undo(self):
        if not self.history:
            return False
        self.merged = self.history.pop()
        self.refresh()
        return True

    def save(self):
        write_raw(self.merged_path, self.merged)
        self.saved = list(self.merged)


def editor_command():
    try:
        out = subprocess.run(["git", "var", "GIT_EDITOR"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except OSError:
        pass
    return os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"


def _editor_names(word):
    names = {os.path.basename(word)}
    found = shutil.which(word)
    if found:
        names.add(os.path.basename(os.path.realpath(found)))
    return names | {n.split(".")[0] for n in names}


def editor_file_args(editor, path, line):
    """Arguments that open `path` at `line`, looking through wrappers and symlinks for a known editor."""
    try:
        words = shlex.split(editor)
    except ValueError:
        words = []
    for word in words:
        names = _editor_names(word)
        if names & PLUS_LINE_EDITORS:
            return ["+{}".format(line), path]
        if names & GOTO_LINE_EDITORS:
            return ["-g", "{}:{}".format(path, line)]
        if names & COLON_LINE_EDITORS:
            return ["{}:{}".format(path, line)]
    return [path]


def char_width(c):
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def layout_line(text, mask, hoff, width):
    """Return [(str, highlighted)] chunks covering exactly `width` terminal columns."""
    cols = []
    overflow = False
    if text.isascii():
        end = min(len(text), hoff + width)
        cols = [[text[i], bool(mask and mask[i])] for i in range(hoff, end)]
        overflow = len(text) > hoff + width
    else:
        col = 0
        for i, c in enumerate(text):
            cw = char_width(c)
            hl = bool(mask and mask[i])
            if cw == 0:
                if cols and col > hoff:
                    j = len(cols) - 1 if cols[-1][0] else len(cols) - 2
                    cols[j][0] += c
                continue
            if col + cw <= hoff:
                col += cw
                continue
            if col >= hoff + width:
                overflow = True
                break
            if col < hoff:
                cols.append([" ", hl])
            elif col + cw > hoff + width:
                cols.append([" ", hl])
                overflow = True
                break
            else:
                cols.append([c, hl])
                if cw == 2:
                    cols.append(["", hl])
            col += cw
    if overflow and cols:
        if cols[-1][0] == "" and len(cols) > 1:
            cols[-2][0] = " "
        cols[-1][0] = "»"
    cols.extend([" ", False] for _ in range(width - len(cols)))

    chunks = []
    for s, hl in cols:
        if chunks and chunks[-1][1] == hl:
            chunks[-1][0] += s
        else:
            chunks.append([s, hl])
    return chunks


def shorten(s, width):
    if len(s) <= width:
        return s
    return "…" + s[len(s) - width + 1:] if width > 1 else s[:width]


HELP = [
    "diffr - keys",
    "",
    "j / k / ↓ / ↑        scroll one line",
    "d / u / ^D / ^U      scroll half a page",
    "space / b / PgDn / PgUp  scroll a page",
    "g / G / Home / End   top / bottom",
    "h / l / ← / →        scroll horizontally",
    "0                    scroll to line start",
    "n / N                next / previous difference",
    "r                    reload files",
    "mouse wheel          scroll; click map to jump",
    "q / Esc              quit",
]

HELP_DIFF = [
    "",
    "Colors are relative to the first file:",
    "red    line differs in / missing from others",
    "green  line added or changed vs first file",
    "bright changed words within a line",
]

HELP_MERGE = [
    "",
    "Merge (acts on the highlighted conflict):",
    "c / C                next / previous conflict",
    "1 / 3 / 4            take LOCAL / REMOTE / BASE",
    "a / A                take LOCAL+REMOTE / REMOTE+LOCAL",
    "e                    edit MERGED in $EDITOR",
    "U                    undo",
    "w                    save MERGED",
    "",
    "Colors are relative to BASE: green = changed vs BASE,",
    "red = BASE line changed/removed, yellow = unresolved conflict",
]


class App:
    def __init__(self, scr, model, tab_size=4, mouse=True, merge=None):
        self.scr = scr
        self.model = model
        self.merge = merge
        self.tab_size = tab_size
        self.top = 0
        self.hoff = 0
        self.cur_hunk = None
        self.sel = None
        self.message = None
        self.show_help = False
        self.mouse = mouse
        self.layout = []
        self.body_h = 0
        self.target = None
        self.utf8 = "utf" in (locale.getpreferredencoding(False) or "").lower()
        self.fill_char = "╱" if self.utf8 else "/"
        self.sep_char = "│" if self.utf8 else "|"
        self.map_char = "▌" if self.utf8 else "#"
        self._init_colors()

    def _init_colors(self):
        A = {}
        bold = curses.A_BOLD
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                dflt = -1
            except curses.error:
                dflt = curses.COLOR_BLACK
            if curses.COLORS >= 256:
                spec = {
                    "del": (255, 52, 0), "del_hl": (15, 124, bold),
                    "add": (255, 22, 0), "add_hl": (15, 28, bold),
                    "del_gut": (250, 52, 0), "add_gut": (250, 22, 0),
                    "conflict": (255, 58, 0), "marker": (15, 94, bold), "marker_sel": (16, 214, bold),
                    "fill": (238, dflt, 0), "gutter": (243, dflt, 0),
                    "header": (255, 238, bold), "status": (252, 236, 0),
                    "sep": (240, dflt, 0), "map": (214, dflt, 0), "map_view": (214, 240, 0),
                    "map_conflict": (201, dflt, 0), "map_conflict_view": (201, 240, 0),
                    "help": (255, 237, 0),
                }
            else:
                C = curses
                spec = {
                    "del": (C.COLOR_RED, dflt, 0), "del_hl": (C.COLOR_WHITE, C.COLOR_RED, bold),
                    "add": (C.COLOR_GREEN, dflt, 0), "add_hl": (C.COLOR_BLACK, C.COLOR_GREEN, 0),
                    "del_gut": (C.COLOR_RED, dflt, curses.A_DIM), "add_gut": (C.COLOR_GREEN, dflt, curses.A_DIM),
                    "conflict": (C.COLOR_YELLOW, dflt, 0), "marker": (C.COLOR_BLACK, C.COLOR_YELLOW, 0),
                    "marker_sel": (C.COLOR_WHITE, C.COLOR_MAGENTA, bold),
                    "fill": (C.COLOR_BLUE, dflt, 0), "gutter": (C.COLOR_YELLOW, dflt, 0),
                    "header": (C.COLOR_BLACK, C.COLOR_WHITE, 0), "status": (C.COLOR_BLACK, C.COLOR_WHITE, 0),
                    "sep": (C.COLOR_BLUE, dflt, 0), "map": (C.COLOR_YELLOW, dflt, bold),
                    "map_view": (C.COLOR_YELLOW, C.COLOR_WHITE, bold),
                    "map_conflict": (C.COLOR_MAGENTA, dflt, bold),
                    "map_conflict_view": (C.COLOR_MAGENTA, C.COLOR_WHITE, bold),
                    "help": (C.COLOR_BLACK, C.COLOR_WHITE, 0),
                }
            for n, (name, (fg, bg, extra)) in enumerate(spec.items(), start=1):
                curses.init_pair(n, fg, bg)
                A[name] = curses.color_pair(n) | extra
        else:
            R, U = curses.A_REVERSE, curses.A_UNDERLINE
            A = {
                "del": U, "del_hl": R, "add": bold, "add_hl": R | bold,
                "del_gut": U, "add_gut": bold, "conflict": curses.A_DIM, "marker": bold, "marker_sel": R | bold,
                "fill": curses.A_DIM, "gutter": curses.A_DIM, "header": R, "status": R, "sep": 0,
                "map": bold, "map_view": R, "map_conflict": bold, "map_conflict_view": R | bold, "help": R,
            }
        A["normal"] = 0
        self.attr = A

    def put(self, y, x, s, attr=0):
        try:
            self.scr.addstr(y, x, s, attr)
        except curses.error:
            pass

    def compute_layout(self, W):
        n = len(self.model.files)
        avail = W - 1 - (n - 1)
        base, extra = divmod(avail, n)
        layout, x = [], 0
        for p in range(n):
            w = base + (1 if p < extra else 0)
            layout.append((x, w))
            x += w + 1
        return layout

    def gutter_width(self, w):
        g = self.model.gutter_digits + 1
        return g if w >= g + 8 else 0

    @property
    def max_top(self):
        return max(0, len(self.model.rows) - self.body_h)

    @property
    def max_hoff(self):
        if not self.layout:
            return 0
        tw = min(w - self.gutter_width(w) for _, w in self.layout)
        return max(0, self.model.max_width - tw + 1)

    def clamp(self):
        self.top = max(0, min(self.top, self.max_top))
        self.hoff = max(0, min(self.hoff, self.max_hoff))

    def header_label(self, f, w):
        path = self.model.names[f]
        lines = len(self.model.files[f])
        if self.merge:
            prefix = " {}: ".format(MergeSession.LABELS[f])
            if f == MergeSession.MERGED and self.merge.modified:
                prefix = " {} [+]: ".format(MergeSession.LABELS[f])
        else:
            prefix = " "
        label = "{}{} ({} line{})".format(prefix, path, lines, "" if lines == 1 else "s")
        if len(label) > w:
            label = prefix + shorten(path, max(1, w - len(prefix)))
        return label.ljust(w)[:w]

    def draw(self):
        scr = self.scr
        scr.erase()
        H, W = scr.getmaxyx()
        n = len(self.model.files)
        self.body_h = max(0, H - 2)
        if H < 4 or W < n * 6 + n:
            self.layout = []
            self.put(0, 0, "Terminal too small"[: max(0, W - 1)])
            scr.refresh()
            return
        self.layout = self.compute_layout(W)
        self.clamp()
        A = self.attr
        k = self.target_index()
        self.target = None if k is None else self.merge.conflicts[k]

        for f, (x, w) in enumerate(self.layout):
            self.put(0, x, self.header_label(f, w), A["header"])
            if f < n - 1:
                self.put(0, x + w, self.sep_char, A["header"])

        for y in range(self.body_h):
            r = self.top + y
            sy = y + 1
            if r < len(self.model.rows):
                for f, ((x, w), (kind, mask)) in enumerate(zip(self.layout, self.model.cells(r))):
                    self.draw_cell(sy, x, w, r, f, kind, mask)
            for x, w in self.layout[:-1]:
                self.put(sy, x + w, self.sep_char, A["sep"])

        self.draw_map(W - 1)
        self.draw_status(H - 1, W)
        if self.show_help:
            self.draw_help(H, W)
        scr.noutrefresh()
        curses.doupdate()

    def draw_cell(self, y, x, w, r, f, kind, mask):
        A = self.attr
        if kind == FILL:
            self.put(y, x, self.fill_char * w, A["fill"])
            return
        idx = self.model.rows[r][f]
        if kind == DEL:
            line_a, hl_a, gut_a = A["del"], A["del_hl"], A["del_gut"]
        elif kind == ADD:
            line_a, hl_a, gut_a = A["add"], A["add_hl"], A["add_gut"]
        elif kind == CONFLICT:
            line_a = hl_a = gut_a = A["conflict"]
        elif kind == MARKER:
            t = self.target
            line_a = hl_a = gut_a = A["marker_sel" if t and t.start <= idx <= t.end else "marker"]
        else:
            line_a, hl_a, gut_a = A["normal"], A["normal"], A["gutter"]
        gw = self.gutter_width(w)
        if gw:
            self.put(y, x, "{:>{}} ".format(idx + 1, gw - 1), gut_a)
        cx = x + gw
        for s, hl in layout_line(self.model.text(r, f), mask, self.hoff, w - gw):
            self.put(y, cx, s, hl_a if hl else line_a)
            cx += len(s) if s.isascii() else sum(char_width(c) for c in s)

    def map_range(self, y):
        scale = max(len(self.model.rows), self.body_h)
        a = y * scale // self.body_h
        return a, max((y + 1) * scale // self.body_h, a + 1)

    def draw_map(self, x):
        R, h = len(self.model.rows), self.body_h
        if not R or not h:
            return
        pre, spre = self.model.diff_prefix, self.model.special_prefix
        for y in range(h):
            a, b = self.map_range(y)
            b = min(b, R)
            in_view = a < self.top + h and b > self.top
            if b > a and spre[b] > spre[a]:
                ch, name = self.map_char, "map_conflict"
            elif b > a and pre[b] > pre[a]:
                ch, name = self.map_char, "map"
            else:
                ch, name = " ", "map"
            self.put(y + 1, x, ch, self.attr[name + "_view" if in_view else name])

    def draw_status(self, y, W):
        R = len(self.model.rows)
        pos = " {}-{}/{}".format(min(self.top + 1, R), min(self.top + self.body_h, R), R)
        if self.merge:
            nc = len(self.merge.conflicts)
            if nc == 0:
                info = "all conflicts resolved"
            elif self.sel is not None:
                info = "conflict {}/{}".format(self.sel + 1, nc)
            else:
                info = "{} conflict{}".format(nc, "" if nc == 1 else "s")
            if self.merge.modified:
                info += " [modified]"
            right = "c next conflict  1/3/4 take  e edit  w save  ? help  q quit "
        else:
            nh = len(self.model.hunks)
            if nh == 0:
                info = "no differences"
            elif self.cur_hunk is not None:
                info = "diff {}/{}".format(self.cur_hunk + 1, nh)
            else:
                info = "{} difference{}".format(nh, "" if nh == 1 else "s")
            right = "n/N next/prev diff  ? help  q quit "
        if self.hoff:
            info += "  col {}".format(self.hoff + 1)
        left = " " + self.message if self.message else "{}  {}".format(pos, info)
        line = left + right.rjust(W - 1 - len(left)) if len(left) + len(right) < W - 1 else left
        self.put(y, 0, line[: W - 1].ljust(W - 1), self.attr["status"])

    def draw_help(self, H, W):
        lines = HELP + (HELP_MERGE if self.merge else HELP_DIFF) + ["", "press any key"]
        bw = min(W - 2, max(len(l) for l in lines) + 4)
        bh = min(H - 2, len(lines) + 2)
        y0, x0 = max(0, (H - bh) // 2), max(0, (W - bw) // 2)
        for i in range(bh):
            text = lines[i - 1] if 0 < i <= len(lines) else ""
            self.put(y0 + i, x0, ("  " + text).ljust(bw)[:bw], self.attr["help"])

    def scroll(self, dy):
        self.top += dy
        self.cur_hunk = None
        self.sel = None
        self.clamp()

    def hscroll(self, dx):
        self.hoff += dx
        self.clamp()

    def _jump(self, starts, current, forward):
        if not starts:
            curses.beep()
            return None
        if current is not None:
            idx = current + (1 if forward else -1)
        else:
            cur = self.top + CONTEXT
            if forward:
                idx = next((i for i, s in enumerate(starts) if s > cur), len(starts))
            else:
                idx = next((i for i in range(len(starts) - 1, -1, -1) if starts[i] < cur), -1)
        if 0 <= idx < len(starts):
            self.top = max(0, starts[idx] - CONTEXT)
            self.clamp()
            return idx
        curses.beep()
        return current

    def goto_hunk(self, forward):
        self.sel = None
        self.cur_hunk = self._jump([s for s, _ in self.model.hunks], self.cur_hunk, forward)

    def goto_conflict(self, forward):
        self.cur_hunk = None
        rows = self.model.line_rows[MergeSession.MERGED]
        self.sel = self._jump([rows[c.start] for c in self.merge.conflicts], self.sel, forward)

    def target_index(self):
        if not self.merge:
            return None
        cs = self.merge.conflicts
        if self.sel is not None and self.sel < len(cs):
            return self.sel
        rows = self.model.line_rows[MergeSession.MERGED]
        for k, c in enumerate(cs):
            if rows[c.end] >= self.top and rows[c.start] < self.top + self.body_h:
                return k
        return None

    def resolve(self, how):
        k = self.target_index()
        if k is None:
            self.message = "No conflict on screen (press c to jump to the next one)"
            return
        if not self.merge.resolve(k, how):
            self.message = "This conflict has no BASE section"
            return
        self.sel = None
        self.message = "Conflict resolved with {}".format(how.upper())
        self.clamp()

    def undo(self):
        if self.merge.undo():
            self.sel = None
            self.message = "Undone"
            self.clamp()
        else:
            self.message = "Nothing to undo"

    def save(self):
        try:
            self.merge.save()
        except OSError as e:
            self.message = "Save failed: {}".format(e.strerror)
            return False
        n = len(self.merge.conflicts)
        self.message = "Saved {}".format(self.merge.merged_path)
        if n:
            self.message += " ({} unresolved conflict{} remain)".format(n, "" if n == 1 else "s")
        return True

    def merged_line_from(self, row):
        rows = self.model.rows
        for r in range(row, len(rows)):
            i = rows[r][MergeSession.MERGED]
            if i is not None:
                return i + 1
        return max(1, len(self.merge.merged))

    def edit_line(self):
        hunks = self.model.hunks
        if self.sel is None and self.cur_hunk is not None and self.cur_hunk < len(hunks):
            return self.merged_line_from(hunks[self.cur_hunk][0])
        k = self.target_index()
        if k is not None:
            return self.merge.conflicts[k].start + 1
        for start, end in hunks:
            if end > self.top and start < self.top + self.body_h:
                return self.merged_line_from(max(start, self.top))
        return self.merged_line_from(self.top)

    def edit(self):
        line = self.edit_line()
        editor = editor_command()
        fd, tmp = tempfile.mkstemp(prefix="diffr-", suffix=os.path.splitext(self.merge.merged_path)[1])
        os.close(fd)
        try:
            write_raw(tmp, self.merge.merged)
            args = editor_file_args(editor, tmp, line)
            curses.def_prog_mode()
            curses.endwin()
            try:
                rc = subprocess.call(["sh", "-c", editor + ' "$@"', editor] + args)
            finally:
                curses.reset_prog_mode()
                self.scr.clearok(True)
            if rc != 0:
                self.message = "Editor exited with status {}; changes discarded".format(rc)
                return
            if self.merge.set_merged(read_raw(tmp)):
                self.sel = None
                self.message = "Edited MERGED ({} conflict(s) left)".format(len(self.merge.conflicts))
                self.clamp()
        except OSError as e:
            self.message = "Edit failed: {}".format(e.strerror)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def ask(self, question, choices):
        self.message = question
        try:
            while True:
                self.draw()
                key = self.scr.getch()
                if key == 27:
                    return None
                if 0 <= key < 256 and chr(key).lower() in choices:
                    return chr(key).lower()
        finally:
            self.message = None

    def confirm_quit(self):
        if not (self.merge and self.merge.modified):
            return True
        answer = self.ask("Save changes to MERGED before quitting? [y]es / [n]o / [c]ancel", "ync")
        if answer == "y":
            return self.save()
        return answer == "n"

    def reload(self):
        try:
            if self.merge:
                if self.merge.modified and self.ask("Discard unsaved changes and reload? [y/n]", "yn") != "y":
                    return
                self.merge.load()
            else:
                self.model.update([read_lines(p, self.tab_size) for p in self.model.names])
        except OSError as e:
            self.message = "Reload failed: {}".format(e.strerror)
        self.cur_hunk = self.sel = None
        self.clamp()

    def handle_mouse(self):
        try:
            _, mx, my, _, bstate = curses.getmouse()
        except curses.error:
            return
        b4 = curses.BUTTON4_PRESSED
        b5 = getattr(curses, "BUTTON5_PRESSED", b4 * (b4 // curses.BUTTON3_PRESSED))
        H, W = self.scr.getmaxyx()
        if bstate & b4:
            self.scroll(-3)
        elif bstate & b5:
            self.scroll(3)
        elif bstate & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED) and mx == W - 1 and 1 <= my <= self.body_h:
            a, _ = self.map_range(my - 1)
            self.scroll(a - self.body_h // 2 - self.top)

    def run(self):
        curses.curs_set(0)
        self.scr.keypad(True)
        if self.mouse:
            curses.mousemask(curses.ALL_MOUSE_EVENTS)
            curses.mouseinterval(0)
        page = lambda: max(1, self.body_h - 1)
        half = lambda: max(1, self.body_h // 2)
        everything = lambda: len(self.model.rows)
        keys = {
            ord("j"): lambda: self.scroll(1), curses.KEY_DOWN: lambda: self.scroll(1),
            ord("k"): lambda: self.scroll(-1), curses.KEY_UP: lambda: self.scroll(-1),
            ord("d"): lambda: self.scroll(half()), 4: lambda: self.scroll(half()),
            ord("u"): lambda: self.scroll(-half()), 21: lambda: self.scroll(-half()),
            ord(" "): lambda: self.scroll(page()), curses.KEY_NPAGE: lambda: self.scroll(page()),
            ord("f"): lambda: self.scroll(page()), 6: lambda: self.scroll(page()),
            ord("b"): lambda: self.scroll(-page()), curses.KEY_PPAGE: lambda: self.scroll(-page()),
            2: lambda: self.scroll(-page()),
            ord("g"): lambda: self.scroll(-everything()), curses.KEY_HOME: lambda: self.scroll(-everything()),
            ord("G"): lambda: self.scroll(everything()), curses.KEY_END: lambda: self.scroll(everything()),
            ord("h"): lambda: self.hscroll(-8), curses.KEY_LEFT: lambda: self.hscroll(-8),
            ord("l"): lambda: self.hscroll(8), curses.KEY_RIGHT: lambda: self.hscroll(8),
            ord("0"): lambda: self.hscroll(-self.hoff),
            ord("n"): lambda: self.goto_hunk(True), ord("N"): lambda: self.goto_hunk(False),
            ord("p"): lambda: self.goto_hunk(False),
            ord("r"): self.reload,
        }
        if self.merge:
            keys.update({
                ord("c"): lambda: self.goto_conflict(True), ord("C"): lambda: self.goto_conflict(False),
                ord("1"): lambda: self.resolve("local"), ord("3"): lambda: self.resolve("remote"),
                ord("4"): lambda: self.resolve("base"), ord("a"): lambda: self.resolve("local+remote"),
                ord("A"): lambda: self.resolve("remote+local"),
                ord("e"): self.edit, ord("U"): self.undo, ord("w"): self.save,
            })
        while True:
            self.draw()
            key = self.scr.getch()
            if key == curses.KEY_RESIZE:
                continue
            self.message = None
            if self.show_help:
                self.show_help = False
            elif key == ord("?"):
                self.show_help = True
            elif key in (ord("q"), 27):
                if self.confirm_quit():
                    return
            elif key == curses.KEY_MOUSE:
                self.handle_mouse()
            elif key in keys:
                keys[key]()


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog="diffr",
        description="Side-by-side terminal diff viewer for two or more files, and a git merge tool.",
        epilog="merge mode: diffr --merge MERGED LOCAL REMOTE BASE",
    )
    p.add_argument("files", nargs="+", metavar="FILE", help="files to compare (two or more)")
    p.add_argument("-m", "--merge", metavar="MERGED",
                   help="resolve conflicts in MERGED; FILEs must be LOCAL REMOTE BASE")
    p.add_argument("-t", "--tab-size", type=int, default=4, help="tab width (default: 4)")
    p.add_argument("--no-mouse", action="store_true", help="disable mouse support (keeps terminal text selection)")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    args = p.parse_args(argv)
    if args.merge and len(args.files) != 3:
        p.error("--merge requires exactly three files: LOCAL REMOTE BASE")
    if len(args.files) < 2:
        p.error("at least two files are required")
    if args.tab_size < 1:
        p.error("--tab-size must be positive")
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    for path in args.files + ([args.merge] if args.merge else []):
        if os.path.isdir(path):
            sys.exit("diffr: {}: is a directory".format(path))
    merge = None
    try:
        if args.merge:
            local, remote, base = args.files
            merge = MergeSession(local, remote, base, args.merge, args.tab_size)
            model = merge.model
        else:
            model = DiffModel(args.files, [read_lines(p, args.tab_size) for p in args.files])
    except OSError as e:
        sys.exit("diffr: {}: {}".format(e.filename, e.strerror))
    if not sys.stdout.isatty() or not sys.stdin.isatty():
        sys.exit("diffr: stdin and stdout must be a terminal")
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(lambda scr: App(scr, model, args.tab_size, not args.no_mouse, merge).run())
    except KeyboardInterrupt:
        pass
    if merge:
        return 0 if merge.resolved_on_disk else 1
    return 1 if model.hunks else 0


if __name__ == "__main__":
    sys.exit(main())
