import os
import tempfile
import unittest

import diffr


class AlignTest(unittest.TestCase):
    def test_identical(self):
        rows = diffr.build_rows([["a", "b"], ["a", "b"]])
        self.assertEqual(rows, [(0, 0), (1, 1)])

    def test_insert_delete(self):
        rows = diffr.build_rows([["a", "b", "c"], ["a", "c", "d"]])
        self.assertEqual(rows, [(0, 0), (1, None), (2, 1), (None, 2)])

    def test_replace_pairs_similar_lines(self):
        a = ["x = compute(1)", "unrelated stuff"]
        b = ["brand new line here", "zzz", "x = compute(2)"]
        rows = diffr.build_rows([a, b])
        self.assertIn((0, 2), rows)
        self.assertEqual(sorted(r[0] for r in rows if r[0] is not None), [0, 1])
        self.assertEqual(sorted(r[1] for r in rows if r[1] is not None), [0, 1, 2])

    def test_three_files(self):
        rows = diffr.build_rows([["a", "b"], ["a", "x", "b"], ["b"]])
        self.assertEqual(rows, [(0, 0, None), (None, 1, None), (1, 2, 0)])

    def test_empty_file(self):
        self.assertEqual(diffr.build_rows([[], ["a"]]), [(None, 0)])


class MaskTest(unittest.TestCase):
    def test_word_change(self):
        a, b = "foo = bar(1)", "foo = baz(1)"
        mask = diffr.changed_mask(a, b)
        self.assertEqual("".join(c for c, m in zip(a, mask) if m), "bar")

    def test_identical(self):
        self.assertFalse(any(diffr.changed_mask("abc def", "abc def")))


class LayoutTest(unittest.TestCase):
    def width(self, chunks):
        return sum(diffr.char_width(c) for s, _ in chunks for c in s)

    def test_pad_and_overflow(self):
        self.assertEqual(self.width(diffr.layout_line("abc", None, 0, 10)), 10)
        chunks = diffr.layout_line("abcdefghij", None, 2, 4)
        self.assertEqual("".join(s for s, _ in chunks), "cde»")

    def test_wide_chars(self):
        for hoff in range(4):
            for w in range(1, 6):
                self.assertEqual(self.width(diffr.layout_line("a漢字b", None, hoff, w)), w)


class ModelTest(unittest.TestCase):
    def test_model(self):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for name, text in [("a", "one\ntwo\nthree\n"), ("b", "one\n2\nthree\nfour\n")]:
                p = os.path.join(d, name)
                with open(p, "w") as f:
                    f.write(text)
                paths.append(p)
            m = diffr.DiffModel(paths, [diffr.read_lines(p, 4) for p in paths])
            self.assertEqual(m.diff, [False, True, False, True])
            self.assertEqual(m.hunks, [(1, 2), (3, 4)])
            self.assertEqual([k for k, _ in m.cells(1)], [diffr.DEL, diffr.ADD])
            self.assertEqual([k for k, _ in m.cells(3)], [diffr.FILL, diffr.ADD])


class MergeTest(unittest.TestCase):
    MERGED = (
        "keep\r\n"
        "<<<<<<< ours\r\n"
        "\tlocal \xff\r\n"
        "||||||| base\r\n"
        "orig\r\n"
        "=======\r\n"
        "remote\r\n"
        ">>>>>>> theirs\r\n"
        "tail"
    )

    def session(self, d):
        paths = {}
        for name, text in [("local", "keep\n\tlocal\ntail"), ("remote", "keep\nremote\ntail"),
                           ("base", "keep\norig\ntail"), ("merged", self.MERGED)]:
            paths[name] = os.path.join(d, name)
            with open(paths[name], "wb") as f:
                f.write(text.encode("latin-1"))
        return diffr.MergeSession(paths["local"], paths["remote"], paths["base"], paths["merged"]), paths

    def test_parse(self):
        lines = [diffr.strip_eol(l) for l in self.MERGED.splitlines(True)]
        self.assertEqual(diffr.parse_conflicts(lines), [diffr.Conflict(1, 3, 5, 7)])
        self.assertEqual(diffr.parse_conflicts(["<<<<<<< a", "x", "=======", "y", ">>>>>>>> b"]), [])

    def test_resolve_writes_immediately_preserving_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            s, paths = self.session(d)
            self.assertEqual(len(s.conflicts), 1)
            self.assertFalse(s.resolved)
            s.resolve(0, "local")
            self.assertEqual(s.conflicts, [])
            self.assertTrue(s.resolved)
            with open(paths["merged"], "rb") as f:
                self.assertEqual(f.read(), b"keep\r\n\tlocal \xff\r\ntail")
            s.undo()
            self.assertEqual(len(s.conflicts), 1)
            with open(paths["merged"], "rb") as f:
                self.assertEqual(f.read(), self.MERGED.encode("latin-1"))

    def test_external_edit_is_undoable(self):
        with tempfile.TemporaryDirectory() as d:
            s, paths = self.session(d)
            with open(paths["merged"], "wb") as f:
                f.write(b"edited\n")
            s.reload()
            self.assertEqual(s.merged, ["edited\n"])
            self.assertTrue(s.resolved)
            s.undo()
            self.assertEqual(len(s.conflicts), 1)
            with open(paths["merged"], "rb") as f:
                self.assertEqual(f.read(), self.MERGED.encode("latin-1"))

    def test_both_and_base(self):
        with tempfile.TemporaryDirectory() as d:
            s, _ = self.session(d)
            s.resolve(0, "remote+local")
            self.assertEqual([diffr.strip_eol(l) for l in s.merged][1:3], ["remote", "\tlocal \udcff"])
            s.undo()
            s.resolve(0, "base")
            self.assertEqual(diffr.strip_eol(s.merged[1]), "orig")

    def test_alignment(self):
        with tempfile.TemporaryDirectory() as d:
            s, _ = self.session(d)
            m = s.model
            row = m.line_rows[diffr.MergeSession.MERGED][2]
            self.assertEqual(m.rows[row][0], 1)
            self.assertEqual(m.cells(row)[1][0], diffr.CONFLICT)
            marker_row = m.line_rows[1][1]
            self.assertEqual(m.cells(marker_row)[1][0], diffr.MARKER)



class EditorArgsTest(unittest.TestCase):
    def test_editor_args(self):
        f = diffr.editor_file_args
        self.assertEqual(f("vim", "x", 5), ["+5", "x"])
        self.assertEqual(f("/usr/bin/nvim -p", "x", 5), ["+5", "x"])
        self.assertEqual(f("/some/wrapper nano", "x", 5), ["+5", "x"])
        self.assertEqual(f("code --wait", "x", 5), ["-g", "x:5"])
        self.assertEqual(f("hx", "x", 5), ["x:5"])
        self.assertEqual(f("unknown-editor", "x", 5), ["x"])


if __name__ == "__main__":
    unittest.main()
