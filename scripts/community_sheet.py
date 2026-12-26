"""Spreadsheets for `community.py bulk`: reads .xlsx/.csv rows and writes the blank template.

Plain zipfile + XML, so no openpyxl is needed. Only the first sheet is read.
"""
import csv
import re
import xml.etree.ElementTree as ET
import zipfile
from xml.sax.saxutils import escape

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS = {"m": MAIN, "r": REL, "rel": PKG_REL}

# (field, header in the template, column width, other headers accepted)
COLUMNS = (
    ("agreed", "Said yes?", 24, ("consent", "agreed")),
    ("zip", "ZIP", 10, ("zip code", "zipcode", "pin", "pin code", "zip or pin")),
    ("category", "Category", 16, ()),
    ("business", "Business name", 26, ("business",)),
    ("title", "Title", 30, ()),
    ("description", "Description", 60, ("details",)),
    ("photos", "Photos", 32, ("pictures", "photo", "picture")),
    ("facebook_url", "Facebook link", 30, ("facebook", "facebook url")),
    ("website", "Website", 26, ()),
    ("contact_email", "Email to show", 26, ("contact email",)),
    ("claim_email", "Email to claim with", 26, ("claim email",)),
)
HELP = (
    "Fill in one row per business on the Cards sheet, then run: python3 scripts/community.py bulk <this file>",
    "Every column is optional, but a row needs at least a name, title, description or photo.",
    "",
    "Said yes?: y, or how and when they agreed. n = the row is skipped. Blank = not asked yet (posted and marked).",
    "ZIP: the business's own ZIP or PIN code. The card shows within 25 miles of it (50 km in India). Blank = 19060.",
    "     More than one area: 19060, 29063 (a card is added in each; codes close together need only one).",
    "Category: Food, Household, Transport, Lifestyle or Something else. Blank = Something else.",
    "Title: up to 100 characters. Blank = the description's first line, or the business name.",
    "Description: up to 2000 characters. Alt+Enter (Option+Enter on a Mac) starts a new line inside the cell.",
    "Photos: put the files in the photos folder next to this file and type their names here, separated by commas:",
    "     asha1.jpg, asha2.jpg     (up to 4; the first is the cover)",
    "  or put one business's photos in their own folder inside photos and type the folder's name:  asha",
    "  Photos pasted into the spreadsheet itself are not used.",
    "Email to show: shown in the app, so only if they agreed to it.",
    "Email to claim with: never shown. Signing up with it lets them claim the card at once.",
)


