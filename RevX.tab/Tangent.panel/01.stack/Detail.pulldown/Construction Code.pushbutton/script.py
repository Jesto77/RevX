# -*- coding: utf-8 -*-
__title__ = "Standardize Codes"
__author__ = "Jesto Joy"
__doc__ = ("Reads the 3-digit code (001-099) from the TYPE NAME of every Detail Item "
           "type and Filled Region type, then fills / overwrites its Type Mark and "
           "Description from the master Excel list. Codes not in the master list "
           "are only reported. Click = update now. Shift+Click = choose the Excel file.")

import clr
from pyrevit import revit, DB, forms, script

# read .xlsx directly (no Excel installation needed)
clr.AddReference("System.IO.Compression")
clr.AddReference("System.Xml")
from System.IO import FileStream, FileMode, FileAccess, FileShare, StreamReader
from System.IO.Compression import ZipArchive, ZipArchiveMode
from System.Xml import XmlDocument, XmlNamespaceManager

doc = revit.doc
out = script.get_output()
cfg = script.get_config()

try:
    text_type = unicode          # IronPython 2
except NameError:
    text_type = str


# ---------------------------------------------------------------------
#  helpers
# ---------------------------------------------------------------------
def norm_code(v):
    """001 / 1 / 1.0 / '1' / ' 001 ' -> '001'. Non-numeric codes kept as text."""
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        try:
            if float(v) == int(v):
                return "%03d" % int(v)
        except Exception:
            pass
        return text_type(v).strip()
    s = text_type(v).strip()
    if s.isdigit():
        return s.zfill(3)
    return s


def norm_text(v):
    if v is None:
        return ""
    return text_type(v).strip()


def get_param(el, bip, name):
    p = el.get_Parameter(bip)
    if p is None:
        p = el.LookupParameter(name)
    return p


def type_name(t):
    p = t.get_Parameter(DB.BuiltInParameter.SYMBOL_NAME_PARAM)
    if p is not None and p.HasValue:
        return p.AsString()
    return DB.Element.Name.__get__(t)


# ---------------------------------------------------------------------
#  1. find the master Excel (the copy synced by ACC Desktop Connector)
#     Normal click = use the saved file and update straight away.
#     Shift + Click = ask for the Excel location (then update).
# ---------------------------------------------------------------------
# ---- OPTIONAL: type the Excel location here to always use it ------------
#      e.g.  MASTER_PATH = r"C:\Users\jesto.joy\DC\ACC\Project\CODES.xlsx"
#      leave "" to use the saved file (Shift + Click the button to choose another Excel file)
MASTER_PATH = r""

import os


def is_shift_click():
    """True when the button was Shift+Clicked (several detection methods)."""
    try:
        if __shiftclick__:
            return True
    except NameError:
        pass
    try:
        from System.Windows.Input import Keyboard, ModifierKeys
        if (Keyboard.Modifiers & ModifierKeys.Shift) == ModifierKeys.Shift:
            return True
    except Exception:
        pass
    return False


path = MASTER_PATH or cfg.get_option("master_path", "")
force_pick = (not MASTER_PATH) and is_shift_click()      # Shift + Click -> ask for the Excel location

if force_pick or not path or not os.path.exists(path):
    path = forms.pick_file(file_ext="xlsx",
                           title="Select the master code list (the ACC / "
                                 "Desktop Connector synced Excel file)")
    if not path:
        script.exit()
    if not MASTER_PATH:
        cfg.master_path = path
        script.save_config()


# ---------------------------------------------------------------------
#  2. read code -> description from Excel
# ---------------------------------------------------------------------
NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def _xml_from_zip(zf, name):
    entry = zf.GetEntry(name)
    if entry is None:
        return None
    sr = StreamReader(entry.Open())
    try:
        txt = sr.ReadToEnd()
    finally:
        sr.Close()
    d = XmlDocument()
    d.LoadXml(txt)
    return d


def _col_index(ref):
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return n


def _row_index(ref):
    digits = "".join(ch for ch in ref if ch.isdigit())
    return int(digits) if digits else 0


