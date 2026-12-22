# -*- coding: utf-8 -*-
"""Sheet Expor .

Selection -> Format -> Create workflow with custom file naming.
Exports PDF / DWG / DGN / DWF / NWC / IFC / IMG.

Compatible with Revit 2024, 2025, 2026, 2027 (IronPython 2.7, 3.x and CPython).
"""

__title__ = "Export"
__author__ = "Jesto Joy"
__doc__ = ("Batch export sheets and views to PDF, DWG, DGN, DWF, NWC, IFC and "
           "images with fully customisable file naming.")

import os
import re
import sys
import json
import time
import shutil
import codecs
import datetime
import traceback

import clr

clr.AddReference("System")
clr.AddReference("System.Core")
clr.AddReference("PresentationCore")
clr.AddReference("PresentationFramework")
clr.AddReference("WindowsBase")
clr.AddReference("System.Windows.Forms")

import System
from System import Guid, EventHandler
from System.Windows import RoutedEventHandler
from System.Collections.Generic import List
from System.Collections.ObjectModel import ObservableCollection
from System.ComponentModel import INotifyPropertyChanged, PropertyChangedEventArgs
from System.Windows import Visibility
from System.Windows.Media import VisualTreeHelper
from System.Windows.Controls import CheckBox
from System.Windows.Data import CollectionViewSource, Binding, PropertyGroupDescription
from System.Windows.Input import Cursors, Key
from System.Windows.Threading import DispatcherPriority
from System.Windows.Controls import TextChangedEventHandler
from System.Windows.Controls.Primitives import TextBoxBase
from System.Windows.Forms import (FolderBrowserDialog, DialogResult,
                                  OpenFileDialog, SaveFileDialog)

from Autodesk.Revit import DB
from Autodesk.Revit.DB import (
    FilteredElementCollector, ViewSheet, View, ViewType, ElementId,
    BuiltInParameter, Transaction, TransactionGroup, StorageType,
    ViewSet, ImageExportOptions, ImageFileType, ImageResolution,
    ZoomFitType, ExportRange, FitDirectionType,
    DWGExportOptions, DGNExportOptions, DWFExportOptions,
    ExportUnit, ACADVersion, ViewSheetSet, ExportDWGSettings,
    ExportDGNSettings, DWFImageQuality,
)

from pyrevit import revit, forms, script, HOST_APP

# --------------------------------------------------------------------------- #
#  Environment
# --------------------------------------------------------------------------- #

doc = revit.doc
uidoc = revit.uidoc
# NOTE: pyrevit.revit exposes only doc/uidoc/docs/active_view - there is no
# `revit.uiapp`. HOST_APP is the supported accessor across all pyRevit builds.
uiapp = HOST_APP.uiapp
app = HOST_APP.app

if doc is None or uidoc is None:
    # `exitscript` on an OK-only alert does not stop execution, so exit here.
    forms.alert("No active Revit document.\n\nOpen a project and run "
                "Sheet Export again.", title="Sheet Export")
    sys.exit()

logger = script.get_logger()
output = script.get_output()

try:
    REVIT_VERSION = int(app.VersionNumber)
except Exception:
    REVIT_VERSION = int(HOST_APP.version)
XAML_FILE = "ui.xaml"
CURRENT_RULE_LABEL = "<current rule>"
# naming rules live here as plain .xml files - drop one in and it appears
RULES_DIR = os.path.join(
    os.getenv("APPDATA") or os.path.expanduser("~"),
    "pyRevit", "SheetExport", "NamingRules")

ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def eid_value(eid):
    """ElementId -> int, valid on every version (IntegerValue removed in 2024+)."""
    try:
        return eid.Value
    except AttributeError:
        return eid.IntegerValue


def sanitize(name, replace=True):
    if not name:
        return "Unnamed"
    if replace:
        name = ILLEGAL.sub("-", name)
    return name.strip().strip(".")


def unique_path(path, overwrite):
    """Return a free path; if overwrite, remove the existing one instead."""
    if not os.path.exists(path):
        return path
    if overwrite:
        try:
            os.remove(path)
            return path
        except Exception:
            pass
    base, ext = os.path.splitext(path)
    i = 1
    while os.path.exists("%s (%d)%s" % (base, i, ext)):
        i += 1
    return "%s (%d)%s" % (base, i, ext)


# --------------------------------------------------------------------------- #
#  Row view-model
# --------------------------------------------------------------------------- #

class ExportItem(INotifyPropertyChanged, object):
    """One sheet or view row in the Selection grid."""

    def __init__(self, element, is_sheet):
        self._handlers = []
        self._selected = False
        self._custom = ""
        self._group_key = ""

        self.Element = element
        self.IsSheet = is_sheet
        self.Id = element.Id
        self.IdValue = eid_value(element.Id)

        if is_sheet:
            self.Number = element.SheetNumber
            self.Name = element.Name
        else:
            self.Number = ""
            try:
                self.Name = element.Name
            except Exception:
                self.Name = "<unnamed>"

        self.Revision = self._revision(element, is_sheet)
        self.Size = self._size(element, is_sheet)
        self.ViewTypeName = str(element.ViewType)
        self._search = (u"%s %s %s" % (self.Number, self.Name, self.Size)).lower()

    # --- INotifyPropertyChanged -------------------------------------------- #
    def add_PropertyChanged(self, handler):
        self._handlers.append(handler)

    def remove_PropertyChanged(self, handler):
        if handler in self._handlers:
            self._handlers.remove(handler)

    def _notify(self, prop):
        args = PropertyChangedEventArgs(prop)
        for h in list(self._handlers):
            try:
                h(self, args)
            except Exception:
                pass

    # --- bound properties --------------------------------------------------- #
    @property
    def IsSelected(self):
        return self._selected

    @IsSelected.setter
    def IsSelected(self, value):
        value = bool(value)
        if value != self._selected:
            self._selected = value
            self._notify("IsSelected")
            if SELECTION_CALLBACK[0]:
                SELECTION_CALLBACK[0]()

    @property
    def CustomFileName(self):
        return self._custom

    @CustomFileName.setter
    def CustomFileName(self, value):
        self._custom = value or ""
        self._notify("CustomFileName")

    @property
    def GroupKey(self):
        """Value of whichever parameter the grid is currently grouped by
        (Selection tab). Recomputed by _apply_grouping() whenever the
        grouping checkbox or parameter combo changes."""
        return self._group_key

    @GroupKey.setter
    def GroupKey(self, value):
        value = value or "Unassigned"
        if value != self._group_key:
            self._group_key = value
            self._notify("GroupKey")

    # --- helpers ------------------------------------------------------------ #
    @staticmethod
    def _revision(element, is_sheet):
        if not is_sheet:
            return ""
        try:
            p = element.get_Parameter(BuiltInParameter.SHEET_CURRENT_REVISION)
            return p.AsString() or "" if p else ""
        except Exception:
            return ""

    @staticmethod
    def _size(element, is_sheet):
        """Sheet size, resolved from the pre-built title block map.

        Never query the database per row here: SIZE_MAP is filled with a single
        bulk collector in build_titleblock_map() before the rows are created.
        """
        if not is_sheet:
            return ""
        return SIZE_MAP.get(eid_value(element.Id), "-")

    def matches(self, term):
        return term in self._search


SELECTION_CALLBACK = [None]

# sheet-id -> paper size, built once in a single database pass
SIZE_MAP = {}

_SIZE_TOKENS = ("A0", "A1", "A2", "A3", "A4",
                "ARCH E", "ARCH D", "ARCH C", "ARCH B", "ARCH A",
                "ANSI E", "ANSI D", "ANSI C", "ANSI B", "ANSI A")


def build_titleblock_map():
    """Collect every title block once and map it to its owner sheet.

    One collector for the whole model instead of one per sheet - this is the
    difference between a window that opens instantly and one that stalls.
    """
    SIZE_MAP.clear()
    try:
        tblocks = FilteredElementCollector(doc) \
            .OfCategory(DB.BuiltInCategory.OST_TitleBlocks) \
            .WhereElementIsNotElementType().ToElements()
    except Exception:
        return

    for tb in tblocks:
        try:
            sheet_id = eid_value(tb.OwnerViewId)
            if sheet_id in SIZE_MAP:
                continue
            name = ""
            try:
                # type name carries the paper size (e.g. "A1 Metric")
                tsym = doc.GetElement(tb.GetTypeId())
                if tsym:
                    p = tsym.get_Parameter(BuiltInParameter.SYMBOL_NAME_PARAM)
                    name = (p.AsString() if p else "") or ""
            except Exception:
                name = ""
            upper = name.upper()
            size = next((t for t in _SIZE_TOKENS if t in upper), name or "-")
            SIZE_MAP[sheet_id] = size
        except Exception:
            continue


# --------------------------------------------------------------------------- #
#  Parameter harvesting for custom naming
# --------------------------------------------------------------------------- #

BUILTIN_TOKENS = [
    "Sheet Number", "Sheet Name", "Current Revision", "Current Revision Date",
    "Current Revision Description", "View Name", "View Type", "Scale",
    "Project Number", "Project Name", "Client Name", "File Name (model)",
    "Date (yyyy-mm-dd)", "Date (yyyymmdd)", "Time (hhmm)", "Sheet Issue Date",
    "Drawn By", "Checked By", "Designed By", "Approved By",
]


def collect_parameters(items):
    """Union of instance parameter names across the sample plus built-in tokens."""
    names = set()
    none_storage = getattr(StorageType, "None")
    for item in items[:8]:
        try:
            for p in item.Element.Parameters:
                if p.Definition and p.StorageType != none_storage:
                    names.add(p.Definition.Name)
        except Exception:
            continue
    try:
        pinfo = doc.ProjectInformation
        for p in pinfo.Parameters:
            if p.Definition:
                names.add(p.Definition.Name)
    except Exception:
        pass
    extra = sorted(n for n in names if n not in BUILTIN_TOKENS)
    return BUILTIN_TOKENS + extra


def param_value(item, token):
    """Resolve one naming token for one row."""
    el = item.Element
    now = datetime.datetime.now()

    if token == "Sheet Number":
        return item.Number
    if token in ("Sheet Name", "View Name"):
        return item.Name
    if token == "Current Revision":
        return item.Revision
    if token == "View Type":
        return item.ViewTypeName
    if token == "Date (yyyy-mm-dd)":
        return now.strftime("%Y-%m-%d")
    if token == "Date (yyyymmdd)":
        return now.strftime("%Y%m%d")
    if token == "Time (hhmm)":
        return now.strftime("%H%M")
    if token == "File Name (model)":
        try:
            return os.path.splitext(os.path.basename(doc.PathName))[0] or "Model"
        except Exception:
            return "Model"
    if token == "Scale":
        try:
            return str(el.Scale)
        except Exception:
            return ""

    # element parameter, then project information
    for source in (el, doc.ProjectInformation):
        try:
            p = source.LookupParameter(token)
            if p:
                if p.StorageType == StorageType.String:
                    return p.AsString() or ""
                val = p.AsValueString()
                if val:
                    return val
                if p.StorageType == StorageType.Integer:
                    return str(p.AsInteger())
                if p.StorageType == StorageType.Double:
                    return str(round(p.AsDouble(), 3))
                if p.StorageType == StorageType.ElementId:
                    other = doc.GetElement(p.AsElementId())
                    return other.Name if other else ""
        except Exception:
            continue
    return ""


def build_name(item, tokens, separator, prefix, suffix,
               remove_spaces, upper, do_sanitize):
    parts = [param_value(item, t) for t in tokens]
    parts = [p for p in parts if p]
    sep = "" if separator == "none" else separator
    name = sep.join(parts)
    if prefix:
        name = prefix + name
    if suffix:
        name = name + suffix
    if remove_spaces:
        name = name.replace(" ", "")
    if upper:
        name = name.upper()
    # fall back to the sheet number / view name before sanitising, otherwise
    # an empty rule would silently produce "Unnamed" for every row
    if not name.strip():
        name = item.Number or item.Name
    if do_sanitize:
        name = sanitize(name, True)
    return name


# --------------------------------------------------------------------------- #
#  Custom File Name dialog (modal, opened from the Selection tab)
# --------------------------------------------------------------------------- #

DEFAULT_SEPARATOR = "-"          # preset separator (editable in the dialog)
DEFAULT_RULE = dict(tokens=["Sheet Number", "Sheet Name"], separator=DEFAULT_SEPARATOR,
                    prefix="", suffix="", remove_spaces=False, upper=False,
                    do_sanitize=True)


