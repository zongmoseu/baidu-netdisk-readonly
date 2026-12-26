"""Build tiny documents locally. No fixtures from user storage."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from zipfile import ZipFile

from panread import __main__ as cli
from panread import extract
from panread.core import Entry, Error, Session

WORD = extract.WORD[1:-1]
DRAWING = extract.DRAWING[1:-1]
SLIDES = extract.PRESENTATION[1:-1]
REL = extract.REL[1:].split("}")[0]


def package(entries):
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        for key, value in entries.items():
            archive.writestr(key, value)
    return out.getvalue()


class ExtractionTests(unittest.TestCase):
    def test_word_runs_and_table_cells(self):
        xml = f"""<w:document xmlns:w="{WORD}"><w:body>
        <w:p><w:r><w:t>简</w:t><w:t>介</w:t><w:tab/><w:t>笔记</w:t></w:r></w:p>
        <w:tbl><w:tr><w:tc><w:p><w:r><w:t>表格</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
        </w:body></w:document>"""
        blob = package({"word/document.xml": xml, "word/comments.xml": "注释未包含"})
        self.assertEqual(extract.extract("演示.docx", blob), "简介\t笔记\n表格")

    def test_order_by_slide_references_not_zip_names(self):
        doc = f"""<p:presentation xmlns:p="{SLIDES}" xmlns:r="{REL}"><p:sldIdLst>
            <p:sldId r:id="two"/><p:sldId r:id="one"/>
            </p:sldIdLst></p:presentation>"""
        rels = """<Relationships>
        <Relationship Id="one" Type="rel/slide" Target="slides/slide1.xml"/>
        <Relationship Id="two" Type="rel/slide" Target="/ppt/slides/slide2.xml"/>
        </Relationships>"""
        template = f'<a:p xmlns:a="{DRAWING}"><a:r><a:t>{{}}</a:t></a:r></a:p>'
        blob = package(
            {
                "ppt/presentation.xml": doc,
                "ppt/_rels/presentation.xml.rels": rels,
                "ppt/slides/slide1.xml": template.format("后"),
                "ppt/slides/slide2.xml": template.format("先"),
            }
        )
        self.assertEqual(extract.extract("演示.PPTX", blob), "先\n\n后")

    def test_no_parse_for_binary_or_unsupported_format(self):
        for name, blob in (
            ("bad.docx", b"bad"),
            ("test.doc", b"x"),
            ("demo.pdf", b"x"),
            ("raw.txt", b"\xff"),
            ("blank.md", b"\n\t"),
        ):
            with self.subTest(name=name), self.assertRaises(Error):
                extract.extract(name, blob)

    def test_xml_checks(self):
        for raw in ("<!DOCTYPE x><x/>", "<bad>", "<doc/>"):
            with self.assertRaises(Error):
                extract.extract("x.docx", package({"word/document.xml": raw}))
        with patch("panread.extract.XML_BUDGET", 3), self.assertRaises(Error):
            extract.extract("x.docx", package({"word/document.xml": "hello"}))

    def test_plain_text_does_not_emit_terminal_controls(self):
        text = "\ufeff测试\r\nOK\x1b\u202e\tmarkdown"
        self.assertEqual(extract.extract("x.md", text.encode()), "测试\nOK\tmarkdown")


class CommandTests(unittest.TestCase):
    def setUp(self):
        session = Session("/demo", "dummy", 100000)
        session_patch = patch("panread.auth.load_session", return_value=session)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        client_patch = patch("panread.__main__.Client")
        self.client = client_patch.start().return_value
        self.addCleanup(client_patch.stop)

    def command(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = cli.main([*args, "--json"])
        obj = json.loads(out.getvalue())
        self.assertEqual(obj["ok"], status == 0)
        self.assertEqual(err.getvalue(), "")
        return obj

    def test_filtered_results_and_limits(self):
        entries = [
            Entry("资料", 0, True, 1),
            Entry("movie.mp4", 0, False, 2),
            Entry("A.md", 4, False, 3),
            Entry("B.pdf", 20, False, 4),
        ]
        self.client.entries.return_value = entries
        first = self.command("tree", "--docs", "--limit", "1")
        self.assertTrue(first["truncated"])
        self.assertEqual([e["path"] for e in first["items"]], ["A.md"])
        all_items = self.command("tree", "--docs", "--limit", "0")
        self.assertEqual(len(all_items["items"]), 2)
        self.assertFalse(all_items["truncated"])

    def test_read_pagination(self):
        self.client.read_bytes.return_value = ("一二三四".encode(), {"bytes": 12})
        first = self.command("read", "x.txt", "--max-chars", "2")
        self.assertEqual(first["text"], "一二")
        self.assertEqual(first["next_offset"], 2)
        second = self.command("read", "x.txt", "--offset", "2")
        self.assertEqual(second["text"], "三四")
        self.assertIsNone(second["next_offset"])

    def test_read_pdf_refused_before_transfer(self):
        self.assertFalse(self.command("read", "paper.pdf")["ok"])
        self.client.read_bytes.assert_not_called()

    def test_status_and_get(self):
        self.assertEqual(self.command("status")["root"], "/demo")
        self.client.probe.assert_called_once()
        self.client.get.return_value = {"path": "x.pdf", "file": "downloads/x.pdf"}
        result = self.command("get", "x.pdf", "--out", "downloads")
        self.assertEqual(result["file"], "downloads/x.pdf")

    def test_errors_are_redacted(self):
        self.client.probe.side_effect = OSError("private-test-value")
        self.assertNotIn("private-test-value", str(self.command("status")))
        self.assertNotIn("private-test-value", str(self.command("unknown", "private-test-value")))
        self.assertFalse(self.command("get", "a.pdf")["ok"])