def read_sheets(xlsx_path):
    """Return [(sheet_name, {(row, col): value}, nrows, ncols), ...] for all sheets."""
    # FileShare.ReadWrite so it works even if Excel / Desktop Connector has it open
    fs = FileStream(xlsx_path, FileMode.Open, FileAccess.Read,
                    FileShare.ReadWrite)
    zf = ZipArchive(fs, ZipArchiveMode.Read)
    result = []
    try:
        # shared strings
        shared = []
        sdoc = _xml_from_zip(zf, "xl/sharedStrings.xml")
        if sdoc is not None:
            nsm = XmlNamespaceManager(sdoc.NameTable)
            nsm.AddNamespace("m", NS_MAIN)
            for si in sdoc.SelectNodes("//m:si", nsm):
                parts = [t.InnerText for t in si.SelectNodes(".//m:t", nsm)]
                shared.append("".join(parts))

        # list of sheets (name -> file inside the zip)
        wdoc = _xml_from_zip(zf, "xl/workbook.xml")
        rdoc = _xml_from_zip(zf, "xl/_rels/workbook.xml.rels")
        sheets = []
        if wdoc is not None and rdoc is not None:
            rels = {}
            rns = XmlNamespaceManager(rdoc.NameTable)
            rns.AddNamespace("p", NS_PKG)
            for rel in rdoc.SelectNodes("//p:Relationship", rns):
                tgt = rel.GetAttribute("Target").lstrip("/")
                rels[rel.GetAttribute("Id")] = (tgt if tgt.startswith("xl/")
                                                else "xl/" + tgt)
            wns = XmlNamespaceManager(wdoc.NameTable)
            wns.AddNamespace("m", NS_MAIN)
            for sh in wdoc.SelectNodes("//m:sheets/m:sheet", wns):
                rid = sh.GetAttribute("id", NS_REL)
                if rid in rels:
                    sheets.append((sh.GetAttribute("name"), rels[rid]))
        if not sheets:
            sheets = [("Sheet1", "xl/worksheets/sheet1.xml")]

        for sname, spath in sheets:
            doc = _xml_from_zip(zf, spath)
            if doc is None:
                continue
            ns = XmlNamespaceManager(doc.NameTable)
            ns.AddNamespace("m", NS_MAIN)
            cells = {}
            nrows = ncols = 0
            for c in doc.SelectNodes("//m:sheetData/m:row/m:c", ns):
                ref = c.GetAttribute("r")
                if not ref:
                    continue
                r, ci = _row_index(ref), _col_index(ref)
                t = c.GetAttribute("t")
                vnode = c.SelectSingleNode("m:v", ns)
                val = None
                if t == "inlineStr":
                    val = "".join(x.InnerText for x in c.SelectNodes(".//m:t", ns))
                elif vnode is not None:
                    raw = vnode.InnerText
                    if t == "s":
                        val = shared[int(raw)]
                    elif t in ("str", "e", "b"):
                        val = raw
                    else:                                   # number
                        try:
                            f = float(raw)
                            val = int(f) if f == int(f) else f
                        except Exception:
                            val = raw
                if val is None or val == "":
                    continue
                cells[(r, ci)] = val
                nrows = max(nrows, r)
                ncols = max(ncols, ci)
            result.append((sname, cells, nrows, ncols))
    finally:
        zf.Dispose()
        fs.Dispose()
    return result


def _col_letter(n):
    s = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


HEADER_KEY = "construction"      # only the table under this header is read
SOURCE_INFO = ""


def read_master(xlsx_path):
    """Read ONLY the table under the header that contains 'CONSTRUCTION'
    (e.g. 'GENERAL / CONSTRUCTION NOTES'). Other tables on the sheet
    (material / finish / colour / hardscape codes ...) are ignored."""
    global SOURCE_INFO
    master = {}
    dupes = []

    for sname, cells, nrows, ncols in read_sheets(xlsx_path):
        def cell(r, c):
            return cells.get((r, c))

        # 1. find the header cell (first 10 rows)
        head = None
        for r in range(1, min(nrows, 10) + 1):
            for c in range(1, ncols + 1):
                if HEADER_KEY in norm_text(cell(r, c)).lower():
                    head = (r, c)
                    break
            if head:
                break
        if not head:
            continue
        hr, hc = head

        # 2. column-title row under it: NO. | DESCRIPTION | CODE
        desc_col = code_col = None
        title_row = None
        for r in range(hr + 1, hr + 4):
            d = k = None
            c = hc
            while c <= ncols and norm_text(cell(r, c)):      # stop at first blank column
                h = norm_text(cell(r, c)).lower()
                if d is None and "description" in h:
                    d = c
                if k is None and ("code" in h or "mark" in h):
                    k = c
                c += 1
            if d and k:
                desc_col, code_col, title_row = d, k, r
                break
        if not desc_col:
            continue

        # 3. read only those two columns
        for r in range(title_row + 1, nrows + 1):
            code = norm_code(cell(r, code_col))
            desc = norm_text(cell(r, desc_col))
            if not code or not desc:
                continue
            if code in master and master[code] != desc:
                dupes.append((code, master[code], desc))
                continue
            master[code] = desc
        SOURCE_INFO = "sheet '{}', header '{}' ({}{}), code column {}, description column {}".format(
            sname, norm_text(cell(hr, hc)), _col_letter(hc), hr,
            _col_letter(code_col), _col_letter(desc_col))
        break

    if not SOURCE_INFO:
        raise Exception("No header containing '{}' found in the first 10 rows "
                        "of any sheet.".format(HEADER_KEY.upper()))
    return master, dupes