class NamingWindow(forms.WPFWindow):
    """Builds a file-naming rule. Returns the rule via .result (None = cancel)."""

    XML_FILTER = "Sheet Export naming rule (*.xml)|*.xml|All files (*.*)|*.*"

    def __init__(self, available, rule, sample, start_dir):
        forms.WPFWindow.__init__(self, "naming.xaml")
        self.result = None
        self._sample = sample
        self._start_dir = start_dir
        self._available = list(available)

        for name in self._available:
            self.LstAvailable.Items.Add(name)
        for token in rule.get("tokens", []):
            self.LstSelected.Items.Add(token)
            if token not in self._available:
                self.LstAvailable.Items.Add(token)

        self.CmbSeparator.Text = rule.get("separator", DEFAULT_SEPARATOR)
        self.TxtPrefix.Text = rule.get("prefix", "")
        self.TxtSuffix.Text = rule.get("suffix", "")
        self.ChkRemoveSpaces.IsChecked = rule.get("remove_spaces", False)
        self.ChkUppercase.IsChecked = rule.get("upper", False)
        self.ChkSanitize.IsChecked = rule.get("do_sanitize", True)

        self.BtnAddParam.Click += self.on_add
        self.BtnRemoveParam.Click += self.on_remove
        self.BtnParamUp.Click += lambda s_, e_: self._move(-1)
        self.BtnParamDown.Click += lambda s_, e_: self._move(1)
        self.LstAvailable.MouseDoubleClick += self.on_add
        self.LstSelected.MouseDoubleClick += self.on_remove
        self.LstSelected.SelectionChanged += self.on_sel_changed
        self.TxtParamSearch.TextChanged += self.on_filter
        self.BtnSaveXml.Click += self.on_save_xml
        self.BtnLoadXml.Click += self.on_load_xml
        self.BtnApplyNaming.Click += self.on_apply
        self.BtnCancelNaming.Click += self.on_cancel

        for ctrl in (self.CmbSeparator,):
            ctrl.SelectionChanged += self.on_changed
        # the separator combo is editable: catch typed text as well as picks
        self.CmbSeparator.AddHandler(
            TextBoxBase.TextChangedEvent,
            TextChangedEventHandler(self.on_changed))
        for ctrl in (self.TxtPrefix, self.TxtSuffix):
            ctrl.TextChanged += self.on_changed
        for ctrl in (self.ChkRemoveSpaces, self.ChkUppercase, self.ChkSanitize):
            ctrl.Checked += self.on_changed
            ctrl.Unchecked += self.on_changed

        self.on_sel_changed(None, None)
        self._refresh_preview()

    # ---------------- rule ----------------
    def current_rule(self):
        sep_item = self.CmbSeparator.SelectedItem
        sep = str(sep_item) if sep_item is not None else (self.CmbSeparator.Text or DEFAULT_SEPARATOR)
        return dict(
            tokens=[str(t) for t in self.LstSelected.Items],
            separator=sep,
            prefix=self.TxtPrefix.Text or "",
            suffix=self.TxtSuffix.Text or "",
            remove_spaces=bool(self.ChkRemoveSpaces.IsChecked),
            upper=bool(self.ChkUppercase.IsChecked),
            do_sanitize=bool(self.ChkSanitize.IsChecked),
        )

    def _refresh_preview(self):
        rule = self.current_rule()
        if not rule["tokens"]:
            self.TxtNamePreview.Text = "(add at least one parameter)"
            self.BtnApplyNaming.IsEnabled = False
            return
        self.BtnApplyNaming.IsEnabled = True
        if self._sample is None:
            self.TxtNamePreview.Text = "(no sheets loaded)"
            return
        self.TxtNamePreview.Text = build_name(self._sample, **rule) + ".pdf"

    # ---------------- handlers ----------------
    def on_changed(self, sender, args):
        self._refresh_preview()

    def on_filter(self, sender, args):
        term = (self.TxtParamSearch.Text or "").strip().lower()
        self.LstAvailable.Items.Clear()
        for name in self._available:
            if not term or term in name.lower():
                self.LstAvailable.Items.Add(name)

    def on_add(self, sender, args):
        added = None
        for item in list(self.LstAvailable.SelectedItems):
            if item not in self.LstSelected.Items:
                self.LstSelected.Items.Add(item)
                added = item
        if added is not None:
            self.LstSelected.SelectedItem = added
        self.on_sel_changed(None, None)
        self._refresh_preview()

    def on_remove(self, sender, args):
        idx = self.LstSelected.SelectedIndex
        for item in list(self.LstSelected.SelectedItems):
            self.LstSelected.Items.Remove(item)
        if self.LstSelected.Items.Count:
            self.LstSelected.SelectedIndex = min(idx, self.LstSelected.Items.Count - 1)
        self.on_sel_changed(None, None)
        self._refresh_preview()

    def _move(self, delta):
        idx = self.LstSelected.SelectedIndex
        if idx < 0:
            return
        new = idx + delta
        if new < 0 or new >= self.LstSelected.Items.Count:
            return
        item = self.LstSelected.Items[idx]
        self.LstSelected.Items.RemoveAt(idx)
        self.LstSelected.Items.Insert(new, item)
        self.LstSelected.SelectedIndex = new
        self.LstSelected.Focus()
        self.on_sel_changed(None, None)
        self._refresh_preview()

    def on_sel_changed(self, sender, args):
        idx = self.LstSelected.SelectedIndex
        count = self.LstSelected.Items.Count
        self.BtnParamUp.IsEnabled = idx > 0
        self.BtnParamDown.IsEnabled = 0 <= idx < count - 1
        self.BtnRemoveParam.IsEnabled = idx >= 0

    def on_apply(self, sender, args):
        rule = self.current_rule()
        if not rule["tokens"]:
            forms.alert("Add at least one parameter first.", title="Custom File Name")
            return
        self.result = rule
        self.DialogResult = True
        self.Close()

    def on_cancel(self, sender, args):
        self.result = None
        self.Close()

    # ---------------- XML ----------------
    def on_save_xml(self, sender, args):
        rule = self.current_rule()
        if not rule["tokens"]:
            forms.alert("Add at least one parameter before saving the rule.",
                        title="Custom File Name")
            return
        dlg = SaveFileDialog()
        dlg.Filter = self.XML_FILTER
        dlg.Title = "Save naming rule"
        dlg.FileName = "SheetExport_Naming.xml"
        dlg.DefaultExt = "xml"
        dlg.AddExtension = True
        try:                                   # default to the rules folder
            if not os.path.isdir(RULES_DIR):
                os.makedirs(RULES_DIR)
            dlg.InitialDirectory = RULES_DIR
        except Exception:
            if self._start_dir and os.path.isdir(self._start_dir):
                dlg.InitialDirectory = self._start_dir
        if dlg.ShowDialog() != DialogResult.OK:
            return
        try:
            write_rule_xml(dlg.FileName, rule)
            forms.alert("Naming rule saved:\n%s" % dlg.FileName,
                        title="Custom File Name")
        except Exception as ex:
            forms.alert("Could not save the XML:\n%s" % ex, title="Custom File Name")

    def on_load_xml(self, sender, args):
        dlg = OpenFileDialog()
        dlg.Filter = self.XML_FILTER
        dlg.Title = "Load naming rule"
        if os.path.isdir(RULES_DIR):
            dlg.InitialDirectory = RULES_DIR
        elif self._start_dir and os.path.isdir(self._start_dir):
            dlg.InitialDirectory = self._start_dir
        if dlg.ShowDialog() != DialogResult.OK:
            return
        try:
            rule = read_rule_xml(dlg.FileName, self._available)
        except Exception as ex:
            forms.alert("Could not read the XML:\n%s" % ex, title="Custom File Name")
            return
        if not rule["tokens"]:
            forms.alert(explain_empty_read(), title="Custom File Name")
            return                            # keep what is already set up
        if LAST_READ_NOTES:
            forms.alert("XML imported with notes:\n\n- " + "\n- ".join(LAST_READ_NOTES),
                        title="Custom File Name")
        self.LstSelected.Items.Clear()
        for token in rule["tokens"]:
            self.LstSelected.Items.Add(token)
            if token not in self._available:
                self._available.append(token)
                self.LstAvailable.Items.Add(token)
        self.CmbSeparator.Text = rule["separator"]
        self.TxtPrefix.Text = rule["prefix"]
        self.TxtSuffix.Text = rule["suffix"]
        self.ChkRemoveSpaces.IsChecked = rule["remove_spaces"]
        self.ChkUppercase.IsChecked = rule["upper"]
        self.ChkSanitize.IsChecked = rule["do_sanitize"]
        self.on_sel_changed(None, None)
        self._refresh_preview()


def write_rule_xml(path, rule):
    def esc(v):
        return (str(v).replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))
    lines = ['<?xml version="1.0" encoding="utf-8"?>',
             '<SheetExportNaming version="1">',
             '  <Separator>%s</Separator>' % esc(rule["separator"]),
             '  <Prefix>%s</Prefix>' % esc(rule["prefix"]),
             '  <Suffix>%s</Suffix>' % esc(rule["suffix"]),
             '  <RemoveSpaces>%s</RemoveSpaces>' % rule["remove_spaces"],
             '  <Uppercase>%s</Uppercase>' % rule["upper"],
             '  <Sanitize>%s</Sanitize>' % rule["do_sanitize"],
             '  <Parameters>']
    for i, token in enumerate(rule["tokens"]):
        lines.append('    <Parameter order="%d">%s</Parameter>' % (i, esc(token)))
    lines += ['  </Parameters>', '</SheetExportNaming>', '']
    with codecs.open(path, "w", "utf-8") as fh:
        fh.write("\n".join(lines))


# --------------------------------------------------------------------------- #
#  Universal naming-rule XML reader
#  Understands our own format AND rule files written by other software:
#  any tag / attribute spelling, namespaces, text or attribute values,
#  key/value "setting" elements, UTF-8 / UTF-16 / ANSI encodings.
# --------------------------------------------------------------------------- #

LAST_READ_NOTES = []          # filled by read_rule_xml (shown in the log)


def _nk(value):
    """Normalised key: lower-case letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", ("%s" % value).lower())


_ALIASES = {
    "separator": ["separator", "separatorchar", "separatorcharacter",
                  "separatortext", "delimiter", "delim", "sep", "joiner",
                  "connector", "divider", "seperator", "namesseparator",
                  "parameterseparator", "fieldseparator", "partseparator"],
    "prefix": ["prefix", "prefixtext", "starttext", "leadingtext",
               "namprefix", "nameprefix", "filenameprefix", "pre"],
    "suffix": ["suffix", "suffixtext", "endtext", "trailingtext", "postfix",
               "namesuffix", "filenamesuffix", "post"],
    "remove_spaces": ["removespaces", "removespace", "nospaces", "stripspaces",
                      "deletespaces", "removewhitespace", "removeblanks"],
    "upper": ["uppercase", "upper", "touppercase", "allcaps", "capitals",
              "capitalize", "capitalise", "forceuppercase", "uppercasenames"],
    "sanitize": ["sanitize", "sanitise", "sanitizename", "cleanname",
                 "removeinvalidcharacters", "removeillegalcharacters",
                 "replaceinvalidcharacters", "replaceillegalcharacters",
                 "invalidcharacters", "illegalcharacters", "safefilename"],
}

_SEP_WORDS = {"underscore": "_", "dash": "-", "hyphen": "-", "minus": "-",
              "space": " ", "blank": " ", "dot": ".", "period": ".",
              "fullstop": ".", "comma": ",", "plus": "+", "pipe": "|",
              "semicolon": ";", "none": "none", "nothing": "none",
              "empty": "none", "nosep": "none", "noseparator": "none"}

_GROUP_TAGS = set(["parameters", "parameterlist", "namingparameters",
                   "fields", "fieldlist", "tokens", "tokenlist",
                   "components", "namecomponents", "filenamecomponents",
                   "elements", "segments", "parts", "nameparts", "items",
                   "columns", "rule", "namerule", "namingrule",
                   "naming", "filenamerule", "fileNameformat".lower(),
                   "namingconvention", "format", "pattern", "sequence",
                   "order", "structure", "definition"])

_SETTING_TAGS = set(a for names in _ALIASES.values() for a in names)

_ITEM_TAGS = set(["parameter", "param", "parametername", "field", "fieldname",
                  "token", "component", "element", "segment", "part",
                  "namepart", "namecomponent", "item", "column", "entry",
                  "property", "namingparameter", "filenameparameter",
                  "variable", "variablename", "key"])

_NAME_KEYS = ["name", "displayname", "parametername", "paramname",
              "parameter", "param", "field", "fieldname", "value", "text",
              "label", "title", "caption", "key", "id", "source", "token",
              "variable", "property"]

_ORDER_KEYS = ["order", "index", "position", "pos", "sequence", "seq",
               "sortorder", "no", "number", "rank", "idx"]

# spellings used by other tools -> the token names this tool understands
_TOKEN_ALIASES = {
    "sheetnumber": "Sheet Number", "sheetno": "Sheet Number",
    "sheetnum": "Sheet Number", "number": "Sheet Number",
    "drawingnumber": "Sheet Number", "drawingno": "Sheet Number",
    "dwgno": "Sheet Number", "dwgnumber": "Sheet Number",
    "sheetid": "Sheet Number", "viewnumber": "Sheet Number",
    "sheetname": "Sheet Name", "name": "Sheet Name",
    "sheettitle": "Sheet Name", "drawingtitle": "Sheet Name",
    "drawingname": "Sheet Name", "title": "Sheet Name",
    "dwgname": "Sheet Name", "dwgtitle": "Sheet Name",
    "viewname": "View Name", "viewtitle": "View Name",
    "currentrevision": "Current Revision", "revision": "Current Revision",
    "revisionnumber": "Current Revision", "rev": "Current Revision",
    "revno": "Current Revision", "currentrevisionnumber": "Current Revision",
    "currentrevisiondate": "Current Revision Date",
    "revisiondate": "Current Revision Date", "revdate": "Current Revision Date",
    "currentrevisiondescription": "Current Revision Description",
    "revisiondescription": "Current Revision Description",
    "revdescription": "Current Revision Description",
    "viewtype": "View Type", "scale": "Scale", "viewscale": "Scale",
    "projectnumber": "Project Number", "projectno": "Project Number",
    "jobnumber": "Project Number", "jobno": "Project Number",
    "projectname": "Project Name", "jobname": "Project Name",
    "clientname": "Client Name", "client": "Client Name",
    "filename": "File Name (model)", "modelname": "File Name (model)",
    "modelfilename": "File Name (model)", "projectfile": "File Name (model)",
    "filenamemodel": "File Name (model)", "rvtname": "File Name (model)",
    "date": "Date (yyyy-mm-dd)", "currentdate": "Date (yyyy-mm-dd)",
    "dateyyyymmdd": "Date (yyyymmdd)", "datecompact": "Date (yyyymmdd)",
    "time": "Time (hhmm)", "currenttime": "Time (hhmm)",
    "sheetissuedate": "Sheet Issue Date", "issuedate": "Sheet Issue Date",
    "drawnby": "Drawn By", "checkedby": "Checked By",
    "designedby": "Designed By", "approvedby": "Approved By",
    "designer": "Designed By", "checker": "Checked By",
    "drawer": "Drawn By", "author": "Drawn By",
}


def _decode_xml_bytes(raw):
    """bytes -> text, whatever the encoding (BOM aware, ANSI fallback)."""
    if raw.startswith(codecs.BOM_UTF8):
        return raw[3:].decode("utf-8")
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        return raw.decode("utf-16")
    for enc in ("utf-8", "utf-16", "cp1252", "latin-1"):
        try:
            txt = raw.decode(enc)
            if enc == "utf-16" and "<" not in txt[:50]:
                continue
            return txt
        except Exception:
            continue
    return raw.decode("latin-1", "replace")


def _clean_xml_text(text):
    """Make slightly non-standard XML parseable: no declaration / DTD,
    namespaces and prefixes removed, stray '&' escaped, control chars out."""
    text = text.lstrip(u"\ufeff \t\r\n")
    text = re.sub(r"^<\?xml[^>]*\?>", "", text)
    text = re.sub(r"<!DOCTYPE[^>\[]*(\[[^\]]*\])?[^>]*>", "", text)
    text = re.sub(r"\sxmlns(:[\w.\-]+)?\s*=\s*(\"[^\"]*\"|'[^']*')", "", text)
    text = re.sub(r"<(/?)[\w.\-]+:([\w.\-]+)", r"<\1\2", text)
    text = re.sub(r"(\s)[\w.\-]+:([\w.\-]+)\s*=", r"\1\2=", text)
    text = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#[xX][0-9a-fA-F]+);)", "&amp;", text)
    text = re.sub(u"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    return text


def _parse_xml_any(path):
    import xml.etree.ElementTree as ET
    with open(path, "rb") as fh:
        raw = fh.read()
    text = _clean_xml_text(_decode_xml_bytes(raw))
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except Exception:
        # several top-level elements / text around the document: wrap it
        root = ET.fromstring((u"<root>" + text + u"</root>").encode("utf-8"))
    for el in root.iter():                                       # drop xmlns
        if isinstance(el.tag, str) or hasattr(el.tag, "split"):
            try:
                el.tag = el.tag.split("}", 1)[-1]
            except Exception:
                pass
        if el.attrib:
            for k in list(el.attrib.keys()):
                if "}" in k:
                    el.attrib[k.split("}", 1)[-1]] = el.attrib.pop(k)
    return root


def _text_to_root(path):
    """Not XML at all (or broken beyond repair): every line / attribute
    value / tag text becomes a pseudo element so the pattern and scan
    strategies still work."""
    import xml.etree.ElementTree as ET
    with open(path, "rb") as fh:
        text = _decode_xml_bytes(fh.read())
    root = ET.Element("root")
    for m in re.finditer(r"=\s*\"([^\"]*)\"|=\s*'([^']*)'", text):
        v = (m.group(1) or m.group(2) or "").strip()
        if v:
            ET.SubElement(root, "line").text = v
    for line in re.split(r"[\r\n]+", re.sub(r"<[^>]+>", "\n", text)):
        line = line.strip()
        if line:
            ET.SubElement(root, "line").text = line
    return root


def _truthy(v):
    return ("%s" % v).strip().lower() in ("true", "1", "yes", "y", "on",
                                           "checked", "enabled", "-1")


def _falsy(v):
    return ("%s" % v).strip().lower() in ("false", "0", "no", "n", "off",
                                           "unchecked", "disabled", "hidden")


_ENABLE_KEYS = set(["enabled", "include", "included", "active", "selected",
                    "use", "used", "checked", "visible", "isenabled",
                    "isselected", "isactive", "isincluded", "isused"])


def _item_enabled(el):
    """False when the entry is switched off in the other tool's file."""
    for k, v in el.attrib.items():
        if _nk(k) in _ENABLE_KEYS and _falsy(v):
            return False
    for ch in el:
        if _nk(ch.tag) in _ENABLE_KEYS and ch.text and _falsy(ch.text):
            return False
    return True


