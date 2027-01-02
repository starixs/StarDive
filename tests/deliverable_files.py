"""Tiny in-memory documents for testing file delivery. No desktop or office suite."""

from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image

_SCHEMA = "http://schemas.openxmlformats.org"
_REL = f"{_SCHEMA}/officeDocument/2006/relationships"
_TYPE = "application/vnd.openxmlformats-officedocument."


def document_bytes(suffix: str) -> bytes:
    buffer = BytesIO()
    if suffix == ".pdf":
        Image.new("RGB", (8, 8), "blue").save(buffer, format="PDF")
        return buffer.getvalue()

    parts = {}
    links = {}
    if suffix == ".docx":
        main = "word/document.xml"
        parts[main] = (
            "wordprocessingml.document.main",
            f"""
            <w:document xmlns:w="{_SCHEMA}/wordprocessingml/2006/main">
              <w:body><w:p><w:r><w:t>Report</w:t></w:r></w:p></w:body>
            </w:document>""",
        )
    elif suffix == ".xlsx":
        main = "xl/workbook.xml"
        ns = f"{_SCHEMA}/spreadsheetml/2006/main"
        parts[main] = (
            "spreadsheetml.sheet.main",
            f"""
            <workbook xmlns="{ns}" xmlns:r="{_REL}">
              <sheets><sheet name="Report" sheetId="1" r:id="rId1"/></sheets>
            </workbook>""",
        )
        links["xl/_rels/workbook.xml.rels"] = ("worksheet", "worksheets/sheet1.xml")
        parts["xl/worksheets/sheet1.xml"] = (
            "spreadsheetml.worksheet",
            f"""
            <worksheet xmlns="{ns}">
              <sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Report</t></is></c></row></sheetData>
            </worksheet>""",
        )
    elif suffix == ".pptx":
        main = "ppt/presentation.xml"
        ns = f"{_SCHEMA}/presentationml/2006/main"
        parts[main] = (
            "presentationml.presentation.main",
            f"""
            <p:presentation xmlns:p="{ns}" xmlns:r="{_REL}">
              <p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>
            </p:presentation>""",
        )
        links["ppt/_rels/presentation.xml.rels"] = ("slide", "slides/slide1.xml")
        parts["ppt/slides/slide1.xml"] = (
            "presentationml.slide",
            f"""
            <p:sld xmlns:p="{ns}" xmlns:a="{_SCHEMA}/drawingml/2006/main"><p:cSld><p:spTree>
              <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
              <p:grpSpPr/><p:sp>
                <p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr/>
                <p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>Report</a:t></a:r></a:p></p:txBody>
              </p:sp>
            </p:spTree></p:cSld></p:sld>""",
        )
    else:
        return b"synthetic"

    links["_rels/.rels"] = ("officeDocument", main)
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        types = []
        for name, (kind, xml) in parts.items():
            types.append(f'<Override PartName="/{name}" ContentType="{_TYPE}{kind}+xml"/>')
            archive.writestr(name, xml.strip())
        for name, (kind, target) in links.items():
            archive.writestr(
                name,
                f"""
                <Relationships xmlns="{_SCHEMA}/package/2006/relationships">
                  <Relationship Id="rId1" Type="{_REL}/{kind}" Target="{target}"/>
                </Relationships>""".strip(),
            )
        archive.writestr(
            "[Content_Types].xml",
            f"""
            <Types xmlns="{_SCHEMA}/package/2006/content-types">
              <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
              <Default Extension="xml" ContentType="application/xml"/>
              {"".join(types)}
            </Types>""".strip(),
        )
    return buffer.getvalue()