try:
    master, dupes = read_master(path)
except Exception as ex:
    forms.alert("Could not read the Excel file:\n{}\n\n{}".format(path, ex),
                exitscript=True)

if not master:
    forms.alert("No code / description rows found in:\n{}\n\n"
                "Expected a table under a header containing 'CONSTRUCTION' with "
                "'Description' and 'Code' columns.".format(path), exitscript=True)


# ---------------------------------------------------------------------
#  3. collect Detail Item types + Filled Region types
# ---------------------------------------------------------------------
items = []   # (kind, element type)
for t in (DB.FilteredElementCollector(doc)
          .OfCategory(DB.BuiltInCategory.OST_DetailComponents)
          .WhereElementIsElementType().ToElements()):
    items.append(("Detail Item", t))
for t in (DB.FilteredElementCollector(doc)
          .OfClass(DB.FilledRegionType).ToElements()):
    items.append(("Filled Region", t))



# ---------------------------------------------------------------------
#  4. read the 3-digit code from the TYPE NAME, then set Type Mark + Description
# ---------------------------------------------------------------------
import re
# 3 digits on their own (not part of a longer number, not a size like 100mm / 300x300)
CODE_RE = re.compile(r"(?<!\d)(?<!\d\.)(\d{3})(?!\d)(?!\.\d)(?!\s*(?:mm|cm|m\b|x|%))", re.I)

changed, unknown, no_code, locked = [], [], [], []
multi = []
ok = 0


def find_code(name):
    """First 3-digit number in the name that exists in the master list
    (falls back to the first 3-digit number, which is then reported)."""
    found = CODE_RE.findall(name or "")
    if not found:
        return None, []
    for f in found:
        if f in master:
            return f, found
    return found[0], found


def set_text(p, value):
    """Set a text parameter only if it differs. Returns True if changed."""
    cur = norm_text(p.AsString() if p.HasValue else "")
    if cur == value:
        return False, cur
    if not p.IsReadOnly:
        p.Set(value)
    return True, cur


def process():
    global ok
    for kind, t in items:
        mark_p = get_param(t, DB.BuiltInParameter.ALL_MODEL_TYPE_MARK,
                           "Type Mark")
        desc_p = get_param(t, DB.BuiltInParameter.ALL_MODEL_DESCRIPTION,
                           "Description")
        tname = type_name(t)
        label = tname
        if kind == "Detail Item":
            try:
                label = "{} : {}".format(t.FamilyName, tname)
            except Exception:
                pass
        if mark_p is None or desc_p is None:
            continue

        code, all_codes = find_code(tname)
        if code is None:
            no_code.append((kind, label))
            continue
        if len(set(all_codes)) > 1:
            multi.append((kind, label, ", ".join(all_codes), code))
        if code not in master:
            unknown.append((kind, label, code))
            continue
        standard = master[code]

        cur_mark = norm_code(mark_p.AsString() if mark_p.HasValue else "")
        cur_desc = norm_text(desc_p.AsString() if desc_p.HasValue else "")
        if cur_mark == code and cur_desc == standard:
            ok += 1
            continue
        if mark_p.IsReadOnly or desc_p.IsReadOnly:
            locked.append((kind, label, code))
            continue
        try:
            mark_p.Set(code)
            desc_p.Set(standard)
        except Exception as ex:        # e.g. type owned by another user in the central model
            locked.append((kind, label, code))
            continue
        changed.append((kind, label, code,
                        cur_mark or "(empty)", cur_desc or "(empty)", standard))


with revit.Transaction("Standardize Codes"):
    process()