def _tag_stem(tag):
    """Normalised tag without trailing digits (Parameter1 -> parameter)."""
    return re.sub(r"\d+$", "", _nk(tag))


def _collect_settings(root, item_els=None):
    """normalised-name -> raw value, from tags, attributes and key/value
    elements, anywhere in the document (first one wins)."""
    kv = {}
    item_ids = set(id(e) for e in (item_els or []))
    parents = {}
    for p_ in root.iter():
        for c_ in p_:
            parents[id(c_)] = p_

    def put(k, v):
        k = _nk(k)
        if k and v is not None and k not in kv:
            kv[k] = v

    for el in root.iter():
        tag = el.tag
        children = list(el)
        txt = el.text if el.text is not None else None
        parent = parents.get(id(el))
        # prefix / suffix / separator written on the parameter ENTRIES
        # themselves are per-item settings, not global ones
        in_item = parent is not None and id(parent) in item_ids
        if in_item and _nk(tag) in _SETTING_TAGS:
            continue
        if not children and txt is not None:
            put(tag, txt if txt.strip() or txt != "" else "")
        elif not children and el.get("value") is not None and not el.get("name"):
            put(tag, el.get("value"))
        # attributes on any element (e.g. <Naming separator="_" prefix="X">)
        for ak, av in el.attrib.items():
            if _nk(ak) in ("name", "key", "id", "property", "setting",
                           "type", "order", "index"):
                continue
            if id(el) in item_ids and _nk(ak) in _SETTING_TAGS:
                continue
            put(ak, av)
        # <Setting name="Separator" value="_"/>  /  <Option key="x">y</Option>
        label = None
        for lk in ("name", "key", "id", "property", "setting"):
            if el.get(lk) is not None:
                label = el.get(lk)
                break
        if label is not None:
            val = None
            for vk in ("value", "val", "text", "content", "default"):
                if el.get(vk) is not None:
                    val = el.get(vk)
                    break
            if val is None and not children and el.text is not None:
                val = el.text
            put(label, val)
    return kv


def _pick(kv, key):
    for alias in _ALIASES[key]:
        if alias in kv:
            return kv[alias]
    return None


def _item_value(el):
    """Parameter name carried by an element (text, attribute or child)."""
    kids = dict((_nk(k.tag), k) for k in el)
    for nm in _NAME_KEYS:
        if nm in kids and kids[nm].text and kids[nm].text.strip():
            return kids[nm].text.strip()
    if el.text and el.text.strip() and not list(el):
        return el.text.strip()
    attr = dict((_nk(k), v) for k, v in el.attrib.items())
    for nm in _NAME_KEYS:
        if nm in attr and attr[nm] and attr[nm].strip():
            return attr[nm].strip()
    return None


def _item_order(el, fallback):
    attr = dict((_nk(k), v) for k, v in el.attrib.items())
    for nm in _ORDER_KEYS:
        if nm in attr:
            try:
                return float(attr[nm])
            except Exception:
                pass
    for k in el:
        if _nk(k.tag) in _ORDER_KEYS and k.text:
            try:
                return float(k.text.strip())
            except Exception:
                pass
    m = re.search(r"(\d+)$", ("%s" % el.tag))          # <Parameter3> ...
    if m:
        return float(m.group(1))
    return fallback


def _resolve_token(raw, known_map):
    """Map a token spelled by another tool onto a name we can evaluate."""
    exact = set(known_map.values()) | set(BUILTIN_TOKENS)
    if raw in exact:                           # exact spelling wins (the two
        return raw, True                       # Date formats share a key)

    def alias_target(key):
        target = _TOKEN_ALIASES[key]
        return target if target in exact else known_map.get(_nk(target), target)

    k = _nk(raw)
    if k in known_map:
        return known_map[k], True
    if k in _TOKEN_ALIASES:
        return alias_target(k), True
    # "Sheet_Number", "[SheetNumber]", "{Sheet Number}", "$Sheet Number$"
    k2 = _nk(re.sub(r"[\[\]\{\}\$%<>#@]", "", raw))
    if k2 in known_map:
        return known_map[k2], True
    if k2 in _TOKEN_ALIASES:
        return alias_target(k2), True
    return raw, False


def _group_items(root):
    """[(order, index, value, element)] of the parameter entries, in order,
    from whatever structure holds them (switched-off entries skipped)."""
    best = []
    for el in root.iter():
        if _nk(el.tag) in _GROUP_TAGS or _tag_stem(el.tag) in _GROUP_TAGS:
            vals = []
            for i, ch in enumerate(list(el)):
                ck = _nk(ch.tag)
                if ck in _SETTING_TAGS or ck in _GROUP_TAGS:
                    continue            # a setting, not a parameter entry
                if not _item_enabled(ch):
                    continue
                v = _item_value(ch)
                if v:
                    vals.append((_item_order(ch, i), i, v, ch))
            if len(vals) > len(best):
                best = vals
    if not best:
        for i, el in enumerate(root.iter()):
            if _nk(el.tag) in _ITEM_TAGS or _tag_stem(el.tag) in _ITEM_TAGS:
                if not _item_enabled(el):
                    continue
                v = _item_value(el)
                if v:
                    best.append((_item_order(el, i), i, v, el))
    best.sort(key=lambda t: (t[0], t[1]))
    return best


def _tokens_from_tree(root):
    return [v for _, _, v, _ in _group_items(root)]


def _tokens_by_scanning(root, known_map):
    """Last resort: every text / attribute value that IS a known parameter."""
    out = []
    for el in root.iter():
        cand = []
        if el.text and el.text.strip() and not list(el):
            cand.append(el.text.strip())
        cand.extend(v.strip() for v in el.attrib.values() if v and v.strip())
        for c in cand:
            name, ok = _resolve_token(c, known_map)
            if ok:
                out.append(name)
    return out


_PLACEHOLDER_RE = re.compile(
    r"\{([^{}]+)\}|\[([^\[\]]+)\]|<([^<>]+)>|%([^%]+)%|\$([^$]+)\$")


def _compile_token_patterns(known_map):
    """Regexes for every parameter spelling we know, longest first."""
    pats = []
    for k, name in known_map.items():
        words = re.findall(r"[A-Za-z0-9]+", name)
        if words:
            pats.append((r"[ _\-\.]?".join(re.escape(w) for w in words), name))
    for k, target in _TOKEN_ALIASES.items():
        pats.append((re.escape(k), known_map.get(_nk(target), target)))
    pats.sort(key=lambda p: -len(p[0]))
    return [(re.compile(p, re.I), n) for p, n in pats]


def _parse_sequence(text, patterns):
    """'Sheet Number-Sheet Name' / 'SheetNumber_SheetName' -> tokens + seps.
    The whole text must be known parameters joined by separators."""
    pos = 0
    n = len(text)
    toks, seps = [], []
    while pos < n:
        hit = None
        for rx, name in patterns:
            m = rx.match(text, pos)
            if m and m.end() > pos and not (m.end() < n and text[m.end()].isalnum()):
                hit = (m.end(), name)
                break
        if hit is None:
            return None
        toks.append(hit[1])
        pos = hit[0]
        s = pos
        while pos < n and not text[pos].isalnum():
            pos += 1
        if pos < n:
            if pos - s > 5 or pos == s:
                return None
            seps.append(text[s:pos])
    return toks, seps


_PH_PREFIXES = set(["param", "parameter", "par", "p", "prop", "property",
                    "field", "fld", "token", "tok", "var", "variable", "sheet",
                    "sheetparam", "sheetparameter", "view", "viewparam",
                    "instance", "inst", "project", "proj", "projectinfo", "pi",
                    "type", "lookup", "get", "value", "val", "name", "col",
                    "column", "key", "attr", "attribute"])


def _clean_placeholder(inner, known_map):
    """{Param:Sheet Number} -> Sheet Number ; {Date:yyyyMMdd} -> Date."""
    t = inner.strip()
    if ":" in t:
        left, right = [s.strip() for s in t.split(":", 1)]
        if right and _nk(left) in _PH_PREFIXES:
            return right                       # prefix word, name after it
        if left and _resolve_token(left, known_map)[1]:
            return left                        # name, then a format after it
        if right:
            return right
    return t


def _parse_template(text, known_map, patterns):
    """A naming PATTERN written as one string, e.g. '{Sheet Number}-{Sheet
    Name}', '[SheetNumber]_[SheetName]', '%Sheet Number% - %Sheet Name%' or
    plain 'Sheet Number-Sheet Name'. Returns dict or None."""
    ms = list(_PLACEHOLDER_RE.finditer(text))
    if ms:
        toks, seps = [], []
        resolved = 0
        for i, m in enumerate(ms):
            inner = [g for g in m.groups() if g is not None][0].strip()
            inner = _clean_placeholder(inner, known_map)
            name, ok = _resolve_token(inner, known_map)
            resolved += 1 if ok else 0
            toks.append(name)
            if i > 0:
                seps.append(text[ms[i - 1].end():m.start()])
        if len(ms) >= 2 or resolved >= 1:      # several placeholders = a real pattern
            return dict(tokens=toks, seps=seps, prefix=text[:ms[0].start()],
                        suffix=text[ms[-1].end():], real_seps=True)
        return None
    seq = _parse_sequence(text, patterns)
    if seq and len(seq[0]) >= 2:
        toks, seps = seq
        lst = all(s.strip() in (";", ",", "|") for s in seps)
        return dict(tokens=toks, seps=[] if lst else seps, prefix="", suffix="",
                    real_seps=not lst)
    return None


def _template_from_tree(root, known_map, patterns):
    best = None
    for el in root.iter():
        vals = []
        if el.text and el.text.strip() and not list(el):
            vals.append(el.text.strip())
        vals.extend(v.strip() for v in el.attrib.values() if v and v.strip())
        for v in vals:
            t = _parse_template(v, known_map, patterns)
            if t and (best is None or len(t["tokens"]) > len(best["tokens"])):
                best = t
    return best


def _tokens_from_tagnames(root, known_map):
    """Tags that ARE the parameter: <SheetNumber/> <SheetName/> ..."""
    out = []
    for i, el in enumerate(root.iter()):
        k = _nk(el.tag)
        stem = _tag_stem(el.tag)
        if k in _SETTING_TAGS or k in _GROUP_TAGS or stem in _GROUP_TAGS:
            continue
        for cand in (k, stem):
            hit = None
            if cand in known_map:
                hit = known_map[cand]
            elif cand in _TOKEN_ALIASES and len(cand) >= 6:
                hit = known_map.get(_nk(_TOKEN_ALIASES[cand]), _TOKEN_ALIASES[cand])
            if hit:
                if _item_enabled(el):
                    out.append((_item_order(el, i), i, hit))
                break
    out.sort(key=lambda t: (t[0], t[1]))
    return [v for _, _, v in out]


def _item_setting(el, key):
    """A per-entry setting (separator / suffix ...) written on the entry."""
    for alias in _ALIASES[key]:
        for ak, av in el.attrib.items():
            if _nk(ak) == alias and av is not None:
                return av
        for ch in el:
            if _nk(ch.tag) == alias and ch.text is not None:
                return ch.text
    return None


