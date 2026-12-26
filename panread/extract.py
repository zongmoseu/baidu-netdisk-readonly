"""Local text preview only. No external programs, macros, link following or OCR."""

import io
import re
import unicodedata
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from .core import Error

SUPPORTED = {".txt", ".md", ".docx", ".pptx"}
XML_BUDGET = 24 * 1024**2
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
PRESENTATION = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def safe_text(text):
    """Remove terminal controls and visual ordering overrides from untrusted output."""
    return "".join(
        c
        for c in text.replace("\r\n", "\n").replace("\r", "\n")
        if c in "\n\t"
        or (
            unicodedata.category(c) not in {"Cc", "Cs"}
            and unicodedata.bidirectional(c)
            not in {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}
        )
    )


class LimitedTree(ET.TreeBuilder):
    """Reject DTDs during parsing and bound the tree before materializing it."""

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.nodes = 0

    def doctype(self, name, pubid, system):
        raise Error("不处理带 DTD 的 XML。")

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 160 or self.nodes > 375000:
            raise Error("Office XML 结构过于复杂。")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


class Office:
    def __init__(self, archive):
        self.archive = archive
        self.remaining = XML_BUDGET
        names = archive.namelist()
        if len(names) > 10000 or len(set(names)) != len(names):
            raise Error("Office 包含重复条目或条目过多。")

    def xml(self, path):
        item = self.archive.getinfo(path)
        if item.file_size > self.remaining:
            raise Error("Office 正文解压后过大。")
        raw = self.archive.read(item)
        self.remaining -= len(raw)
        if b"\x00" in raw or b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
            raise Error("不支持该 XML 格式。")
        # Accept UTF-8 input only. Do not use external entities or resolve XInclude.
        reader = ET.XMLParser(encoding="utf-8", target=LimitedTree())  # noqa: S314 - bounded UTF-8, no DTD
        reader.feed(raw)
        return reader.close()

    def word(self):
        doc = self.xml("word/document.xml")
        body = doc.find(WORD + "body")
        if body is None:
            raise Error("没有识别到 Word 正文。")
        lines = []
        for paragraph in body.iter(WORD + "p"):
            chunks = []
            for run in paragraph.iter(WORD + "r"):
                if run.find(WORD + "rPr/" + WORD + "vanish") is not None:
                    continue
                for child in run:
                    if child.tag == WORD + "t":
                        chunks.append(child.text or "")
                    elif child.tag in {WORD + "br", WORD + "cr"}:
                        chunks.append("\n")
                    elif child.tag == WORD + "tab":
                        chunks.append("\t")
            lines.append("".join(chunks))
        return "\n".join(lines)

    def slides(self):
        doc = self.xml("ppt/presentation.xml")
        rels = self.xml("ppt/_rels/presentation.xml.rels")
        targets = {
            rel.get("Id"): rel.get("Target", "")
            for rel in rels
            if rel.get("Type", "").endswith("/slide") and rel.get("TargetMode") != "External"
        }
        pages = []
        for slide in doc.findall(PRESENTATION + "sldIdLst/" + PRESENTATION + "sldId"):
            raw = targets[slide.attrib[REL]]
            path = raw[1:] if raw.startswith("/") else "ppt/" + raw
            if not re.fullmatch(r"ppt/slides/slide[0-9]+\.xml", path):
                raise Error("幻灯片引用超出预期范围。")
            page = self.xml(path)
            lines = []
            for paragraph in page.iter(DRAWING + "p"):
                lines.append(
                    "".join(
                        "\n" if el.tag == DRAWING + "br" else el.text or ""
                        for el in paragraph.iter()
                        if el.tag in (DRAWING + "t", DRAWING + "br")
                    )
                )
            pages.append("\n".join(lines))
        return "\n\n".join(pages)


def check_format(name):
    suffix = PurePosixPath(name).suffix.lower()
    if suffix not in SUPPORTED:
        raise Error("read 支持 TXT、Markdown、DOCX 和 PPTX。其他格式请用 get 下载。")
    return suffix


def extract(name, blob):
    suffix = check_format(name)
    if suffix in (".txt", ".md"):
        try:
            text = blob.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise Error("纯文本预览仅支持 UTF-8，请先用 get 保存原件。") from None
    else:
        try:
            with ZipFile(io.BytesIO(blob)) as archive:
                office = Office(archive)
                text = office.word() if suffix == ".docx" else office.slides()
        except (
            BadZipFile,
            KeyError,
            ET.ParseError,
            RuntimeError,
            ValueError,
            LookupError,
            EOFError,
        ):
            raise Error("无法识别 Office 正文，文件可能损坏或加密。") from None
    text = safe_text(text)
    if not text.strip():
        raise Error("未提取到可预览文字，文件可能只包含图片。请用 get 核对原件。")
    return text
