"""Synthetic Office relationships and real PDF page trees, all in temporary files."""

from __future__ import annotations

import io
import struct
import zlib
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from deliverable_files import document_bytes
from freefall.stardive.engines.document_evidence import document_structure_matches

_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"


def _slide(path, content, *, target="slides/slide1.xml", chart=False, external=False):
    with ZipFile(io.BytesIO(document_bytes(".pptx"))) as src, ZipFile(path, "w", ZIP_DEFLATED) as out:
        for member in src.namelist():
            data = src.read(member)
            if member == "ppt/slides/slide1.xml":
                xml = data.decode()
                data = (xml[: xml.index("<p:sp>")] + content + xml.split("</p:sp>", 1)[1]).encode()
            if member == "ppt/_rels/presentation.xml.rels":
                data = data.replace(b"slides/slide1.xml", target.encode())
            out.writestr(member, data)
        if chart:
            mode = ' TargetMode="External"' if external else ""
            out.writestr(
                "ppt/slides/_rels/slide1.xml.rels",
                f'<Relationships><Relationship Id="c1" Type="{_REL}/chart" '
                f'Target="../charts/chart1.xml"{mode}/></Relationships>',
            )
            out.writestr(
                "ppt/charts/chart1.xml",
                f'<c:chartSpace xmlns:c="{_CHART}"><c:chart><c:plotArea><c:barChart>'
                '<c:ser><c:idx val="0"/></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>',
            )


_TABLE = "<p:graphicFrame><a:graphic><a:graphicData><a:tbl><a:tr><a:tc><a:txBody><a:p><a:r><a:t>12</a:t></a:r></a:p></a:txBody></a:tc></a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
_CHART_REF = (
    f'<p:graphicFrame><a:graphic><a:graphicData><c:chart xmlns:c="{_CHART}" xmlns:r="{_REL}" r:id="c1"/>'
    "</a:graphicData></a:graphic></p:graphicFrame>"
)
_SHAPE = "<p:sp><p:txBody><a:p><a:r><a:t>Report</a:t></a:r></a:p></p:txBody></p:sp>"


@pytest.mark.parametrize(
    "body, options, expected",
    [
        (_TABLE, {}, True),
        (f"<p:grpSp><p:grpSp>{_SHAPE}</p:grpSp></p:grpSp>", {}, True),
        (_CHART_REF, {"chart": True}, True),
        (_SHAPE, {"target": "../ppt/slides/slide1.xml"}, True),
        (_SHAPE, {"target": "/ppt/slides/slide1.xml"}, True),
        (_CHART_REF, {}, False),
        (_CHART_REF, {"chart": True, "external": True}, False),
        ("<p:grpSp/>", {}, False),
        ("<p:graphicFrame/>", {}, False),
        ("<p:spTree/>", {}, False),
    ],
)
def test_slide_structure(tmp_path, body, options, expected):
    path = tmp_path / "report.pptx"
    _slide(path, body, **options)
    assert document_structure_matches(path) is expected