def _decode_separator(sep):
    """Separator as written by other tools -> the real character(s).

    Handles words (Hyphen, Underscore...), character codes (45 -> '-',
    0x2D, U+002D, &#45;) and plain characters."""
    raw = sep
    t = sep.strip()
    if not t:
        return " "
    word = _nk(t)
    if len(t) > 1 and word in _SEP_WORDS:
        return _SEP_WORDS[word]
    m = re.match(r"^(?:&#x([0-9a-f]+);?|&#(\d+);?|u\+([0-9a-f]{4,6})|"
                 r"0x([0-9a-f]{1,4})|\\x([0-9a-f]{2})|\\u([0-9a-f]{4}))$",
                 t, re.I)
    if m:
        hexv = m.group(1) or m.group(3) or m.group(4) or m.group(5) or m.group(6)
        try:
            code = int(hexv, 16) if hexv else int(m.group(2))
            if 32 <= code <= 0x10FFFF:
                return unichr(code) if sys.version_info[0] < 3 else chr(code)
        except Exception:
            pass
    if len(t) >= 2 and t.isdigit():              # decimal char code, e.g. 45
        try:
            code = int(t)
            if 32 <= code <= 255:
                return unichr(code) if sys.version_info[0] < 3 else chr(code)
        except Exception:
            pass
    return raw


LAST_READ_VALUES = []         # distinct strings seen (shown when nothing matched)


def read_rule_xml(path, known=None):
    """Read a naming rule from ANY reasonable XML layout.

    Strategies, best first: parameter entries (text / attributes / child
    tags / numbered tags / switched-off entries skipped) -> a naming
    PATTERN string ({Sheet Number}-{Sheet Name}, [..], %..%, plain) ->
    tags that are parameters -> any known parameter name found in the
    file. Not well-formed XML is read as plain text.

    Returns the usual rule dict. Anything unusual that was guessed or could
    not be matched is described in LAST_READ_NOTES."""
    del LAST_READ_NOTES[:]
    del LAST_READ_VALUES[:]

    known_list = list(known) if known else []
    for t in BUILTIN_TOKENS:
        if t not in known_list:
            known_list.append(t)
    known_map = dict((_nk(k), k) for k in known_list)
    patterns = _compile_token_patterns(known_map)

    try:
        root = _parse_xml_any(path)
    except Exception as ex:
        LAST_READ_NOTES.append("not well-formed XML (%s) - read as plain text" % ex)
        root = _text_to_root(path)

    seen = []
    for el in root.iter():
        for v in [el.text] + list(el.attrib.values()):
            if v and v.strip() and v.strip() not in seen and len(v.strip()) < 80:
                seen.append(v.strip())
    LAST_READ_VALUES.extend(seen[:20])

    items = _group_items(root)
    item_els = [t[3] for t in items]
    kv = _collect_settings(root, item_els)

    raw_tokens = [t[2] for t in items]
    tokens, unmatched = [], []
    for raw in raw_tokens:
        name, ok = _resolve_token(raw, known_map)
        tokens.append(name)
        if not ok:
            unmatched.append(raw)

    tpl = None
    if raw_tokens and len(unmatched) < len(raw_tokens):
        pass                                   # structured list is usable
    else:
        # structured list missing or nothing in it is recognisable: try the
        # other layouts and keep whichever finds recognisable parameters
        alt = None
        tpl = _template_from_tree(root, known_map, patterns)
        if tpl:
            alt = list(tpl["tokens"])
            LAST_READ_NOTES.append("naming pattern text found - parameters and "
                                   "separator taken from it")
        else:
            names = _tokens_from_tagnames(root, known_map)
            if names:
                alt = names
                LAST_READ_NOTES.append("parameters taken from the tag names")
            else:
                scanned = _tokens_by_scanning(root, known_map)
                if scanned:
                    alt = []
                    for s_ in scanned:
                        if s_ not in alt:
                            alt.append(s_)
                    LAST_READ_NOTES.append("no parameter list found - picked up "
                                           "%d known parameter name(s) from the "
                                           "file" % len(alt))
        if alt:
            tokens, unmatched = alt, []
    if not tokens:
        LAST_READ_NOTES.append("no naming parameters found in this XML")
    if unmatched:
        LAST_READ_NOTES.append("not a known parameter (kept as-is): %s"
                               % ", ".join(unmatched))

    # ---- separator: explicit setting > pattern text > per-entry > preset
    sep = _pick(kv, "separator")
    if sep is not None:
        sep = "none" if sep == "" else _decode_separator(sep)
    elif tpl and tpl.get("real_seps") and tpl["seps"]:
        counts = {}
        for s_ in tpl["seps"]:
            counts[s_] = counts.get(s_, 0) + 1
        sep = sorted(counts.items(), key=lambda kv_: -kv_[1])[0][0]
        sep = "none" if sep == "" else sep
    else:
        per = []
        for el in item_els[:-1]:
            v = _item_setting(el, "separator")
            if v is None:
                v = _item_setting(el, "suffix")
            if v is not None and v != "":
                per.append(_decode_separator(v))
        if per:
            counts = {}
            for s_ in per:
                counts[s_] = counts.get(s_, 0) + 1
            sep = sorted(counts.items(), key=lambda kv_: -kv_[1])[0][0]
    if sep is None:
        sep = DEFAULT_SEPARATOR

    def flag(key, default=False):
        v = _pick(kv, key)
        return default if v is None else _truthy(v)

    prefix = _pick(kv, "prefix")
    suffix = _pick(kv, "suffix")
    if not prefix and tpl and tpl.get("prefix"):
        prefix = tpl["prefix"]
    if not suffix and tpl and tpl.get("suffix"):
        suffix = tpl["suffix"]
    return dict(tokens=tokens,
                separator=sep,
                prefix=prefix or "",
                suffix=suffix or "",
                remove_spaces=flag("remove_spaces"),
                upper=flag("upper"),
                do_sanitize=flag("sanitize", True))


def explain_empty_read():
    """Text for the dialog shown when an XML gave no parameters."""
    msg = "No naming parameters could be found in this file."
    if LAST_READ_NOTES:
        msg += "\n\n- " + "\n- ".join(LAST_READ_NOTES)
    if LAST_READ_VALUES:
        msg += ("\n\nValues found in the file:\n  " +
                "\n  ".join(LAST_READ_VALUES[:12]) +
                "\n\nIf the parameter names are in there, send me the file and "
                "I will add its layout.")
    return msg


# --------------------------------------------------------------------------- #
#  Main window
# --------------------------------------------------------------------------- #

