"""ملف Excel حقيقي (.xlsx) بلا مكتبة إضافية.

الخادم لا يحمل openpyxl، وإضافتها تعني بناء صورة جديدة لأجل جدول واحد.
ملف xlsx هو ملف zip فيه بضعة ملفات XML، وما يحتاجه البنك والمحاسب صفوفٌ من
نصوص وأرقام، فهذا يكفي: نصوص مضمّنة (inlineStr) بلا جدول نصوص مشترك،
والأرقام أرقامٌ يجمعها Excel، والورقة من اليمين إلى اليسار.
"""
import io
import zipfile
from decimal import Decimal
from xml.sax.saxutils import escape

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '{sheets}'
    '<Override PartName="/xl/styles.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
    '</Types>')
_SHEET_TYPE = ('<Override PartName="/xl/worksheets/sheet{n}.xml" '
               'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/></Relationships>')
# Style 1 is bold, for the header row; 2 is a whole number with thousands commas.
_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="2"><font><sz val="11"/><name val="Arial"/></font>'
    '<font><b/><sz val="11"/><name val="Arial"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border/></borders>'
    '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
    '<cellXfs count="3"><xf/><xf fontId="1" applyFont="1"/>'
    '<xf numFmtId="3" applyNumberFormat="1"/></cellXfs>'
    '</styleSheet>')


def _column(index):
    letters = ''
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def _cell(ref, value, header):
    if isinstance(value, bool) or value is None:
        value = '' if value is None else ('نعم' if value else 'لا')
    if isinstance(value, (int, float, Decimal)) and not header:
        return f'<c r="{ref}" s="2"><v>{value}</v></c>'
    style = ' s="1"' if header else ''
    text = escape(str(value))
    return f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{text}</t></is></c>'


def _sheet(rows):
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           '<sheetViews><sheetView rightToLeft="1" workbookViewId="0"/></sheetViews><sheetData>']
    for r, row in enumerate(rows, start=1):
        cells = ''.join(_cell(f'{_column(c)}{r}', value, r == 1) for c, value in enumerate(row))
        out.append(f'<row r="{r}">{cells}</row>')
    out.append('</sheetData></worksheet>')
    return ''.join(out)


def workbook(sheets):
    """`sheets`: [(name, rows)], the first row of each being its header. Returns bytes."""
    names = ''.join(f'<sheet name="{escape(name[:31])}" sheetId="{n}" r:id="rId{n}"/>'
                    for n, (name, _rows) in enumerate(sheets, start=1))
    rels = ''.join(
        f'<Relationship Id="rId{n}" '
        f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{n}.xml"/>' for n in range(1, len(sheets) + 1))
    styles_id = len(sheets) + 1
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', _CONTENT_TYPES.format(
            sheets=''.join(_SHEET_TYPE.format(n=n) for n in range(1, len(sheets) + 1))))
        z.writestr('_rels/.rels', _ROOT_RELS)
        z.writestr('xl/workbook.xml',
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   f'<sheets>{names}</sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels',
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'{rels}<Relationship Id="rId{styles_id}" '
                   'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
                   'Target="styles.xml"/></Relationships>')
        z.writestr('xl/styles.xml', _STYLES)
        for n, (_name, rows) in enumerate(sheets, start=1):
            z.writestr(f'xl/worksheets/sheet{n}.xml', _sheet(rows))
    return buffer.getvalue()


XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