def _one_page(*, compress_page=False, padding=0):
    """A single blank page with a PDF 1.7 cross-reference stream."""
    pdf = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}

    def put(index, value):
        offsets[index] = len(pdf)
        pdf.extend(f"{index} 0 obj\n".encode() + value + b"\nendobj\n")

    def stream(attrs, body):
        return b"<< " + attrs + f" /Length {len(body)} >>\nstream\n".encode() + body + b"\nendstream"

    put(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    put(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    page = b"<< /Type /Page /Parent 2 0 R /Resources << >> /MediaBox [0 0 300 200] >>"
    if compress_page:
        put(4, stream(b"/Type /ObjStm /N 1 /First 4 /Filter /FlateDecode", zlib.compress(b"3 0 " + page)))
    else:
        pdf.extend(b"\n" * padding)
        put(3, page)
        pdf.extend(b"\n" * padding)
    xref = 5 if compress_page else 4
    offsets[xref] = len(pdf)
    entries = [(0, 0, 65535)]
    for n in range(1, xref + 1):
        entries.append((2, 4, 0) if n == 3 and compress_page else (1, offsets[n], 0))
    body = b"".join(struct.pack(">BIH", *record) for record in entries)
    put(xref, stream(f"/Type /XRef /Root 1 0 R /Size {xref + 1} /W [1 4 2]".encode(), body))
    pdf.extend(f"startxref\n{offsets[xref]}\n%%EOF\n".encode())
    return bytes(pdf)


@pytest.mark.parametrize("mode", ["ordinary", "middle", "compressed"])
def test_pdf_structure_checks_the_page_tree(tmp_path, mode):
    from pypdf import PdfReader, get_configuration

    file = tmp_path / "report.pdf"
    file.write_bytes(_one_page(compress_page=mode == "compressed", padding=70000 if mode == "middle" else 0))
    with PdfReader(file, strict=True) as reader:
        assert len(reader.pages) == 1 and int(reader.pages[0].mediabox.width) == 300
    previous = get_configuration()
    assert document_structure_matches(file)
    assert get_configuration() is previous


@pytest.mark.parametrize(
    "content", [b"%PDF-1.7\n%%EOF\n", _one_page()[:-11], _one_page().replace(b"/Kids [3 0 R]", b"/Kids [     ]")]
)
def test_pdf_without_a_readable_page_is_not_delivery(tmp_path, content):
    file = tmp_path / "missing.pdf"
    file.write_bytes(content)
    assert not document_structure_matches(file)


def _workbook(path, sheets):
    """Build worksheet and chartsheet relationships in workbook order."""
    with ZipFile(io.BytesIO(document_bytes(".xlsx"))) as src, ZipFile(path, "w", ZIP_DEFLATED) as out:
        out.writestr("_rels/.rels", src.read("_rels/.rels"))
        types = src.read("[Content_Types].xml").decode().split('<Override PartName="/xl/worksheets')[0]
        refs, links = [], []
        for number, content in enumerate(sheets, 1):
            kind = "chartsheet" if content in {"chart", "outside"} else "worksheet"
            part = f"{kind}s/sheet{number}.xml"
            refs.append(f'<sheet name="Sheet{number}" sheetId="{number}" r:id="r{number}"/>')
            mode = ' TargetMode="External"' if content == "outside" else ""
            links.append(f'<Relationship Type="{_REL}/{kind}" Id="r{number}" Target="{part}"{mode}/>')
            types += (
                f'<Override PartName="/xl/{part}" '
                f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.{kind}+xml"/>'
            )
            if content == "missing":
                continue
            body = (
                "<chartsheet/>" if kind == "chartsheet" else f"<worksheet><sheetData>{content}</sheetData></worksheet>"
            )
            out.writestr("xl/" + part, body)
        out.writestr("[Content_Types].xml", types + "</Types>")
        out.writestr("xl/workbook.xml", f'<workbook xmlns:r="{_REL}"><sheets>{"".join(refs)}</sheets></workbook>')
        out.writestr("xl/_rels/workbook.xml.rels", "<Relationships>" + "".join(links) + "</Relationships>")


_VALUE = "<row><c><v>0</v></c></row>"
_STYLE = '<row><c s="1"/></row>'


@pytest.mark.parametrize(
    "sheets,expected",
    [
        (["", _VALUE], True),
        (["chart", "", _VALUE], True),
        ([_STYLE, "<row><c><f>SUM(A2:A5)</f></c></row>"], True),
        (["chart"], False),
        ([_STYLE], False),
        (["<row><c><is><t>  </t></is></c></row>"], False),
        ([_VALUE, "missing"], False),
        ([_VALUE, "outside"], False),
        (["", "", "", "", _VALUE], False),
    ],
)
def test_worksheet_evidence_checks_all_references_and_samples_only_real_sheets(tmp_path, sheets, expected):
    path = tmp_path / "book.xlsx"
    _workbook(path, sheets)
    assert document_structure_matches(path) is expected


def test_worksheet_samples_share_one_xml_budget(tmp_path):
    path = tmp_path / "book.xlsx"
    _workbook(path, [" " * (2 << 20), " " * (2 << 20) + _VALUE])
    assert not document_structure_matches(path)