class SheetExportWindow(forms.WPFWindow):

    def __init__(self):
        forms.WPFWindow.__init__(self, XAML_FILE)

        self._all_items = []
        self._sheet_cache = None
        self._view_cache = None
        self._cancel = False
        self._busy = False
        self._profiles = {}
        self._rule = dict(DEFAULT_RULE)
        self._rule["tokens"] = list(DEFAULT_RULE["tokens"])
        self._param_cache = None
        self._loading_profiles = False
        self._syncing = False
        self._checkbox_click = False

        self.TxtVersion.Text = "  v1.0  |  Revit %s" % REVIT_VERSION
        try:
            self.TxtDocName.Text = os.path.basename(doc.PathName) or doc.Title
        except Exception:
            self.TxtDocName.Text = doc.Title

        SELECTION_CALLBACK[0] = self._update_status

        self._wire_events()
        self._load_defaults()
        self._load_items(force=True)
        self._load_group_params()
        self._load_profiles()

    # ------------------------------------------------------------------ #
    #  Wiring
    # ------------------------------------------------------------------ #
    def _wire_events(self):
        self.RbSheets.Checked += self.on_mode_changed
        self.RbViews.Checked += self.on_mode_changed
        self.TxtSearch.TextChanged += self.on_search
        self.ChkOnlyActive.Checked += self.on_search
        self.ChkOnlyActive.Unchecked += self.on_search
        self.CmbVSSet.SelectionChanged += self.on_vsset_changed
        self.BtnSaveVSSet.Click += self.on_save_vsset
        self.ChkGroupSeries.Checked += self.on_group_toggled
        self.ChkGroupSeries.Unchecked += self.on_group_toggled
        self.CmbGroupParam.SelectionChanged += self.on_group_toggled
        self.GridItems.AddHandler(CheckBox.ClickEvent,
                                   RoutedEventHandler(self.on_group_checkbox_click))

        self.BtnSelAll.Click += lambda s, e: self._set_all(True)
        self.BtnSelNone.Click += lambda s, e: self._set_all(False)
        self.BtnSelInvert.Click += self.on_invert
        self.BtnResetNames.Click += self.on_reset_names
        self.BtnNaming.Click += self.on_open_naming
        self.BtnReload.Click += lambda s, e: (self._load_items(force=True),
                                              self._load_group_params())

        self.BtnNext1.Click += lambda s, e: self._goto(1)
        self.BtnBack2.Click += lambda s, e: self._goto(0)
        self.BtnNext2.Click += lambda s, e: self._goto(2)
        self.BtnBack3.Click += lambda s, e: self._goto(1)


        self.BtnBrowse.Click += self.on_browse
        self.BtnOpenFolder.Click += self.on_open_folder
        self.BtnCreate.Click += self.on_create
        self.BtnCancelExport.Click += self.on_cancel

        self.BtnProfileSave.Click += self.on_profile_save
        self.BtnProfileBrowse.Click += self.on_profile_browse
        self.BtnProfileFolder.Click += self.on_profile_folder
        self.BtnProfileDelete.Click += self.on_profile_delete
        self.CmbProfile.SelectionChanged += self.on_profile_changed

        # shift/ctrl row selection drives the tick boxes
        self.GridItems.SelectionChanged += self.on_grid_selection_changed
        self.GridItems.PreviewKeyDown += self.on_grid_key
        self.GridItems.PreviewMouseLeftButtonDown += self.on_grid_mouse_down

        # header "select all" checkbox lives in a column header template
        self.Loaded += self.on_loaded

    def on_loaded(self, sender, args):
        try:
            hdr = self.GridItems.Columns[0].Header
            hdr.Checked += lambda s, e: self._set_all(True)
            hdr.Unchecked += lambda s, e: self._set_all(False)
        except Exception:
            pass

    def _goto(self, index):
        self.Tabs.SelectedIndex = index

    # ------------------------------------------------------------------ #
    #  Data loading
    # ------------------------------------------------------------------ #
    def _load_items(self, force=False):
        sheets_mode = bool(self.RbSheets.IsChecked)

        if sheets_mode:
            if self._sheet_cache is None or force:
                build_titleblock_map()
                collected = FilteredElementCollector(doc) \
                    .OfClass(ViewSheet).WhereElementIsNotElementType().ToElements()
                rows = [ExportItem(s, True) for s in collected
                        if not s.IsTemplate and s.CanBePrinted]
                rows.sort(key=lambda r: self._natural(r.Number))
                self._sheet_cache = rows
            self._all_items = self._sheet_cache
        else:
            if self._view_cache is None or force:
                skip = (ViewType.DrawingSheet, ViewType.ProjectBrowser,
                        ViewType.SystemBrowser, ViewType.Internal, ViewType.Undefined)
                collected = FilteredElementCollector(doc) \
                    .OfClass(View).WhereElementIsNotElementType().ToElements()
                rows = [ExportItem(v, False) for v in collected
                        if not v.IsTemplate and v.ViewType not in skip and v.CanBePrinted]
                rows.sort(key=lambda r: (r.ViewTypeName, self._natural(r.Name)))
                self._view_cache = rows
            self._all_items = self._view_cache

        self._configure_columns(sheets_mode)
        self._refresh_filter()
        self._load_vssets()
        self._load_naming_params()
        self._update_status()

    @staticmethod
    def _natural(text):
        return [int(t) if t.isdigit() else t.lower()
                for t in re.split(r"(\d+)", text or "")]

    def _configure_columns(self, sheets_mode):
        cols = self.GridItems.Columns
        cols[1].Header = "Sheet Number" if sheets_mode else "View Type"
        cols[2].Header = "Sheet Name" if sheets_mode else "View Name"
        cols[3].Visibility = Visibility.Visible if sheets_mode else Visibility.Collapsed
        cols[4].Visibility = Visibility.Visible if sheets_mode else Visibility.Collapsed
        # a Binding becomes sealed once used, so always assign a fresh one
        cols[1].Binding = Binding("Number" if sheets_mode else "ViewTypeName")

    def _refresh_filter(self):
        term = (self.TxtSearch.Text or "").strip().lower()
        only_active = bool(self.ChkOnlyActive.IsChecked)
        active_id = None
        if only_active:
            try:
                active_id = eid_value(uidoc.ActiveView.Id)
            except Exception:
                active_id = None

        rows = self._all_items
        if term:
            rows = [r for r in rows if r.matches(term)]
        if active_id is not None:
            rows = [r for r in rows if r.IdValue == active_id or r.IsSelected]

        collection = ObservableCollection[object]()
        for r in rows:
            collection.Add(r)

        # swapping ItemsSource clears SelectedItems and raises SelectionChanged;
        # suppress the handler so existing ticks survive a search/filter
        self._syncing = True
        try:
            self.GridItems.ItemsSource = collection
        finally:
            self._syncing = False
        self._checkbox_click = False
        self._visible_rows = rows
        self._apply_grouping()

    def _load_group_params(self):
        """Populate the Selection-tab grouping parameter combo from whatever
        parameters are actually present on the selected sheets/views."""
        try:
            names = collect_parameters(self._all_items)
        except Exception:
            names = []
        prev = self.CmbGroupParam.SelectedItem
        self._loading_group_params = True
        try:
            self.CmbGroupParam.Items.Clear()
            for n in names:
                self.CmbGroupParam.Items.Add(n)
            if prev and prev in names:
                self.CmbGroupParam.SelectedItem = prev
            elif names:
                self.CmbGroupParam.SelectedItem = (
                    "Series Range" if "Series Range" in names else names[0])
        finally:
            self._loading_group_params = False

    def on_group_toggled(self, sender, args):
        if getattr(self, "_loading_group_params", False):
            return
        self._apply_grouping()

    def _apply_grouping(self):
        """Group the Selection-tab grid by whichever parameter is chosen in
        CmbGroupParam, with header rows showing the group name and count -
        same mechanism the Project Browser uses, just parameter-driven
        instead of hardcoded to 'Series Range'."""
        collection = self.GridItems.ItemsSource
        if collection is None:
            return
        view = CollectionViewSource.GetDefaultView(collection)
        if view is None:
            return
        view.GroupDescriptions.Clear()

        enabled = bool(self.ChkGroupSeries.IsChecked)
        token = self.CmbGroupParam.SelectedItem
        if not enabled or not token:
            return

        token = str(token)
        for row in self._visible_rows:
            if row.IsSheet:
                try:
                    row.GroupKey = param_value(row, token) or "Unassigned"
                except Exception:
                    row.GroupKey = "Unassigned"
            else:
                row.GroupKey = "Unassigned"
        view.GroupDescriptions.Add(PropertyGroupDescription("GroupKey"))

    def on_group_checkbox_click(self, sender, args):
        """The 'select every sheet in this series' tick box in each group
        header - bubbles up from the DataTemplate, so it's handled here at
        the DataGrid level rather than wired individually per group."""
        try:
            box = args.OriginalSource
            if not isinstance(box, CheckBox) or box.Name != "ChkSeriesAll":
                return
            group = box.Tag
            items = getattr(group, "Items", None)
            if items is None:
                return
            select = bool(box.IsChecked)
            for row in items:
                row.IsSelected = select
        except Exception:
            pass

    def _load_vssets(self):
        self.CmbVSSet.Items.Clear()
        self.CmbVSSet.Items.Add("<All>")
        try:
            sets = FilteredElementCollector(doc).OfClass(ViewSheetSet).ToElements()
            for s in sorted(sets, key=lambda x: x.Name):
                self.CmbVSSet.Items.Add(s.Name)
        except Exception:
            pass
        self.CmbVSSet.SelectedIndex = 0

    def _load_naming_params(self):
        # fill the Custom File Name column straight away so the grid is never
        # blank - the user can still overtype any individual cell
        self._fill_names(only_empty=True)
        self._update_rule_summary()

    def _available_params(self):
        if self._param_cache is None:
            self._param_cache = collect_parameters(self._all_items)
        return self._param_cache

    def _naming_config(self):
        cfg = dict(self._rule)
        cfg["tokens"] = list(self._rule.get("tokens", []))
        return cfg

    def _update_rule_summary(self):
        # Rule summary display intentionally disabled (was overlapping the
        # "Show only active Sheets/Views" checkbox in the footer). Keeping
        # this method (and all its call sites) as a no-op so the rest of
        # the naming-rule workflow/logic is untouched.
        self.TxtRuleSummary.Text = ""

    # ------------------------------------------------------------------ #
    #  Custom File Name dialog
    # ------------------------------------------------------------------ #
    def on_open_naming(self, sender, args):
        sample = None
        chosen = self._checked_items()
        if chosen:
            sample = chosen[0]
        elif self._all_items:
            sample = self._all_items[0]

        dlg = NamingWindow(self._available_params(), self._naming_config(),
                           sample, self.TxtFolder.Text)
        try:
            dlg.Owner = self
        except Exception:
            pass
        dlg.ShowDialog()

        if dlg.result is None:
            return                       # cancelled - leave everything as it was
        self._rule = dlg.result
        self._profiles = self._rule_files()
        self._refresh_profile_combo()
        self._update_rule_summary()
        self._fill_names(only_empty=False)
        self.GridItems.Items.Refresh()
        self._update_status()

    def on_reset_names(self, sender, args):
        self._fill_names(only_empty=False)
        self.GridItems.Items.Refresh()

    def _fill_names(self, only_empty=True):
        """Write the current naming rule into the Custom File Name column."""
        if not self._all_items:
            return
        cfg = self._naming_config()
        if not cfg["tokens"]:
            return
        for item in self._all_items:
            if only_empty and item.CustomFileName:
                continue          # never clobber a manual edit
            item.CustomFileName = build_name(item, **cfg)

    # ------------------------------------------------------------------ #
    #  Selection tab handlers
    # ------------------------------------------------------------------ #
    def on_mode_changed(self, sender, args):
        if not self.IsLoaded:
            return
        self._load_items()

    def on_search(self, sender, args):
        if not self.IsLoaded:
            return
        self._refresh_filter()

    def on_vsset_changed(self, sender, args):
        if not self.IsLoaded or self.CmbVSSet.SelectedIndex <= 0:
            return
        name = self.CmbVSSet.SelectedItem
        try:
            target = None
            for s in FilteredElementCollector(doc).OfClass(ViewSheetSet).ToElements():
                if s.Name == name:
                    target = s
                    break
            if not target:
                return
            ids = set(eid_value(v.Id) for v in target.Views)
            SELECTION_CALLBACK[0] = None
            self._syncing = True
            try:
                for item in self._all_items:
                    item.IsSelected = item.IdValue in ids
                self.GridItems.UnselectAll()
            finally:
                self._syncing = False
                SELECTION_CALLBACK[0] = self._update_status
                self._update_status()
        except Exception as ex:
            logger.debug("V/S set filter failed: %s", ex)

    def on_save_vsset(self, sender, args):
        chosen = self._checked_items()
        if not chosen:
            forms.alert("Select at least one sheet or view first.", title="Sheet Export")
            return
        name = forms.ask_for_string(default="Sheet Export Set",
                                    prompt="Name for the new View/Sheet Set:",
                                    title="Save V/S Set")
        if not name:
            return
        try:
            with revit.Transaction("Save View/Sheet Set"):
                vs = ViewSet()
                for item in chosen:
                    vs.Insert(item.Element)
                pm = doc.PrintManager
                pm.PrintRange = DB.PrintRange.Select
                vss = pm.ViewSheetSetting
                vss.CurrentViewSheetSet.Views = vs
                vss.SaveAs(name)
            self._load_vssets()
            forms.alert("Saved View/Sheet Set '%s'." % name, title="Sheet Export")
        except Exception as ex:
            forms.alert("Could not save the set:\n%s" % ex, title="Sheet Export")

    def on_grid_mouse_down(self, sender, args):
        """Detect clicks that land on a tick box.

        Clicking a checkbox also moves the row highlight; without this the
        selection handler would immediately re-tick a box the user just cleared.
        """
        self._checkbox_click = False
        try:
            src = args.OriginalSource
            while src is not None:
                if isinstance(src, CheckBox):
                    self._checkbox_click = True
                    return
                src = VisualTreeHelper.GetParent(src)
        except Exception:
            self._checkbox_click = False

    def on_grid_selection_changed(self, sender, args):
        """Highlighting rows ticks them - ticks ACCUMULATE.

        Rows that leave the highlight are deliberately left ticked: selecting
        A1-A5, then A9-A12, must end up with all nine ticked. Unticking is done
        with the tick box itself, Space, or the Clear button.
        """
        if self._syncing:
            return
        if getattr(self, "_checkbox_click", False):
            # the user clicked the tick box itself - leave its value alone
            self._checkbox_click = False
            self._update_status()
            return
        self._syncing = True
        SELECTION_CALLBACK[0] = None
        try:
            for row in args.AddedItems:
                if isinstance(row, ExportItem):
                    row.IsSelected = True
        finally:
            SELECTION_CALLBACK[0] = self._update_status
            self._syncing = False
        self._update_status()

    def on_grid_key(self, sender, args):
        """Space toggles the ticks of every highlighted row."""
        if args.Key != Key.Space:
            return
        rows = [r for r in self.GridItems.SelectedItems
                if isinstance(r, ExportItem)]
        if not rows:
            return
        target = not all(r.IsSelected for r in rows)
        self._syncing = True
        SELECTION_CALLBACK[0] = None
        try:
            for row in rows:
                row.IsSelected = target
        finally:
            SELECTION_CALLBACK[0] = self._update_status
            self._syncing = False
        self._checkbox_click = False
        self._update_status()
        args.Handled = True

    def _set_all(self, state):
        SELECTION_CALLBACK[0] = None          # suppress per-row recount
        self._syncing = True
        try:
            for row in getattr(self, "_visible_rows", self._all_items):
                row.IsSelected = state
            # drop the blue highlight, otherwise re-selecting the same range
            # raises no SelectionChanged and looks like nothing happened
            self.GridItems.UnselectAll()
        finally:
            self._syncing = False
            SELECTION_CALLBACK[0] = self._update_status
        self._update_status()

    def on_invert(self, sender, args):
        SELECTION_CALLBACK[0] = None
        self._syncing = True
        try:
            for row in getattr(self, "_visible_rows", self._all_items):
                row.IsSelected = not row.IsSelected
            self.GridItems.UnselectAll()
        finally:
            self._syncing = False
            SELECTION_CALLBACK[0] = self._update_status
        self._update_status()

    def _checked_items(self):
        return [i for i in self._all_items if i.IsSelected]

    def _update_status(self):
        chosen = self._checked_items()
        sheets = sum(1 for i in chosen if i.IsSheet)
        views = len(chosen) - sheets
        msg = "%d sheets and %d views selected. Total: %d" % (sheets, views, len(chosen))
        self.TxtStatusSel.Text = msg
        self.TxtStatusFmt.Text = msg
        self.TxtStatusCreate.Text = msg

    # ------------------------------------------------------------------ #
    #  Naming handlers
    # ------------------------------------------------------------------ #
    def _resolve_filename(self, item, cfg):
        if item.CustomFileName:
            return sanitize(item.CustomFileName, cfg["do_sanitize"])
        return build_name(item, **cfg)

    # ------------------------------------------------------------------ #
    #  Create tab handlers
    # ------------------------------------------------------------------ #


    def on_browse(self, sender, args):
        dlg = FolderBrowserDialog()
        dlg.Description = "Choose the export folder"
        if self.TxtFolder.Text and os.path.isdir(self.TxtFolder.Text):
            dlg.SelectedPath = self.TxtFolder.Text
        if dlg.ShowDialog() == DialogResult.OK:
            self.TxtFolder.Text = dlg.SelectedPath

    def on_open_folder(self, sender, args):
        path = self.TxtFolder.Text
        if path and os.path.isdir(path):
            os.startfile(path)

    def on_cancel(self, sender, args):
        """STOP: ask first; on Yes nothing more is exported until Create is
        pressed again. Runs while the export loop is paused (same UI thread),
        so no further file can start while the question is open."""
        if not self._busy or self._cancel or getattr(self, "_asking_stop", False):
            return
        self._asking_stop = True
        try:
            sure = forms.alert(
                "Stop printing completely?\n\n"
                "No further files will be exported. Files already finished "
                "are kept. You can start again with Create.",
                title="Stop export", yes=True, no=True)
        finally:
            self._asking_stop = False
        if sure:
            self._cancel = True
            self.BtnCancelExport.IsEnabled = False
            self.TxtProgress.Text = "Stopping..."
            self._log("STOPPED by user - no further files will be exported.")

    def _log(self, message):
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        self.LstLog.Items.Add("[%s] %s" % (stamp, message))
        self.LstLog.ScrollIntoView(self.LstLog.Items[self.LstLog.Items.Count - 1])
        self._pump()

    def _pump(self):
        """Keep the UI responsive during long exports."""
        try:
            self.Dispatcher.Invoke(System.Action(lambda: None),
                                   DispatcherPriority.Background)
        except Exception:
            pass

    def _set_progress(self, done, total, label):
        self.Progress.Maximum = max(total, 1)
        self.Progress.Value = done
        self.TxtProgress.Text = "%s  |  %d / %d  %s" % (
            self._eta_text(done, label), done, total, label)
        self._pump()

    # ---------------------------- time left ---------------------------- #
    def _start_eta(self, formats, count):
        """Plan of the run: (format, file count, is one single step)."""
        single = set(["NWC", "IFC"])
        if self.ChkCombinePDF.IsChecked:
            single.add("PDF")
        if self.ChkDwfMerge.IsChecked:
            single.add("DWF")
        self._eta_plan = [(f, 1 if f in single else count, f in single)
                          for f in formats]
        self._eta_start = {}          # format -> clock time it started
        self._eta_stats = {}          # format -> (files done, seconds spent)
        self._eta_finished = set()

    @staticmethod
    def _duration(seconds):
        seconds = int(round(seconds))
        hours, rest = divmod(seconds, 3600)
        minutes, secs = divmod(rest, 60)
        if hours:
            return "%d h %02d min" % (hours, minutes)
        if minutes:
            return "%d min %02d s" % (minutes, secs)
        return "%d s" % secs

    def _eta_text(self, done, label):
        """Time left and files pending, over every ticked format."""
        current = label.split()[0]
        now = time.time()
        started = self._eta_start.setdefault(current, now)
        self._eta_stats[current] = (done, now - started)

        timed = [self._eta_stats[f] for f, _, one in self._eta_plan
                 if not one and f in self._eta_stats]
        files = sum(d for d, _ in timed)
        average = sum(t for _, t in timed) / files if files else None

        left, pending, waiting, untimed = 0.0, 0, False, []
        for fmt, units, one in self._eta_plan:
            if fmt in self._eta_finished:
                continue
            count, spent = self._eta_stats.get(fmt, (0, 0.0))
            remaining = units - count
            if remaining <= 0:
                continue
            pending += remaining
            if one:
                untimed.append(fmt)
                continue
            rate = spent / count if count else average
            if rate is None:
                waiting = True
            else:
                left += rate * remaining

        if waiting:
            text = "Estimating after first file"
        elif left:
            text = "About %s left" % self._duration(left)
        elif untimed:
            text = "No estimate"
        else:
            text = "Almost done"
        if untimed:
            text += " (+ %s, cannot be timed)" % ", ".join(untimed)
        return "%s, %d pending" % (text, pending)

    # ------------------------------------------------------------------ #
    #  LINK IMAGES  (raster images written next to DWG/DGN exports)
    # ------------------------------------------------------------------ #
    LINK_IMAGES_NAME = "Link Images"
    _IMG_EXTS = (".png", ".jpg", ".jpeg", ".jpe", ".tif", ".tiff", ".bmp",
                 ".tga", ".gif", ".jp2", ".pcx", ".pict")

    def _link_images_dir(self):
        """ONE 'Link Images' folder for the whole export run. Sits beside the
        format / series folders (directly under the export root, or under the
        date folder when that option is on), so it is the same folder no
        matter how many format or group sub-folders are used."""
        root = self.TxtFolder.Text
        if self.ChkSubfolderDate.IsChecked:
            root = os.path.join(root, datetime.datetime.now().strftime("%Y-%m-%d"))
        path = os.path.join(root, self.LINK_IMAGES_NAME)
        if not os.path.isdir(path):
            os.makedirs(path)
        return path

    def _snapshot_images(self, folder):
        """{filename: (mtime, size)} of every image file currently in folder."""
        snap = {}
        try:
            for f in os.listdir(folder):
                full = os.path.join(folder, f)
                if os.path.isfile(full) and f.lower().endswith(self._IMG_EXTS):
                    st = os.stat(full)
                    snap[f] = (st.st_mtime, st.st_size)
        except Exception:
            pass
        return snap

    def _collect_link_images(self, folder, before):
        """Move images created/updated in `folder` since the `before`
        snapshot into the single 'Link Images' folder."""
        moved = 0
        try:
            after = self._snapshot_images(folder)
            changed = [f for f, sig in after.items() if before.get(f) != sig]
            if not changed:
                return 0
            dest_dir = self._link_images_dir()
            for f in changed:
                src = os.path.join(folder, f)
                dest = os.path.join(dest_dir, f)
                try:
                    if os.path.exists(dest):
                        if os.path.getsize(dest) == os.path.getsize(src):
                            os.remove(src)          # same image already collected
                            continue
                        base, ext = os.path.splitext(f)     # different image, same name
                        n = 2
                        while os.path.exists(dest):
                            dest = os.path.join(dest_dir, "%s_%d%s" % (base, n, ext))
                            n += 1
                    shutil.move(src, dest)
                    moved += 1
                except Exception as ex:
                    self._log("Link Images: could not move %s (%s)" % (f, ex))
        except Exception as ex:
            self._log("Link Images: %s" % ex)
        return moved

    def _output_dir(self, fmt, item=None):
        root = self.TxtFolder.Text
        if self.ChkSubfolderDate.IsChecked:
            root = os.path.join(root, datetime.datetime.now().strftime("%Y-%m-%d"))
        if self.ChkSubfolderPerFormat.IsChecked:
            root = os.path.join(root, fmt)
        series = self._series_subfolder(item)
        if series:
            root = os.path.join(root, series)
        if not os.path.isdir(root):
            os.makedirs(root)
        return root

    def _series_subfolder(self, item):
        """Sub-folder name for this item, from the same grouping parameter
        chosen on the Selection tab (CmbGroupParam) - not hardcoded to
        'Series Range'. Only applies to sheets exported one-file-per-item;
        combined / merged / single-model exports pass item=None and get no
        sub-folder, since they can't be split by parameter value."""
        if not self.ChkSubfolderPerSeries.IsChecked or item is None or not item.IsSheet:
            return None
        token = getattr(self, "CmbGroupParam", None) and self.CmbGroupParam.SelectedItem
        if not token:
            return None
        try:
            value = param_value(item, str(token))
        except Exception:
            value = ""
        return sanitize(value, True) if value else "Unassigned"

    def _selected_formats(self):
        pairs = [("PDF", self.ChkPDF), ("DWG", self.ChkDWG), ("DGN", self.ChkDGN),
                 ("DWF", self.ChkDWF), ("NWC", self.ChkNWC), ("IFC", self.ChkIFC),
                 ("IMG", self.ChkIMG)]
        return [name for name, box in pairs if box.IsChecked]

    # ------------------------------------------------------------------ #
    #  EXPORT
    # ------------------------------------------------------------------ #
    def on_create(self, sender, args):
        if self._busy:
            return

        formats = self._selected_formats()
        if not formats:
            forms.alert("Pick at least one export format on the Format tab.",
                        title="Sheet Export")
            self._goto(1)
            return

        # NWC and IFC are model/3D-view exports - they never use the sheet list
        MODEL_FORMATS = ("NWC", "IFC")
        sheet_formats = [f for f in formats if f not in MODEL_FORMATS]

        items = self._checked_items()
        if not items and sheet_formats:
            forms.alert("Nothing selected.\n\nTick at least one sheet or view "
                        "on the Selection tab for: %s"
                        % ", ".join(sheet_formats), title="Sheet Export")
            self._goto(0)
            return

        folder = self.TxtFolder.Text
        if not folder:
            forms.alert("Choose an output folder first.", title="Sheet Export")
            return
        try:
            if not os.path.isdir(folder):
                os.makedirs(folder)
        except Exception as ex:
            forms.alert("Cannot create the output folder:\n%s" % ex,
                        title="Sheet Export")
            return

        self._busy = True
        self._cancel = False
        self.BtnCreate.IsEnabled = False
        self.BtnCancelExport.IsEnabled = True
        self.Cursor = Cursors.Wait
        self.LstLog.Items.Clear()

        cfg = self._naming_config()
        records = []
        started = datetime.datetime.now()

        self._log("Export started - %d item(s), format(s): %s"
                  % (len(items), ", ".join(formats)))

        self._start_eta(formats, len(items))

        try:
            for fmt in formats:
                if self._cancel:
                    break
                handler = getattr(self, "_export_" + fmt.lower())
                handler(items, cfg, records)
                self._eta_finished.add(fmt)
        except Exception:
            self._log("FATAL: " + traceback.format_exc().splitlines()[-1])
            logger.error(traceback.format_exc())
        finally:
            self._busy = False
            self.BtnCreate.IsEnabled = True
            self.BtnCancelExport.IsEnabled = False
            self.Cursor = Cursors.Arrow

        elapsed = (datetime.datetime.now() - started).total_seconds()
        ok = sum(1 for r in records if r[3] == "OK")
        self._log("Finished in %.1f s - %d succeeded, %d failed."
                  % (elapsed, ok, len(records) - ok))
        if self._cancel:
            self.TxtProgress.Text = "STOPPED - %d file(s) exported in %.1f s" % (ok, elapsed)
        else:
            self.TxtProgress.Text = "Done - %d file(s) in %.1f s" % (ok, elapsed)

        if self.ChkLog.IsChecked and records:
            self._write_log(records)
        if self.ChkOpenWhenDone.IsChecked and not self._cancel:
            try:
                os.startfile(folder)
            except Exception:
                pass

    def _write_log(self, records):
        path = os.path.join(self.TxtFolder.Text,
                            "SheetExport_%s.csv"
                            % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        try:
            with codecs.open(path, "w", "utf-8") as fh:
                fh.write("Format,Item,File,Status,Message\n")
                for rec in records:
                    fh.write(",".join('"%s"' % str(c).replace('"', "'")
                                      for c in rec) + "\n")
            self._log("Log written: %s" % path)
        except Exception as ex:
            self._log("Log failed: %s" % ex)

    # ---------------------------- PDF ---------------------------------- #
    def _export_pdf(self, items, cfg, records):
        """Native PDF export (Revit 2022+ PDFExportOptions) - no printer needed."""
        folder = self._output_dir("PDF")
        total = len(items)

        try:
            PDFExportOptions = DB.PDFExportOptions
        except AttributeError:
            self._log("PDF: native exporter unavailable on this build.")
            records.append(("PDF", "-", "-", "FAIL", "PDFExportOptions missing"))
            return

        combine = bool(self.ChkCombinePDF.IsChecked)

        # PDFExportOptions differs between releases: set every property
        # defensively so one unsupported member can never abort the export.
        unsupported = []

        def put(opt, name, value):
            if not hasattr(opt, name):
                if name not in unsupported:
                    unsupported.append(name)
                return False
            try:
                setattr(opt, name, value)
                return True
            except Exception as ex:
                if name not in unsupported:
                    unsupported.append("%s (%s)" % (name, ex))
                return False

        def base_options():
            opt = PDFExportOptions()
            put(opt, "ExportQuality", self._pdf_quality())
            put(opt, "ColorDepth", self._pdf_colors())
            put(opt, "RasterQuality", self._pdf_raster())
            put(opt, "ViewLinksInBlue", bool(self.ChkViewLinksBlue.IsChecked))
            put(opt, "HideReferencePlane", bool(self.ChkHideRefPlanes.IsChecked))
            put(opt, "HideScopeBoxes", bool(self.ChkHideScopeBoxes.IsChecked))
            put(opt, "HideCropBoundaries", bool(self.ChkHideCropBound.IsChecked))
            put(opt, "HideUnreferencedViewTags", bool(self.ChkHideUnrefTags.IsChecked))
            put(opt, "MaskCoincidentLines", bool(self.ChkMaskCoincident.IsChecked))
            put(opt, "ReplaceHalftoneWithThinLines",
                bool(self.ChkReplaceHalftone.IsChecked))
            put(opt, "RegionEdgesMaskCoincidentLines",
                bool(self.ChkRegionEdges.IsChecked))
            put(opt, "StopOnError", False)

            # NOTE: there is no HiddenLineViews on PDFExportOptions - that
            # property belongs to PrintParameters. The equivalent here is
            # AlwaysUseRaster (raster vs vector processing).
            put(opt, "AlwaysUseRaster", self.CmbHiddenLine.SelectedIndex == 1)

            # ---- paper size ----
            if self.ChkUseSheetSize.IsChecked:
                # Default = take the size from the title block
                try:
                    put(opt, "PaperFormat", DB.ExportPaperFormat.Default)
                except Exception:
                    pass
            else:
                fmt_name = str(self.CmbPaperSize.SelectedItem or "").replace(" ", "_")
                fmt = getattr(DB.ExportPaperFormat, fmt_name, None) \
                    or getattr(DB.ExportPaperFormat, fmt_name.replace("_", ""), None)
                if fmt is not None:
                    put(opt, "PaperFormat", fmt)

            # ---- orientation ----
            idx = self.CmbOrientation.SelectedIndex
            if idx > 0:
                put(opt, "PaperOrientation",
                    DB.PageOrientationType.Portrait if idx == 1
                    else DB.PageOrientationType.Landscape)
            else:
                put(opt, "PaperOrientation", DB.PageOrientationType.Auto)

            # ---- placement ----
            if self.RbCenter.IsChecked:
                put(opt, "PaperPlacement", DB.PaperPlacementType.Center)
            else:
                put(opt, "PaperPlacement", DB.PaperPlacementType.LowerLeft)
                # PDFExportOptions uses an explicit offset (in feet), not
                # PrintParameters' MarginType.
                ox, oy = self._pdf_offsets()
                put(opt, "OriginOffsetX", ox)
                put(opt, "OriginOffsetY", oy)

            # ---- zoom ----
            if self.RbFitToPage.IsChecked:
                put(opt, "ZoomType", DB.ZoomType.FitToPage)
            else:
                put(opt, "ZoomType", DB.ZoomType.Zoom)
                try:
                    pct = int(float(self.TxtZoom.Text or 100))
                except Exception:
                    pct = 100
                put(opt, "ZoomPercentage", max(1, min(1000, pct)))
            return opt

        if combine:
            name = sanitize(self.TxtCombinedName.Text or "Combined", True)
            opt = base_options()
            opt.Combine = True
            opt.FileName = name
            ids = List[ElementId]([i.Id for i in items])
            self._set_progress(0, 1, "PDF (combined)")
            if self._cancel:
                return
            try:
                doc.Export(folder, ids, opt)
                records.append(("PDF", "%d items" % total,
                                os.path.join(folder, name + ".pdf"), "OK", ""))
                self._log("PDF combined -> %s.pdf" % name)
            except Exception as ex:
                records.append(("PDF", "combined", name, "FAIL", str(ex)))
                self._log("PDF combined FAILED: %s" % ex)
            self._set_progress(1, 1, "PDF (combined)")
            return

        # one file per sheet, named exactly as the Custom File Name column
        for index, item in enumerate(items, 1):
            if self._cancel:
                break
            folder = self._output_dir("PDF", item)
            fname = self._resolve_filename(item, cfg)
            self._set_progress(index - 1, total, "PDF  " + fname)
            if self._cancel:
                break
            try:
                opt = base_options()
                opt.Combine = False
                opt.FileName = fname
                target = os.path.join(folder, fname + ".pdf")
                if os.path.exists(target):
                    if self.ChkOverwrite.IsChecked:
                        try:
                            os.remove(target)
                        except Exception:
                            pass
                    else:
                        fname = os.path.splitext(
                            os.path.basename(unique_path(target, False)))[0]
                        opt.FileName = fname
                        target = os.path.join(folder, fname + ".pdf")

                # NOTE: when Combine=False, Revit's native PDF exporter
                # ignores opt.FileName for single-sheet/view exports and
                # writes its own auto-named file (sheet number/name based).
                # Snapshot the folder before/after and rename whatever
                # Revit actually produced to the intended Custom File Name
                # so PDF output matches DWG/other formats.
                try:
                    before = set(os.listdir(folder))
                except Exception:
                    before = set()

                ids = List[ElementId]([item.Id])
                doc.Export(folder, ids, opt)

                try:
                    after = set(os.listdir(folder))
                except Exception:
                    after = set()
                new_files = [f for f in (after - before) if f.lower().endswith(".pdf")]

                actual = os.path.join(folder, fname + ".pdf")
                if not os.path.isfile(actual) and new_files:
                    # Revit used its own name instead of opt.FileName -
                    # rename the newly created file to match.
                    src = os.path.join(folder, sorted(
                        new_files, key=lambda f: os.path.getmtime(
                            os.path.join(folder, f)))[-1])
                    try:
                        if os.path.abspath(src) != os.path.abspath(target):
                            if os.path.exists(target):
                                os.remove(target)
                            os.rename(src, target)
                    except Exception as ex:
                        self._log("PDF: could not rename '%s' -> '%s': %s"
                                  % (src, fname + ".pdf", ex))

                records.append(("PDF", item.Number or item.Name,
                                fname + ".pdf", "OK", ""))
            except Exception as ex:
                records.append(("PDF", item.Number or item.Name,
                                fname, "FAIL", str(ex)))
                self._log("PDF FAILED %s: %s" % (fname, ex))
            self._set_progress(index, total, "PDF  " + fname)
        if unsupported:
            self._log("PDF: settings not available on Revit %s (ignored): %s"
                      % (REVIT_VERSION, ", ".join(unsupported)))
        self._log("PDF: %d file(s) -> %s" % (total, folder))

    def _pdf_offsets(self):
        """Corner offset in feet for 'Offset from corner' placement."""
        presets = {0: (0.0, 0.0),          # No Margin
                   1: (0.0, 0.0)}          # Printer Limit -> let Revit decide
        idx = max(0, self.CmbMargin.SelectedIndex)
        if idx in presets:
            return presets[idx]
        try:                                # User Defined - value shown in mm
            mm = float(self.TxtMargin.Text or 0)
        except Exception:
            mm = 0.0
        feet = mm / 304.8
        return (feet, feet)

    def _pdf_quality(self):
        try:
            return [DB.PDFExportQualityType.DPI72, DB.PDFExportQualityType.DPI150,
                    DB.PDFExportQualityType.DPI300, DB.PDFExportQualityType.DPI600
                    ][self.CmbRaster.SelectedIndex]
        except Exception:
            return DB.PDFExportQualityType.DPI300

    def _pdf_colors(self):
        idx = self.CmbColors.SelectedIndex
        if idx == 1:
            return DB.ColorDepthType.GrayScale
        if idx == 2:
            return DB.ColorDepthType.BlackLine
        return DB.ColorDepthType.Color

    def _pdf_raster(self):
        return [DB.RasterQualityType.Low, DB.RasterQualityType.Medium,
                DB.RasterQualityType.High, DB.RasterQualityType.Presentation
                ][max(0, self.CmbRaster.SelectedIndex)]

    # ---------------------------- DWG ---------------------------------- #
    def _export_dwg(self, items, cfg, records):
        folder = self._output_dir("DWG")
        total = len(items)

        opt = None
        setup_name = self.CmbDwgSetup.SelectedItem
        if setup_name and setup_name != "<Default>":
            try:
                setup = ExportDWGSettings.FindByName(doc, str(setup_name))
                if setup:
                    opt = setup.GetDWGExportOptions()
            except Exception:
                opt = None
        if opt is None:
            opt = DWGExportOptions()

        def put(name, value):
            try:
                if hasattr(opt, name):
                    setattr(opt, name, value)
            except Exception as ex:
                self._log("DWG: could not set %s (%s)" % (name, ex))

        # "views on sheets as external references" is the inverse of merging
        merged = bool(self.ChkDwgMergeViews.IsChecked)
        if self.ChkDwgXrefViews.IsChecked:
            merged = False
        put("MergedViews", merged)
        put("SharedCoords", bool(self.ChkDwgSharedCoords.IsChecked))
        try:
            opt.FileVersion = [ACADVersion.R2000, ACADVersion.R2004,
                               ACADVersion.R2007, ACADVersion.R2010,
                               ACADVersion.R2013, ACADVersion.R2018
                               ][self.CmbDwgVersion.SelectedIndex]
        except Exception:
            pass

        for index, item in enumerate(items, 1):
            if self._cancel:
                break
            folder = self._output_dir("DWG", item)
            fname = self._resolve_filename(item, cfg)
            self._set_progress(index - 1, total, "DWG  " + fname)
            if self._cancel:
                break
            try:
                ids = List[ElementId]([item.Id])
                _before = self._snapshot_images(folder)
                doc.Export(folder, fname, ids, opt)
                self._collect_link_images(folder, _before)
                records.append(("DWG", item.Number or item.Name,
                                fname + ".dwg", "OK", ""))
            except Exception as ex:
                records.append(("DWG", item.Number or item.Name, fname, "FAIL", str(ex)))
                self._log("DWG FAILED %s: %s" % (fname, ex))
            self._set_progress(index, total, "DWG  " + fname)
        self._log("DWG: %d file(s) -> %s" % (total, folder))

    # ---------------------------- DGN ---------------------------------- #
    def _export_dgn(self, items, cfg, records):
        folder = self._output_dir("DGN")
        total = len(items)

        opt = None
        setup_name = self.CmbDgnSetup.SelectedItem
        if setup_name and setup_name != "<Default>":
            try:
                setup = ExportDGNSettings.FindByName(doc, str(setup_name))
                if setup:
                    opt = setup.GetDGNExportOptions()
            except Exception:
                opt = None
        if opt is None:
            opt = DGNExportOptions()
        try:
            opt.MergedViews = bool(self.ChkDgnMergeViews.IsChecked)
            opt.SharedCoords = bool(self.ChkDgnSharedCoords.IsChecked)
        except Exception:
            pass

        for index, item in enumerate(items, 1):
            if self._cancel:
                break
            folder = self._output_dir("DGN", item)
            fname = self._resolve_filename(item, cfg)
            self._set_progress(index - 1, total, "DGN  " + fname)
            if self._cancel:
                break
            try:
                ids = List[ElementId]([item.Id])
                _before = self._snapshot_images(folder)
                doc.Export(folder, fname, ids, opt)
                self._collect_link_images(folder, _before)
                records.append(("DGN", item.Number or item.Name,
                                fname + ".dgn", "OK", ""))
            except Exception as ex:
                records.append(("DGN", item.Number or item.Name, fname, "FAIL", str(ex)))
                self._log("DGN FAILED %s: %s" % (fname, ex))
            self._set_progress(index, total, "DGN  " + fname)
        self._log("DGN: %d file(s) -> %s" % (total, folder))

    # ---------------------------- DWF ---------------------------------- #
    def _export_dwf(self, items, cfg, records):
        """DWF / DWFx export.

        There is no Document.ExportDWF() - the correct overload is
        Document.Export(folder, name, ViewSet, DWFExportOptions).
        DWFx uses the derived DWFXExportOptions class.
        Some Revit builds also require an open transaction for DWF export.
        """
        folder = self._output_dir("DWF")
        is_dwfx = self.CmbDwfType.SelectedIndex == 1
        ext = ".dwfx" if is_dwfx else ".dwf"

        def make_options():
            if is_dwfx and hasattr(DB, "DWFXExportOptions"):
                opt = DB.DWFXExportOptions()
            else:
                opt = DWFExportOptions()
            for name, value in (
                    ("ExportObjectData", bool(self.ChkDwfModelGeom.IsChecked)),
                    ("ExportingAreas", bool(self.ChkDwfRoomsAreas.IsChecked)),
                    ("MergedViews", bool(self.ChkDwfMerge.IsChecked)),
                    ("CropBoxVisible", False)):
                try:
                    if hasattr(opt, name):
                        setattr(opt, name, value)
                except Exception:
                    pass
            try:
                opt.ImageQuality = [DWFImageQuality.Low, DWFImageQuality.Medium,
                                    DWFImageQuality.High
                                    ][self.CmbDwfQuality.SelectedIndex]
            except Exception:
                pass
            return opt

        def export_batch(rows, fname):
            vs = ViewSet()
            for row in rows:
                if not row.Element.CanBePrinted:
                    continue
                vs.Insert(row.Element)
            if vs.IsEmpty:
                raise Exception("no printable views in selection")
            opt = make_options()
            # DWF export can require a modifiable document; roll back so the
            # model is never actually changed.
            trans = Transaction(doc, "DWF Export")
            trans.Start()
            try:
                ok = doc.Export(folder, fname, vs, opt)
            finally:
                trans.RollBack()
            if ok is False:
                raise Exception("Revit reported the DWF export as failed")

        # ---- merged: one file for everything ----
        if self.ChkDwfMerge.IsChecked:
            fname = sanitize(self.TxtCombinedName.Text or "Combined", True)
            self._set_progress(0, 1, "DWF (merged)")
            if self._cancel:
                return
            try:
                export_batch(items, fname)
                records.append(("DWF", "%d items" % len(items),
                                fname + ext, "OK", ""))
                self._log("DWF merged -> %s%s  (Revit may append '-' to the name)"
                          % (fname, ext))
            except Exception as ex:
                records.append(("DWF", "merged", fname, "FAIL", str(ex)))
                self._log("DWF merged FAILED: %s" % ex)
            self._set_progress(1, 1, "DWF (merged)")
            return

        # ---- one file per sheet/view ----
        total = len(items)
        for index, item in enumerate(items, 1):
            if self._cancel:
                break
            folder = self._output_dir("DWF", item)
            fname = self._resolve_filename(item, cfg)
            self._set_progress(index - 1, total, "DWF  " + fname)
            if self._cancel:
                break
            try:
                export_batch([item], fname)
                records.append(("DWF", item.Number or item.Name,
                                fname + ext, "OK", ""))
            except Exception as ex:
                records.append(("DWF", item.Number or item.Name,
                                fname, "FAIL", str(ex)))
                self._log("DWF FAILED %s: %s" % (fname, ex))
            self._set_progress(index, total, "DWF  " + fname)
        self._log("DWF: %d file(s) -> %s" % (total, folder))

    # ---------------------------- NWC ---------------------------------- #
    def _export_nwc(self, items, cfg, records):
        """Navisworks export.

        NWC is a geometry export: it uses the 3D view picked on the NWC tab,
        NOT the sheets ticked on the Selection tab.
        """
        folder = self._output_dir("NWC")

        try:
            available = DB.OptionalFunctionalityUtils \
                .IsNavisworksExporterAvailable()
        except Exception:
            available = hasattr(DB, "NavisworksExportOptions")
        if not available:
            msg = "Navisworks exporter add-in is not installed."
            self._log("NWC: " + msg)
            records.append(("NWC", "-", "-", "FAIL", msg))
            return

        view = self._picked_3d_view(self.CmbNwc3DView)
        by_view = bool(self.RbNwcScopeView.IsChecked)

        if by_view and view is None:
            msg = ("No 3D view selected on the NWC tab. Create a 3D view "
                   "or switch the scope to 'Entire model'.")
            self._log("NWC: " + msg)
            records.append(("NWC", "-", "-", "FAIL", msg))
            return

        # Diagnose the classic "No suitable geometry found" case before we call
        # the exporter: a host model whose geometry lives entirely in links,
        # exported with ExportLinks off, produces exactly that error.
        if by_view:
            host = links = 0
            try:
                host = FilteredElementCollector(doc, view.Id) \
                    .WhereElementIsNotElementType() \
                    .WhereElementIsViewIndependent().GetElementCount()
                links = FilteredElementCollector(doc, view.Id) \
                    .OfClass(DB.RevitLinkInstance).GetElementCount()
            except Exception:
                pass

            # links are counted in `host` too - find the real model content
            real = max(0, host - links)
            self._log("NWC: view '%s' - %d element(s), %d link instance(s)"
                      % (view.Name, host, links))

            if host == 0:
                msg = ("View '%s' is empty. Check its view filters, phase, "
                       "section box and discipline." % view.Name)
                self._log("NWC: " + msg)
                records.append(("NWC", view.Name, "-", "FAIL", "empty view"))
                return

            if links and real <= 2 and not self.ChkNwcExportLinks.IsChecked:
                # geometry is in the links but we are told not to convert them
                self._log("NWC: geometry is in linked models - enabling "
                          "'Convert linked files' automatically.")
                self.ChkNwcExportLinks.IsChecked = True

        fname = sanitize(self.TxtNwcName.Text or
                         (view.Name if (by_view and view) else doc.Title), True)

        opt = DB.NavisworksExportOptions()

        def put(name, value):
            try:
                if hasattr(opt, name):
                    setattr(opt, name, value)
            except Exception as ex:
                self._log("NWC: could not set %s (%s)" % (name, ex))

        if by_view:
            put("ExportScope", DB.NavisworksExportScope.View)
            put("ViewId", view.Id)
        else:
            put("ExportScope", DB.NavisworksExportScope.Model)

        put("Coordinates", DB.NavisworksCoordinates.Shared
            if self.CmbNwcCoords.SelectedIndex == 0
            else DB.NavisworksCoordinates.Internal)
        put("ConvertElementProperties", bool(self.ChkNwcExportProps.IsChecked))
        put("ExportLinks", bool(self.ChkNwcExportLinks.IsChecked))
        put("ExportParts", bool(self.ChkNwcExportParts.IsChecked))
        put("ExportRoomAsAttribute", bool(self.ChkNwcRoomAsAttr.IsChecked))
        put("ExportRoomGeometry", bool(self.ChkNwcRoomGeometry.IsChecked))
        put("DivideFileIntoLevels", bool(self.ChkNwcDivideLevels.IsChecked))
        put("ExportElementIds", bool(self.ChkNwcElementIds.IsChecked))
        put("ExportUrls", bool(self.ChkNwcUrls.IsChecked))
        put("FindMissingMaterials", bool(self.ChkNwcMissingMats.IsChecked))
        put("ConvertLights", bool(self.ChkNwcLights.IsChecked))
        put("ConvertLinkedCADFormats", bool(self.ChkNwcLinkedCAD.IsChecked))
        try:
            put("FacetingFactor", float(self.TxtNwcFaceting.Text or 1.0))
        except Exception:
            pass
        try:
            put("Parameters", [DB.NavisworksParameters.All,
                               DB.NavisworksParameters.Elements,
                               getattr(DB.NavisworksParameters, "None")
                               ][self.CmbNwcParameters.SelectedIndex])
        except Exception:
            pass

        self._set_progress(0, 1, "NWC  " + fname)
        if self._cancel:
            return
        target = os.path.join(folder, fname + ".nwc")
        if os.path.isfile(target) and self.ChkOverwrite.IsChecked:
            try:
                os.remove(target)
            except Exception:
                pass

        def try_export():
            doc.Export(folder, fname, opt)
            return os.path.isfile(target)

        ok = False
        err = ""
        try:
            ok = try_export()

            # Documented Autodesk workaround: a view template or a Fine detail
            # level makes the NWC exporter bail with "no suitable geometry".
            # Retry once with those neutralised, then restore the view.
            if not ok and by_view:
                self._log("NWC: retrying with view template removed and "
                          "detail level set to Medium...")
                tg = TransactionGroup(doc, "NWC export workaround")
                tg.Start()
                try:
                    t = Transaction(doc, "Relax view for NWC")
                    t.Start()
                    try:
                        if view.ViewTemplateId != ElementId.InvalidElementId:
                            view.ViewTemplateId = ElementId.InvalidElementId
                        try:
                            view.DetailLevel = DB.ViewDetailLevel.Medium
                        except Exception:
                            pass
                        t.Commit()
                    except Exception:
                        t.RollBack()
                        raise
                    ok = try_export()
                finally:
                    # never keep the change - roll the whole group back
                    tg.RollBack()
                if ok:
                    self._log("NWC: succeeded after relaxing the view "
                              "(your view was NOT modified).")
        except Exception as ex:
            err = str(ex)
            self._log("NWC FAILED %s: %s" % (fname, ex))

        scope_label = view.Name if (by_view and view) else "model"
        if ok:
            records.append(("NWC", scope_label, fname + ".nwc", "OK", ""))
            self._log("NWC -> %s.nwc" % fname)
        else:
            records.append(("NWC", scope_label, fname, "FAIL",
                            err or "exporter produced no file"))
            if not err:
                self._log("NWC: the Navisworks exporter found no suitable "
                          "geometry. Common causes: geometry only in linked "
                          "files (tick 'Convert linked files'), a view "
                          "template forcing Detail Level, a phase filter "
                          "hiding everything, or uncategorised elements.")
        self._set_progress(1, 1, "NWC  " + fname)
        self._log("NWC: -> %s" % folder)

    # ---------------------------- IFC ---------------------------------- #
    def _export_ifc(self, items, cfg, records):
        """IFC export - one file for the model, filtered by the chosen 3D view."""
        folder = self._output_dir("IFC")
        try:
            IFCExportOptions = DB.IFCExportOptions
        except AttributeError:
            self._log("IFC: exporter unavailable.")
            records.append(("IFC", "-", "-", "FAIL", "IFC exporter missing"))
            return

        view = self._picked_3d_view(self.CmbIfcView)
        use_view = bool(self.ChkIfcCurrentView.IsChecked)
        if use_view and view is None:
            self._log("IFC: no 3D view selected - exporting the whole model.")
            use_view = False

        fname = sanitize(self.TxtIfcName.Text or doc.Title, True)

        versions = ["IFC2x2", "IFC2x3CV2", "IFC2x3BFM", "IFC4RV", "IFC4DTV"]
        vname = versions[max(0, self.CmbIfcVersion.SelectedIndex)]

        opt = IFCExportOptions()
        try:
            opt.FileVersion = getattr(DB.IFCVersion, vname)
        except Exception:
            self._log("IFC: version %s unavailable, using the default." % vname)
        try:
            opt.SpaceBoundaryLevel = self.CmbIfcSpaceBound.SelectedIndex
            opt.WallAndColumnSplitting = bool(self.ChkIfcSplitWalls.IsChecked)
            opt.ExportBaseQuantities = bool(self.ChkIfcExportBase.IsChecked)
        except Exception:
            pass
        if use_view:
            try:
                opt.FilterViewId = view.Id
                self._log("IFC: filtering by view '%s'" % view.Name)
            except Exception:
                pass

        self._set_progress(0, 1, "IFC  " + fname)
        if self._cancel:
            return
        try:
            # IFC export must run inside a transaction
            trans = Transaction(doc, "IFC Export")
            trans.Start()
            try:
                doc.Export(folder, fname, opt)
            finally:
                trans.RollBack()
            records.append(("IFC", view.Name if use_view else "model",
                            fname + ".ifc", "OK", ""))
            self._log("IFC -> %s.ifc" % fname)
        except Exception as ex:
            records.append(("IFC", fname, fname, "FAIL", str(ex)))
            self._log("IFC FAILED %s: %s" % (fname, ex))
        self._set_progress(1, 1, "IFC  " + fname)
        self._log("IFC: -> %s" % folder)

    # ---------------------------- IMG ---------------------------------- #
    def _export_img(self, items, cfg, records):
        folder = self._output_dir("IMG")
        total = len(items)

        ftypes = [ImageFileType.PNG, ImageFileType.JPEGLossless,
                  ImageFileType.TIFF, ImageFileType.BMP, ImageFileType.TARGA]
        ftype = ftypes[max(0, self.CmbImgType.SelectedIndex)]
        ext = [".png", ".jpg", ".tif", ".bmp", ".tga"][max(0, self.CmbImgType.SelectedIndex)]

        try:
            pixels = int(self.TxtImgPixels.Text or 2000)
        except Exception:
            pixels = 2000

        for index, item in enumerate(items, 1):
            if self._cancel:
                break
            folder = self._output_dir("IMG", item)
            fname = self._resolve_filename(item, cfg)
            self._set_progress(index - 1, total, "IMG  " + fname)
            if self._cancel:
                break
            try:
                opt = ImageExportOptions()
                opt.ZoomType = (ZoomFitType.FitToPage
                                if self.CmbImgFit.SelectedIndex == 0 else ZoomFitType.Zoom)
                opt.PixelSize = pixels
                opt.FitDirection = (FitDirectionType.Horizontal
                                    if self.CmbImgDirection.SelectedIndex == 0
                                    else FitDirectionType.Vertical)
                opt.ImageResolution = ImageResolution.DPI_300
                opt.ExportRange = ExportRange.SetOfViews
                opt.HLRandWFViewsFileType = ftype
                opt.ShadowViewsFileType = ftype
                opt.FilePath = os.path.join(folder, fname)
                ids = List[ElementId]([item.Id])
                opt.SetViewsAndSheets(ids)
                doc.ExportImage(opt)
                records.append(("IMG", item.Number or item.Name, fname + ext, "OK", ""))
            except Exception as ex:
                records.append(("IMG", item.Number or item.Name, fname, "FAIL", str(ex)))
                self._log("IMG FAILED %s: %s" % (fname, ex))
            self._set_progress(index, total, "IMG  " + fname)
        self._log("IMG: %d file(s) -> %s" % (total, folder))

    # ------------------------------------------------------------------ #
    #  Profiles
    # ------------------------------------------------------------------ #
    def _load_defaults(self):
        # Output location default: Desktop\Sheet Export, always, regardless
        # of where the current Revit model lives - user can still change it
        # via the "..." browse button, it just won't default to Documents
        # (or the project folder) anymore.
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        self.TxtFolder.Text = os.path.join(desktop, "Sheet Export")
        self.TxtCombinedName.Text = sanitize(doc.Title or "Combined")
        self.TxtNwcName.Text = sanitize(doc.Title or "Model")
        self.TxtIfcName.Text = sanitize(doc.Title or "Model")

        # DWG / DGN setups from the model
        for combo, cls in ((self.CmbDwgSetup, ExportDWGSettings),
                           (self.CmbDgnSetup, ExportDGNSettings)):
            combo.Items.Clear()
            combo.Items.Add("<Default>")
            try:
                for s in FilteredElementCollector(doc).OfClass(cls).ToElements():
                    combo.Items.Add(s.Name)
            except Exception:
                pass
            combo.SelectedIndex = 0

        self._load_3d_views()

        for size in ("A0", "A1", "A2", "A3", "A4", "ANSI A", "ANSI B",
                     "ANSI C", "ANSI D", "ANSI E", "ARCH D", "ARCH E1", "Letter"):
            self.CmbPaperSize.Items.Add(size)
        self.CmbPaperSize.SelectedIndex = 1

        # Default NWC options (Convert Linked CAD -> Off, Convert Linked RVT -> On)
        try:
            self.ChkNwcLinkedCAD.IsChecked = False
            self.ChkNwcExportLinks.IsChecked = True
        except Exception:
            pass

    def _load_3d_views(self):
        """Fill the NWC / IFC 3D-view pickers.

        NWC and IFC export geometry, so they need a real 3D view - the sheets
        chosen on the Selection tab are irrelevant to them.
        """
        self._views3d = []
        try:
            for v in FilteredElementCollector(doc).OfClass(DB.View3D) \
                    .WhereElementIsNotElementType().ToElements():
                if not v.IsTemplate:
                    self._views3d.append(v)
        except Exception as ex:
            logger.debug("3D view scan failed: %s", ex)
        self._views3d.sort(key=lambda v: v.Name.lower())

        names = [v.Name for v in self._views3d]
        for combo in (self.CmbNwc3DView, self.CmbIfcView):
            combo.Items.Clear()
            for n in names:
                combo.Items.Add(n)

        active_name = None
        try:
            if uidoc.ActiveView.ViewType == ViewType.ThreeD:
                active_name = uidoc.ActiveView.Name
        except Exception:
            pass

        def pick(preferred):
            if preferred and preferred in names:
                return names.index(preferred)
            for i, n in enumerate(names):
                low = n.lower()
                if "navis" in low or "nwc" in low:
                    return i
            for i, n in enumerate(names):
                if n.strip().lower() in ("{3d}", "3d"):
                    return i
            return 0 if names else -1

        idx = pick(active_name)
        self.CmbNwc3DView.SelectedIndex = idx
        self.CmbIfcView.SelectedIndex = idx
        if not names:
            # startup path: LstLog exists but logging here is noise, so just
            # surface it on the NWC tab itself
            logger.debug("no 3D views found for NWC/IFC")

    def _picked_3d_view(self, combo):
        """Return the View3D chosen in the given combo, or None."""
        i = combo.SelectedIndex
        if 0 <= i < len(getattr(self, "_views3d", [])):
            return self._views3d[i]
        return None

    def _rule_files(self):
        """All *.xml naming rules in the rules folder."""
        out = {}
        try:
            if not os.path.isdir(RULES_DIR):
                os.makedirs(RULES_DIR)
            for fn in sorted(os.listdir(RULES_DIR)):
                if fn.lower().endswith(".xml"):
                    out[os.path.splitext(fn)[0]] = os.path.join(RULES_DIR, fn)
        except Exception as ex:
            logger.debug("rules folder unreadable: %s", ex)
        return out

    def _load_profiles(self):
        """Populate the header combo from the naming-rule XML files on disk."""
        self._profiles = self._rule_files()
        self._refresh_profile_combo()

    def _refresh_profile_combo(self, select=None):
        self._loading_profiles = True
        try:
            self.CmbProfile.Items.Clear()
            self.CmbProfile.Items.Add(CURRENT_RULE_LABEL)
            for name in sorted(self._profiles):
                self.CmbProfile.Items.Add(name)
            if select and select in self._profiles:
                self.CmbProfile.SelectedItem = select
            else:
                self.CmbProfile.SelectedIndex = 0
        finally:
            self._loading_profiles = False
        self._syncing = False
        self._checkbox_click = False

    def on_profile_changed(self, sender, args):
        """Switching the combo applies that rule immediately."""
        if not self.IsLoaded or getattr(self, "_loading_profiles", False):
            return
        name = self.CmbProfile.SelectedItem
        if not name or str(name) == CURRENT_RULE_LABEL:
            return
        path = self._profiles.get(str(name))
        if not path or not os.path.isfile(path):
            return
        try:
            new_rule = read_rule_xml(path, self._available_params())
        except Exception as ex:
            forms.alert("Could not read '%s':\n%s" % (name, ex),
                        title="Sheet Export")
            return
        if not new_rule["tokens"]:
            forms.alert(explain_empty_read(), title="Sheet Export")
            return
        self._rule = new_rule
        self._update_rule_summary()
        self._fill_names(only_empty=False)
        self.GridItems.Items.Refresh()
        self._log("Naming rule '%s' applied." % name)

    def on_profile_save(self, sender, args):
        """Save the current rule as a new XML in the rules folder."""
        if not self._rule.get("tokens"):
            forms.alert("There is no naming rule to save.\n\nBuild one with "
                        "the 'Custom File Name...' button first.",
                        title="Sheet Export")
            return
        name = forms.ask_for_string(default="My Naming Rule",
                                    prompt="Name for this naming rule:",
                                    title="Save naming rule")
        if not name:
            return
        name = sanitize(name, True)
        try:
            if not os.path.isdir(RULES_DIR):
                os.makedirs(RULES_DIR)
            path = os.path.join(RULES_DIR, name + ".xml")
            if os.path.isfile(path) and not forms.alert(
                    "'%s' already exists. Overwrite?" % name,
                    yes=True, no=True):
                return
            write_rule_xml(path, self._rule)
        except Exception as ex:
            forms.alert("Could not save the rule:\n%s" % ex, title="Sheet Export")
            return
        self._profiles = self._rule_files()
        self._refresh_profile_combo(name)
        self._log("Naming rule saved as '%s'." % name)

    def on_profile_browse(self, sender, args):
        """Load a rule XML from anywhere, copy it into the rules folder so
        it shows up in the dropdown every time the tool is opened, and
        apply it."""
        dlg = OpenFileDialog()
        dlg.Filter = "Sheet Export naming rule (*.xml)|*.xml|All files (*.*)|*.*"
        dlg.Title = "Load naming rule"
        if dlg.ShowDialog() != DialogResult.OK:
            return
        try:
            new_rule = read_rule_xml(dlg.FileName, self._available_params())
        except Exception as ex:
            forms.alert("Could not read the XML:\n%s" % ex, title="Sheet Export")
            return
        if not new_rule["tokens"]:
            forms.alert(explain_empty_read(), title="Sheet Export")
            return                            # keep the current rule
        self._rule = new_rule
        for note in LAST_READ_NOTES:
            self._log("Naming XML: %s" % note)
        self._log("Naming XML read: %s | separator '%s'" % (
            ", ".join(self._rule["tokens"]), self._rule["separator"]))

        label = os.path.splitext(os.path.basename(dlg.FileName))[0]
        try:
            if not os.path.isdir(RULES_DIR):
                os.makedirs(RULES_DIR)
            dest = os.path.join(RULES_DIR, label + ".xml")
            # avoid clobbering a different existing rule with the same name
            if (os.path.isfile(dest)
                    and os.path.normcase(os.path.abspath(dest))
                        != os.path.normcase(os.path.abspath(dlg.FileName))):
                n = 2
                while os.path.isfile(os.path.join(RULES_DIR, "%s (%d).xml" % (label, n))):
                    n += 1
                label = "%s (%d)" % (label, n)
                dest = os.path.join(RULES_DIR, label + ".xml")
            if os.path.normcase(os.path.abspath(dest)) != os.path.normcase(os.path.abspath(dlg.FileName)):
                shutil.copy2(dlg.FileName, dest)
            self._profiles = self._rule_files()
        except Exception as ex:
            # still usable for this session even if the copy failed
            logger.debug("could not copy rule into RULES_DIR: %s", ex)
            self._profiles[label] = dlg.FileName

        self._refresh_profile_combo(label)
        self._update_rule_summary()
        self._fill_names(only_empty=False)
        self.GridItems.Items.Refresh()
        self._log("Naming rule loaded from %s" % dlg.FileName)

    def on_profile_folder(self, sender, args):
        try:
            if not os.path.isdir(RULES_DIR):
                os.makedirs(RULES_DIR)
            os.startfile(RULES_DIR)
        except Exception as ex:
            forms.alert("Could not open the rules folder:\n%s" % ex,
                        title="Sheet Export")

    def on_profile_delete(self, sender, args):
        name = self.CmbProfile.SelectedItem
        if not name or str(name) == CURRENT_RULE_LABEL:
            return
        name = str(name)
        path = self._profiles.get(name)
        if not path:
            return
        if not forms.alert("Delete naming rule '%s'?\n\n%s" % (name, path),
                           yes=True, no=True):
            return
        try:
            os.remove(path)
        except Exception as ex:
            forms.alert("Could not delete the file:\n%s" % ex, title="Sheet Export")
            return
        self._profiles = self._rule_files()
        self._refresh_profile_combo()


# --------------------------------------------------------------------------- #
#  Entry point
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    if REVIT_VERSION < 2024:
        forms.alert("This tool targets Revit 2024-2027.\n"
                    "Detected Revit %s - PDF export may fall back to the printer."
                    % REVIT_VERSION, title="Sheet Export")
    try:
        SheetExportWindow().ShowDialog()
    except Exception:
        logger.error(traceback.format_exc())
        forms.alert("Sheet Export failed to start:\n\n%s"
                    % traceback.format_exc(), title="Sheet Export")