def _column(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def _text(node):
    """A string's text without the phonetic hints (rPh) some keyboards add."""
    parts = node.findall("m:t", NS) + node.findall("m:r/m:t", NS)
    return "".join(t.text or "" for t in parts)


def _xlsx(path):
    """([(row number, [cell text])], has pasted pictures)"""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            shared = [_text(si) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", NS)]
        rid = ET.fromstring(z.read("xl/workbook.xml")).find("m:sheets/m:sheet", NS).get(f"{{{REL}}}id")
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels")).findall("rel:Relationship", NS)
        target = next(r.get("Target") for r in rels if r.get("Id") == rid)
        sheet = ET.fromstring(z.read(target.lstrip("/") if target.startswith("/") else f"xl/{target}"))
        pasted = any(n.startswith("xl/media/") for n in names)
    rows = []
    for number, row in enumerate(sheet.findall("m:sheetData/m:row", NS), 1):
        cells = {}
        for position, c in enumerate(row.findall("m:c", NS)):
            value, inline = c.find("m:v", NS), c.find("m:is", NS)
            if c.get("t") == "s" and value is not None:
                text = shared[int(value.text)]
            elif inline is not None:
                text = _text(inline)
            else:
                text = (value.text or "") if value is not None else ""
            cells[_column(c.get("r")) if c.get("r") else position] = text
        rows.append((int(row.get("r") or number), [cells.get(i, "") for i in range(max(cells, default=-1) + 1)]))
    return rows, pasted


def _csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(enumerate(csv.reader(f), 1)), False


def read(path):
    """([(row number, {field: text})], has pasted pictures); raises SystemExit with the reason."""
    if not path.lower().endswith((".xlsx", ".csv")):
        raise SystemExit("The spreadsheet must be an .xlsx or .csv file")
    try:
        rows, pasted = _xlsx(path) if path.lower().endswith(".xlsx") else _csv(path)
    except (OSError, ValueError, KeyError, IndexError, StopIteration, AttributeError, csv.Error,
            zipfile.BadZipFile, ET.ParseError) as e:
        raise SystemExit(f"Can't read {path}: {e}")
    rows = [(n, [c.strip() for c in cells]) for n, cells in rows if any(c.strip() for c in cells)]
    if not rows:
        raise SystemExit("The spreadsheet is empty")
    known = {name: field for field, header, _, others in COLUMNS for name in (header.lower(), *others)}
    fields = []
    for header in rows[0][1]:
        name = " ".join(header.lower().split())
        field = known.get(name) or known.get(name.rstrip("?"))
        if header and not field:
            raise SystemExit(f"Unknown column \"{header}\". The columns are: {', '.join(c[1] for c in COLUMNS)}")
        if field and field in fields:
            raise SystemExit(f"There are two \"{header}\" columns")
        fields.append(field)
    out = []
    for number, cells in rows[1:]:
        row = {c[0]: "" for c in COLUMNS}
        row.update({f: v for f, v in zip(fields, cells) if f})
        if any(row.values()):
            out.append((number, row))
    return out, pasted


def _sheet_xml(rows, widths, extra="", header=False):
    cols = "".join(f'<col min="{i}" max="{i}" width="{w}" style="1" customWidth="1"/>' for i, w in enumerate(widths, 1))
    body = "".join(
        f'<row r="{n}">' + "".join(
            f'<c r="{chr(65 + i)}{n}" s="{2 if header else 1}" t="inlineStr"><is>'
            f'<t xml:space="preserve">{escape(v)}</t></is></c>' for i, v in enumerate(row)) + "</row>"
        for n, row in enumerate(rows, 1))
    return (f'<worksheet xmlns="{MAIN}"><cols>{cols}</cols><sheetData>{body}</sheetData>{extra}</worksheet>')


def write_template(path, categories):
    """A blank spreadsheet: a Cards sheet (headers, category list, ZIPs kept as text) and a Help sheet."""
    letter = chr(65 + [c[0] for c in COLUMNS].index("category"))
    choices = (f'<dataValidations count="1"><dataValidation type="list" allowBlank="1" sqref="{letter}2:{letter}1000">'
               f'<formula1>"{",".join(categories)}"</formula1></dataValidation></dataValidations>')
    ct = "application/vnd.openxmlformats-officedocument.spreadsheetml"
    parts = {
        "[Content_Types].xml":
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{ct}.sheet.main+xml"/>'
            f'<Override PartName="/xl/styles.xml" ContentType="{ct}.styles+xml"/>'
            f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{ct}.worksheet+xml"/>'
            f'<Override PartName="/xl/worksheets/sheet2.xml" ContentType="{ct}.worksheet+xml"/></Types>',
        "_rels/.rels":
            f'<Relationships xmlns="{PKG_REL}"><Relationship Id="rId1" Type="{REL}/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml":
            f'<workbook xmlns="{MAIN}" xmlns:r="{REL}"><sheets><sheet name="Cards" sheetId="1" r:id="rId1"/>'
            '<sheet name="Help" sheetId="2" r:id="rId2"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels":
            f'<Relationships xmlns="{PKG_REL}">'
            f'<Relationship Id="rId1" Type="{REL}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{REL}/worksheet" Target="worksheets/sheet2.xml"/>'
            f'<Relationship Id="rId3" Type="{REL}/styles" Target="styles.xml"/></Relationships>',
        # style 1: text (a ZIP keeps its leading 0), wrapped; style 2: the same in bold
        "xl/styles.xml":
            f'<styleSheet xmlns="{MAIN}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            + "".join(f'<xf numFmtId="49" fontId="{f}" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" '
                      f'applyFont="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>' for f in (0, 1))
            + '</cellXfs></styleSheet>',
        "xl/worksheets/sheet1.xml": _sheet_xml([[c[1] for c in COLUMNS]], [c[2] for c in COLUMNS], choices, True),
        "xl/worksheets/sheet2.xml": _sheet_xml([[line] for line in HELP], [120]),
    }
    with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as z:
        for name, xml in parts.items():
            z.writestr(name, f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n{xml}')
