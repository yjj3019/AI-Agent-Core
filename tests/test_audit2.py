"""Second audit (2026-12-09): the modules the first audit did not read."""
import gzip
import io
import json
import sys
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import textsafe
from lacore.attachments import AttachmentError, extract
from lacore.jsontext import parse_json_object
from lacore.knowledge import KnowledgeBase
from lacore.memory import MemoryStore
from lacore.settings import mcp_entry

BS = chr(92)


def _zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


class BombTests(unittest.TestCase):
    def test_a_tiny_workbook_that_expands_to_huge_text_is_refused(self):
        ss = '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>' + "A" * 100000 + "</t></si></sst>"
        cells = "".join(f'<c r="A{i}" t="s"><v>0</v></c>' for i in range(1, 2000))
        sheet = ('<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                 f'<row r="1">{cells}</row></sheetData></worksheet>')
        data = _zip({"xl/sharedStrings.xml": ss, "xl/worksheets/sheet1.xml": sheet})
        self.assertLess(len(data), 20000)
        with self.assertRaises(AttachmentError):
            extract("bomb.xlsx", data)

    def test_deeply_nested_paragraphs_are_read_in_linear_time(self):
        n = 8000
        xml = '<?xml version="1.0"?><p:sld xmlns:p="x" xmlns:a="y">' + "<a:p>" * n + "<a:t>hello</a:t>" + "</a:p>" * n + "</p:sld>"
        t0 = time.time()
        got = extract("nest.pptx", _zip({"ppt/slides/slide1.xml": xml}))
        self.assertLess(time.time() - t0, 3.0)                                    # it took 13 s before
        self.assertIn("hello", got.documents[0].text)

    def test_a_pax_header_that_claims_hundreds_of_megabytes_is_refused_without_allocating_it(self):
        import tracemalloc
        h = bytearray(512)
        h[0:5] = b"pax_h"
        h[124:136] = ("%011o" % (300 * 1024 * 1024)).encode() + bytes([0])
        h[156:157] = b"x"
        h[257:262] = b"ustar"
        h[148:156] = b"        "
        h[148:156] = ("%06o" % sum(h)).encode() + bytes([0]) + b" "                  # a valid checksum: tarfile accepts it
        raw = bytes(h) + bytes(300 * 1024 * 1024)
        data = gzip.compress(raw, 1)
        del raw
        tracemalloc.start()
        try:
            with self.assertRaises(AttachmentError):
                extract("pax.tar.gz", data)
            self.assertLess(tracemalloc.get_traced_memory()[1], 60 * 1024 * 1024)  # it was 839 MB
        finally:
            tracemalloc.stop()

    def test_an_ordinary_tarball_still_reads(self):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w:gz") as t:
            d = b"hello from the archive"
            ti = tarfile.TarInfo("docs/a.txt")
            ti.size = len(d)
            t.addfile(ti, io.BytesIO(d))
        got = extract("pack.tar.gz", b.getvalue())
        self.assertIn("hello from the archive", got.documents[0].text)

    def test_a_table_inside_a_table_is_not_repeated_per_level(self):
        w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        depth = 30
        inner = f'<w:p><w:r><w:t>{"X" * 200}</w:t></w:r></w:p>'
        for _ in range(depth):
            inner = f"<w:tbl><w:tr><w:tc>{inner}</w:tc></w:tr></w:tbl>"
        xml = f'<?xml version="1.0"?><w:document xmlns:w="{w}"><w:body>{inner}</w:body></w:document>'
        got = extract("t.docx", _zip({"word/document.xml": xml}))
        self.assertLess(len(got.documents[0].text), 2000)                          # linear, not depth x text


class ArchiveLimitTests(unittest.TestCase):
    def test_an_archive_over_the_expansion_limit_returns_what_fits_and_says_so(self):
        import lacore.attachments as A
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w:gz") as t:
            for i in range(6):
                d = (f"member {i} " * 100).encode()
                ti = tarfile.TarInfo(f"logs/{i}.txt")
                ti.size = len(d)
                t.addfile(ti, io.BytesIO(d))
        old = A.MAX_EXPANDED_BYTES
        A.MAX_EXPANDED_BYTES = 2500
        try:
            got = extract("bundle.tar.gz", b.getvalue())
        finally:
            A.MAX_EXPANDED_BYTES = old
        self.assertGreaterEqual(len(got.documents), 1)
        self.assertLess(len(got.documents), 6)
        self.assertTrue(any("limit" in n for n in got.notes), got.notes)

    def test_rows_wrapped_in_a_content_control_are_still_read(self):
        w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        row = '<w:tr><w:tc><w:p><w:r><w:t>wrapped cell</w:t></w:r></w:p></w:tc></w:tr>'
        xml = (f'<?xml version="1.0"?><w:document xmlns:w="{w}"><w:body><w:tbl>'
               f'<w:sdt><w:sdtContent>{row}</w:sdtContent></w:sdt></w:tbl></w:body></w:document>')
        got = extract("c.docx", _zip({"word/document.xml": xml}))
        self.assertIn("wrapped cell", got.documents[0].text)

    def test_unterminated_attachment_openers_are_linear(self):
        from lacore.budget import ATTACHMENT_BLOCK
        text = '<attachment name="x">' * 60000
        t0 = time.time()
        ATTACHMENT_BLOCK.sub(" ", text)
        self.assertLess(time.time() - t0, 1.0)                                    # the regex needed minutes
        self.assertEqual(ATTACHMENT_BLOCK.findall('a<attachment name="n">body</attachment>b'),
                         ['<attachment name="n">body</attachment>'])

    def test_innocent_environment_names_still_pass_the_secret_check(self):
        for name in ("HOTKEY", "BYPASS_CACHE", "PATH", "LANG"):
            self.assertEqual(mcp_entry({"command": ["x"], "env": {name: "value"}})["env"][name], "value")


class TextSafeTests(unittest.TestCase):
    def test_many_unterminated_openers_do_not_stall_the_process(self):
        text = (chr(27) + "]x") * 40000
        t0 = time.time()
        out = textsafe.strip(text)
        self.assertLess(time.time() - t0, 2.0)                                    # 80 KB took 37 s
        self.assertNotIn(chr(27), out)

    def test_terminated_strings_are_still_removed(self):
        esc, bel = chr(27), chr(7)
        self.assertEqual(textsafe.strip(f"a{esc}]0;title{bel}b"), "ab")
        self.assertEqual(textsafe.strip(f"a{esc}]8;;http://x{esc}{BS}b"), "ab")
        self.assertEqual(textsafe.strip(f"a{esc}]open only"), "a" + "open only")


class SmallFixTests(unittest.TestCase):
    def test_indexing_a_folder_never_removes_what_it_did_not_add(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d, "a"), Path(d, "b")
            a.mkdir()
            b.mkdir()
            (a / "one.md").write_text("alpha document about disks", "utf-8")
            (b / "two.md").write_text("beta document about networks", "utf-8")
            kb = KnowledgeBase(Path(d, "kb.sqlite"))
            kb.add("ticket-123", "a note added by hand about invoices")
            self.assertEqual(kb.add_tree(a)["removed"], 0)
            self.assertEqual(kb.add_tree(b)["removed"], 0)                        # folder B must not delete folder A or the note
            self.assertTrue(kb.search("disks"))
            self.assertTrue(kb.search("invoices"))
            (a / "one.md").unlink()
            self.assertEqual(kb.add_tree(a)["removed"], 1)                        # its own deleted file does go
            self.assertFalse(kb.search("disks"))
            self.assertTrue(kb.search("networks"))
            kb.db.close()

    def test_a_deeply_nested_verdict_is_not_a_crash(self):
        self.assertIsNone(parse_json_object('{"a":' + "[" * 60000 + "]" * 60000 + "}"))
        self.assertEqual(parse_json_object('text {"ok": true} text'), {"ok": True})

    def test_a_crlf_line_continuation_joins_the_command(self):
        from lacore.ground import _command_flags
        lf = _command_flags("```" + chr(10) + "oc get pods " + BS + chr(10) + "--force" + chr(10) + "```")
        crlf = _command_flags("```" + chr(13) + chr(10) + "oc get pods " + BS + chr(13) + chr(10) + "--force" + chr(13) + chr(10) + "```")
        self.assertEqual(lf, crlf)

    def test_a_note_without_an_id_keeps_the_same_id_and_can_be_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "m.json")
            p.write_text(json.dumps([{"text": "hand written note about backups", "tags": [], "ts": 1}]), "utf-8")
            m = MemoryStore(p)
            first = m._read()[0]["id"]
            self.assertEqual(MemoryStore(p)._read()[0]["id"], first)
            self.assertTrue(m.delete(first))

    def test_password_like_environment_names_are_not_stored(self):
        for name in ("DB_PASS", "SMTP_PW", "LICENSE_KEY"):
            with self.assertRaises(ValueError):
                mcp_entry({"command": ["x"], "env": {name: "hunter2"}})

    def test_an_oversized_image_is_an_attachment_error(self):
        png = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10]) + bytes(11 * 1024 * 1024)
        with self.assertRaises(AttachmentError):
            extract("big.png", png)


if __name__ == "__main__":
    unittest.main()
