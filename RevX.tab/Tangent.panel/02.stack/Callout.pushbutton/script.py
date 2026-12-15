# -*- coding: utf-8 -*-
"""Smart Callout - Link, sync, and manage placed Generic Annotation callouts.

Works in Revit 2022 - 2026 (GA views, Drafting views, Sections, and directly on Sheets).
- Normal Click: Open Smart Callout Manager (Pick/Link placed tags, Sync All, Open View).
- Shift + Click: Instantly sync all linked callouts across the entire project.
"""
from __future__ import unicode_literals

__title__ = "Callout"
__author__ = "Jesto Joy"
__doc__ = "Link, sync, and manage placed Generic Annotation callout tags."

import os
import re
import clr

clr.AddReference('RevitAPI')
clr.AddReference('RevitAPIUI')
clr.AddReference('PresentationCore')
clr.AddReference('PresentationFramework')
clr.AddReference('WindowsBase')

import System
from System import Guid, String, Int32, Int64

from Autodesk.Revit.DB import (
    FilteredElementCollector,
    BuiltInCategory,
    BuiltInParameter,
    Element,
    ElementId,
    FamilyInstance,
    View,
    ViewType,
    ViewSheet,
    ViewSchedule,
    Viewport,
    Transaction,
    StorageType,
    WorksharingUtils,
)
from Autodesk.Revit.DB.ExtensibleStorage import (
    Schema,
    SchemaBuilder,
    AccessLevel,
    Entity,
)
from Autodesk.Revit.UI.Selection import ISelectionFilter, ObjectType
from Autodesk.Revit.Exceptions import OperationCanceledException

from pyrevit import revit, forms, script

doc = revit.doc
uidoc = __revit__.ActiveUIDocument
logger = script.get_logger()

# ExtensibleStorage Schema (do not change GUID once deployed)
CALLOUT_SCHEMA_GUID = Guid("A8F3C2D1-4B9E-4F10-9C2A-8E7D6B5A4C31")
CALLOUT_VENDOR_ID = "JJOY"
CALLOUT_SCHEMA_NAME = "LA_SmartCallout_Link"

DETAIL_PARAM_CANDIDATES = ("Detail No.", "Detail Number", "Detail No", "DETAIL NO.")
SHEET_PARAM_CANDIDATES = ("Sheet No.", "Sheet Number", "Sheet No", "SHEET NO.")
VIEW_NAME_PARAM_CANDIDATES = ("View Name", "Title on Sheet", "VIEW NAME")
DESC1_PARAM_CANDIDATES = ("Description 1", "DESCRIPTION 1")

TRIM_HYPHEN = True      # keep only text before " - " in View Name / Description 1
DEFAULT_UNPLACED_SHEET = "---"
DEFAULT_UNPLACED_DETAIL = "--"


def _build_enum_map(enum_cls, pairs):
    out = {}
    for name, label in pairs:
        val = getattr(enum_cls, name, None)
        if val is not None:
            out[val] = label
    return out


def _build_enum_set(enum_cls, names):
    out = set()
    for name in names:
        val = getattr(enum_cls, name, None)
        if val is not None:
            out.add(val)
    return out


VIEW_TYPE_LABELS = _build_enum_map(ViewType, [
    ("FloorPlan", "Floor Plan"),
    ("CeilingPlan", "Ceiling Plan"),
    ("EngineeringPlan", "Structural Plan"),
    ("AreaPlan", "Area Plan"),
    ("Section", "Section"),
    ("Elevation", "Elevation"),
    ("Detail", "Detail View"),
    ("DraftingView", "Drafting View"),
    ("ThreeD", "3D View"),
    ("Legend", "Legend"),
    ("Walkthrough", "Walkthrough"),
])

EXCLUDED_VIEW_TYPES = _build_enum_set(ViewType, [
    "Undefined",
    "DrawingSheet",
    "Schedule",
    "ColumnSchedule",
    "PanelSchedule",
    "ProjectBrowser",
    "SystemBrowser",
    "Internal",
    "LoadsReport",
    "PressureLossReport",
    "SystemsAnalysisReport",
    "CostReport",
    "Rendering",
    "Report",
])


# =============================================================================
# REVIT 2022 - 2026 COMPATIBILITY HELPERS
# =============================================================================

def eid_val(eid):
    if eid is None or eid == ElementId.InvalidElementId:
        return -1
    try:
        return int(eid.Value)       # Revit 2024+
    except AttributeError:
        return int(eid.IntegerValue)  # Revit 2022 - 2023


def make_eid(val_int):
    try:
        return ElementId(Int64(val_int))  # Revit 2024+
    except Exception:
        return ElementId(Int32(int(val_int)))  # Revit 2022 - 2023


def get_elem_name(elem):
    if elem is None:
        return ""
    for bip in (
        BuiltInParameter.ALL_MODEL_TYPE_NAME,
        BuiltInParameter.SYMBOL_NAME_PARAM,
        BuiltInParameter.VIEW_NAME,
    ):
        try:
            p = elem.get_Parameter(bip)
            if p and p.HasValue:
                val = p.AsString()
                if val:
                    return val
        except Exception:
            pass
    try:
        return Element.Name.__get__(elem) or ""
    except Exception:
        pass
    try:
        return elem.Name or ""
    except Exception:
        return ""


def get_family_name(sym):
    try:
        p = sym.get_Parameter(BuiltInParameter.SYMBOL_FAMILY_NAME_PARAM)
        if p and p.HasValue:
            val = p.AsString()
            if val:
                return val
    except Exception:
        pass
    try:
        p = sym.get_Parameter(BuiltInParameter.ALL_MODEL_FAMILY_NAME)
        if p and p.HasValue:
            val = p.AsString()
            if val:
                return val
    except Exception:
        pass
    try:
        if sym.Family:
            return get_elem_name(sym.Family)
    except Exception:
        pass
    return ""


def get_param_by_candidates(elem, candidates):
    for name in candidates:
        p = elem.LookupParameter(name)
        if p is not None:
            return p
    return None


def get_text_param(elem, candidates, default=""):
    p = get_param_by_candidates(elem, candidates)
    if p is None:
        return default
    try:
        if p.StorageType == StorageType.String:
            return p.AsString() or ""
        return p.AsValueString() or ""
    except Exception:
        return default


def set_text_param(elem, candidates, value):
    """Set string parameter if writable and value differs. Returns (found, changed)."""
    p = get_param_by_candidates(elem, candidates)
    if p is None or p.IsReadOnly:
        return False, False
    if p.StorageType != StorageType.String:
        return False, False
    if value is None:
        new_val = ""
    elif isinstance(value, System.String):
        new_val = value
    else:
        try:
            new_val = unicode(value)
        except NameError:
            new_val = str(value)
    cur_val = p.AsString() or ""
    if cur_val == new_val:
        return True, False
    p.Set(new_val)
    return True, True


def is_generic_annotation_instance(elem):
    if not isinstance(elem, FamilyInstance):
        return False
    if elem.Category is None:
        return False
    return eid_val(elem.Category.Id) == int(BuiltInCategory.OST_GenericAnnotation)


def is_callout_annotation_instance(elem):
    """True for Generic Annotation instances that appear to be callout symbols."""
    if not is_generic_annotation_instance(elem):
        return False
    if read_link_entity(elem) is not None:
        return True
    try:
        sym = elem.Symbol
        if sym and "callout" in get_family_name(sym).lower():
            return True
    except Exception:
        pass
    has_det = get_param_by_candidates(elem, DETAIL_PARAM_CANDIDATES) is not None
    has_sht = get_param_by_candidates(elem, SHEET_PARAM_CANDIDATES) is not None
    has_vn = get_param_by_candidates(elem, VIEW_NAME_PARAM_CANDIDATES) is not None
    return has_det and has_sht and has_vn


# =============================================================================
# EXTENSIBLE STORAGE LINK METADATA
# =============================================================================

def get_or_create_schema():
    schema = Schema.Lookup(CALLOUT_SCHEMA_GUID)
    if schema is not None:
        return schema
    sb = SchemaBuilder(CALLOUT_SCHEMA_GUID)
    sb.SetReadAccessLevel(AccessLevel.Public)
    sb.SetWriteAccessLevel(AccessLevel.Public)
    sb.SetVendorId(CALLOUT_VENDOR_ID)
    sb.SetSchemaName(CALLOUT_SCHEMA_NAME)
    sb.AddSimpleField("TargetViewUniqueId", String)
    sb.AddSimpleField("TargetViewId", String)
    sb.AddSimpleField("PreferTitleOnSheet", Int32)
    sb.AddSimpleField("UnplacedSheet", String)
    sb.AddSimpleField("UnplacedDetail", String)
    return sb.Finish()


def save_link_entity(elem, target_view, prefer_title=False):
    schema = get_or_create_schema()
    ent = Entity(schema)
    ent.Set[String](schema.GetField("TargetViewUniqueId"), target_view.UniqueId or "")
    ent.Set[String](schema.GetField("TargetViewId"), str(eid_val(target_view.Id)))
    ent.Set[Int32](schema.GetField("PreferTitleOnSheet"), 1 if prefer_title else 0)
    ent.Set[String](schema.GetField("UnplacedSheet"), DEFAULT_UNPLACED_SHEET)
    ent.Set[String](schema.GetField("UnplacedDetail"), DEFAULT_UNPLACED_DETAIL)
    elem.SetEntity(ent)


def read_link_entity(elem):
    schema = Schema.Lookup(CALLOUT_SCHEMA_GUID)
    if schema is None:
        return None
    try:
        ent = elem.GetEntity(schema)
        if ent is None or not ent.IsValid():
            return None
    except Exception:
        return None

    def _gets(fname, default=""):
        try:
            fld = schema.GetField(fname)
            if fld is None:
                return default
            val = ent.Get[String](fld)
            return val if val is not None else default
        except Exception:
            return default

    def _geti(fname, default=0):
        try:
            fld = schema.GetField(fname)
            if fld is None:
                return default
            return int(ent.Get[Int32](fld))
        except Exception:
            return default

    return {
        "target_uid": _gets("TargetViewUniqueId", ""),
        "target_eid": _gets("TargetViewId", ""),
        "prefer_title": bool(_geti("PreferTitleOnSheet", 0)),
        "unplaced_sheet": _gets("UnplacedSheet", DEFAULT_UNPLACED_SHEET) or DEFAULT_UNPLACED_SHEET,
        "unplaced_detail": _gets("UnplacedDetail", DEFAULT_UNPLACED_DETAIL) or DEFAULT_UNPLACED_DETAIL,
    }


def resolve_target_view(document, link_data):
    uid_str = link_data.get("target_uid", "")
    if uid_str:
        try:
            el = document.GetElement(uid_str)
            if isinstance(el, View):
                return el
        except Exception:
            pass
    eid_str = link_data.get("target_eid", "")
    if eid_str:
        try:
            el = document.GetElement(make_eid(int(eid_str)))
            if isinstance(el, View):
                return el
        except Exception:
            pass
    return None


# =============================================================================
# VIEW & SHEET INDEXING
# =============================================================================

def build_view_sheet_map(document):
    """Map view ElementId int -> list of (sheet_number, detail_number, sheet_name)."""
    mapping = {}
    sheets_cache = {}
    for vp in FilteredElementCollector(document).OfClass(Viewport):
        v_key = eid_val(vp.ViewId)
        s_key = eid_val(vp.SheetId)
        if s_key not in sheets_cache:
            sheets_cache[s_key] = document.GetElement(vp.SheetId)
        sheet = sheets_cache[s_key]
        sheet_no = sheet.SheetNumber if isinstance(sheet, ViewSheet) else ""
        sheet_name = get_elem_name(sheet) if isinstance(sheet, ViewSheet) else ""
        dp = vp.get_Parameter(BuiltInParameter.VIEWPORT_DETAIL_NUMBER)
        detail_no = (dp.AsString() or "") if dp else ""
        mapping.setdefault(v_key, []).append((sheet_no, detail_no, sheet_name))

    for k in mapping:
        mapping[k].sort(key=lambda item: (item[0], item[1]))
    return mapping


def trim_view_name_at_hyphen(name):
    """Keep only text before a separator hyphen (e.g. 'paving type 01 - plan' -> 'paving type 01')."""
    if not name:
        return ""
    parts = re.split(r'\s+-\s*|\s*-\s+', name, 1)
    if len(parts) > 1:
        trimmed = parts[0].strip()
        return trimmed if trimmed else name.strip()
    return name.strip()


def get_view_display_data(view, sheet_map, prefer_title=False,
                          trim_hyphen=True,
                          unplaced_sheet=DEFAULT_UNPLACED_SHEET,
                          unplaced_detail=DEFAULT_UNPLACED_DETAIL):
    v_key = eid_val(view.Id)
    placements = sheet_map.get(v_key, [])

    if placements:
        sheet_nos = []
        detail_nos = []
        for s_no, d_no, _ in placements:
            if s_no and s_no not in sheet_nos:
                sheet_nos.append(s_no)
            if d_no:
                detail_nos.append(d_no)
        sheet_text = ", ".join(sheet_nos) if sheet_nos else unplaced_sheet
        detail_text = ", ".join(detail_nos) if detail_nos else unplaced_detail
        is_placed = True
    else:
        sp = view.get_Parameter(BuiltInParameter.VIEWPORT_SHEET_NUMBER)
        dp = view.get_Parameter(BuiltInParameter.VIEWPORT_DETAIL_NUMBER)
        s_val = (sp.AsString() or "").strip() if sp else ""
        d_val = (dp.AsString() or "").strip() if dp else ""
        if s_val:
            sheet_text = s_val
            detail_text = d_val if d_val else unplaced_detail
            is_placed = True
        else:
            sheet_text = unplaced_sheet
            detail_text = unplaced_detail
            is_placed = False

    title_p = view.get_Parameter(BuiltInParameter.VIEW_DESCRIPTION)
    title_on_sheet = (title_p.AsString() or "").strip() if title_p else ""
    view_name = get_elem_name(view)
    chosen_name = title_on_sheet if (prefer_title and title_on_sheet) else view_name
    if trim_hyphen:
        chosen_name = trim_view_name_at_hyphen(chosen_name)

    return {
        "sheet_no": sheet_text,
        "detail_no": detail_text,
        "view_name": chosen_name,
        "raw_view_name": view_name,
        "title_on_sheet": title_on_sheet,
        "is_placed": is_placed,
    }


def get_owner_sheet_and_view_info(document, inst, sheet_map):
    """Return (tag_sheet_str, placed_in_str, owner_view) for where the tag sits."""
    owner_view = document.GetElement(inst.OwnerViewId)
    if isinstance(owner_view, ViewSheet):
        tag_sheet = "Sheet: {}".format(owner_view.SheetNumber)
        placed_in = "Sheet: {} - {}".format(owner_view.SheetNumber, get_elem_name(owner_view))
        return tag_sheet, placed_in, owner_view

    if isinstance(owner_view, View):
        placed_in = "{}: {}".format(
            VIEW_TYPE_LABELS.get(owner_view.ViewType, str(owner_view.ViewType)),
            get_elem_name(owner_view),
        )
        placements = sheet_map.get(eid_val(owner_view.Id), [])
        if placements:
            parts = []
            for s_no, d_no, _ in placements:
                if s_no and d_no:
                    parts.append("{} (Det {})".format(s_no, d_no))
                elif s_no:
                    parts.append(s_no)
            tag_sheet = ", ".join(parts) if parts else "Unplaced View"
        else:
            sp = owner_view.get_Parameter(BuiltInParameter.VIEWPORT_SHEET_NUMBER)
            s_val = (sp.AsString() or "").strip() if sp else ""
            tag_sheet = s_val if s_val else "Unplaced View"
        return tag_sheet, placed_in, owner_view

    return "-", "-", None


class ViewListItem(object):
    def __init__(self, view, sheet_map):
        self.View = view
        self.UniqueId = view.UniqueId
        self.ViewTypeLabel = VIEW_TYPE_LABELS.get(view.ViewType, str(view.ViewType))
        info = get_view_display_data(view, sheet_map, prefer_title=False)
        self.ViewName = info["raw_view_name"]
        self.TitleOnSheet = info["title_on_sheet"]
        self.SheetNo = info["sheet_no"]
        self.DetailNo = info["detail_no"]
        self.IsPlaced = info["is_placed"]


def collect_linkable_views(document, sheet_map):
    items = []
    for v in FilteredElementCollector(document).OfClass(View):
        try:
            if v.IsTemplate:
                continue
            if v.ViewType in EXCLUDED_VIEW_TYPES:
                continue
            if isinstance(v, (ViewSheet, ViewSchedule)):
                continue
            items.append(ViewListItem(v, sheet_map))
        except Exception:
            continue
    items.sort(key=lambda x: (x.ViewTypeLabel, x.ViewName.lower()))
    return items


# =============================================================================
# WORKSHARING (CENTRAL MODEL) SAFETY
# =============================================================================

def central_block_reason(document, elem):
    """None if this element can be edited right now, otherwise a short reason.
    Covers: changed/deleted in Central since your last sync, or being edited by someone else."""
    try:
        if not document.IsWorkshared:
            return None
        eid = elem.Id
        upd = str(WorksharingUtils.GetModelUpdatesStatus(document, eid))
        if "UpdatedInCentral" in upd or "DeletedInCentral" in upd:
            return "changed in Central - Reload Latest first"
        if "OwnedByOtherUser" in str(WorksharingUtils.GetCheckoutStatus(document, eid)):
            who = ""
            try:
                who = WorksharingUtils.GetWorksharingTooltipInfo(document, eid).Owner
            except Exception:
                pass
            return "being edited by {}".format(who or "another user")
    except Exception:
        return None
    return None


def blocked_lines(blocked, limit=12):
    lines = ["  - ID {}: {}".format(b[0], b[1]) for b in blocked[:limit]]
    if len(blocked) > limit:
        lines.append("  ...and {} more.".format(len(blocked) - limit))
    return lines


# =============================================================================
# CORE SYNC & LINKING LOGIC
# =============================================================================

def apply_view_data_to_instance(inst, target_view, sheet_map, prefer_title=False,
                                trim_hyphen=True,
                                unplaced_sheet=DEFAULT_UNPLACED_SHEET,
                                unplaced_detail=DEFAULT_UNPLACED_DETAIL):
    data = get_view_display_data(
        target_view, sheet_map,
        prefer_title=prefer_title,
        trim_hyphen=trim_hyphen,
        unplaced_sheet=unplaced_sheet,
        unplaced_detail=unplaced_detail,
    )
    _, c1 = set_text_param(inst, DETAIL_PARAM_CANDIDATES, data["detail_no"])
    _, c2 = set_text_param(inst, SHEET_PARAM_CANDIDATES, data["sheet_no"])
    _, c3 = set_text_param(inst, VIEW_NAME_PARAM_CANDIDATES, data["view_name"])
    # Always copy View Name into Description 1 as well
    _, c4 = set_text_param(inst, DESC1_PARAM_CANDIDATES, data["view_name"])

    return (c1 or c2 or c3 or c4), data


def collect_callout_instances(document, include_unlinked=False):
    results = []
    for inst in (
        FilteredElementCollector(document)
        .OfCategory(BuiltInCategory.OST_GenericAnnotation)
        .WhereElementIsNotElementType()
    ):
        if not is_generic_annotation_instance(inst):
            continue
        link_data = read_link_entity(inst)
        if link_data is not None:
            results.append((inst, link_data))
        elif include_unlinked and is_callout_annotation_instance(inst):
            results.append((inst, None))
    return results


def sync_all_callouts(document, use_transaction=True, trim_hyphen=TRIM_HYPHEN):
    items = collect_callout_instances(document, include_unlinked=True)
    linked_items = [(inst, ld) for inst, ld in items if ld is not None]
    unlinked_items = [inst for inst, ld in items if ld is None]

    summary = {
        "total": len(linked_items),
        "updated": 0,
        "unchanged": 0,
        "missing": 0,
        "unlinked": len(unlinked_items),
        "missing_details": [],
        "blocked": [],          # (element id, reason) - changed in Central / owned by another user
    }
    if not items:
        return summary

    sheet_map = build_view_sheet_map(document)

    def _run():
        for inst, link_data in linked_items:
            target_view = resolve_target_view(document, link_data)
            tag_sheet, placed_in, _ = get_owner_sheet_and_view_info(document, inst, sheet_map)
            if target_view is None:
                summary["missing"] += 1
                summary["missing_details"].append((eid_val(inst.Id), tag_sheet, placed_in))
                continue

            in_sync, _, _ = check_instance_sync_status(
                inst, target_view, link_data, sheet_map, trim_hyphen=trim_hyphen)
            if in_sync:
                summary["unchanged"] += 1       # nothing to write -> no need to borrow the element
                continue

            reason = central_block_reason(document, inst)
            if reason:
                summary["blocked"].append((
                    eid_val(inst.Id),
                    "{} | {} - {}".format(tag_sheet, placed_in, reason)))
                continue

            try:
                changed, _ = apply_view_data_to_instance(
                    inst,
                    target_view,
                    sheet_map,
                    prefer_title=link_data["prefer_title"],
                    trim_hyphen=trim_hyphen,
                    unplaced_sheet=link_data["unplaced_sheet"],
                    unplaced_detail=link_data["unplaced_detail"],
                )
                if changed:
                    summary["updated"] += 1
                else:
                    summary["unchanged"] += 1
            except Exception as ex:
                summary["blocked"].append((
                    eid_val(inst.Id),
                    "{} | {} - {}".format(tag_sheet, placed_in, ex)))

    if use_transaction:
        t = Transaction(document, "Sync Linked Callouts")
        t.Start()
        try:
            _run()
            t.Commit()
        except Exception:
            if t.HasStarted():
                t.RollBack()
            raise
    else:
        _run()

    return summary


def check_instance_sync_status(inst, target_view, link_data, sheet_map, trim_hyphen=True):
    info = get_view_display_data(
        target_view, sheet_map,
        prefer_title=link_data["prefer_title"],
        trim_hyphen=trim_hyphen,
        unplaced_sheet=link_data["unplaced_sheet"],
        unplaced_detail=link_data["unplaced_detail"],
    )
    cur_det = get_text_param(inst, DETAIL_PARAM_CANDIDATES, "")
    cur_sht = get_text_param(inst, SHEET_PARAM_CANDIDATES, "")
    cur_vname = get_text_param(inst, VIEW_NAME_PARAM_CANDIDATES, "")
    has_desc1 = get_param_by_candidates(inst, DESC1_PARAM_CANDIDATES) is not None
    cur_desc1 = get_text_param(inst, DESC1_PARAM_CANDIDATES, "") if has_desc1 else info["view_name"]

    in_sync = (
        cur_det == info["detail_no"]
        and cur_sht == info["sheet_no"]
        and cur_vname == info["view_name"]
        and (not has_desc1 or cur_desc1 == info["view_name"])
    )
    return in_sync, info, (cur_det, cur_sht, cur_vname, cur_desc1)


class LinkedInspectorItem(object):
    def __init__(self, document, inst, link_data, sheet_map, trim_hyphen=True):
        self.EditingBy = "-"
        central_changed = False
        try:
            if document.IsWorkshared:
                upd = str(WorksharingUtils.GetModelUpdatesStatus(document, inst.Id))
                central_changed = "UpdatedInCentral" in upd
                if "OwnedByOtherUser" in str(WorksharingUtils.GetCheckoutStatus(document, inst.Id)):
                    who = ""
                    try:
                        who = WorksharingUtils.GetWorksharingTooltipInfo(document, inst.Id).Owner
                    except Exception:
                        pass
                    self.EditingBy = who or "Another user"
        except Exception:
            pass
        self._build(document, inst, link_data, sheet_map, trim_hyphen)
        if central_changed:
            # a colleague changed this tag in Central (e.g. linked it) - you have not loaded it yet
            self.Status = "Changed in Central"
            self.AlertLevel = "Unlinked"

    def _build(self, document, inst, link_data, sheet_map, trim_hyphen=True):
        self.ElementId = inst.Id
        self.ElementIdText = str(eid_val(inst.Id))
        self.OwnerViewId = inst.OwnerViewId
        self.TagSheet, self.PlacedIn, _ = get_owner_sheet_and_view_info(document, inst, sheet_map)

        cur_det = get_text_param(inst, DETAIL_PARAM_CANDIDATES, "")
        cur_sht = get_text_param(inst, SHEET_PARAM_CANDIDATES, "")
        cur_vname = get_text_param(inst, VIEW_NAME_PARAM_CANDIDATES, "")
        self.CurrentText = "{} / {} / {}".format(cur_det or "-", cur_sht or "-", cur_vname or "-")

        if link_data is None:
            self.Status = "Unlinked"
            self.AlertLevel = "Unlinked"
            self.LinkedViewName = "(Not Linked Yet)"
            self.LatestText = "-"
            return

        target_view = resolve_target_view(document, link_data)
        if target_view is None:
            self.Status = "Missing View"
            self.AlertLevel = "Mismatch"
            self.LinkedViewName = "(Deleted View)"
            self.LatestText = "-"
        else:
            in_sync, info, _ = check_instance_sync_status(inst, target_view, link_data, sheet_map, trim_hyphen=trim_hyphen)
            self.LinkedViewName = info["view_name"]
            self.LatestText = "{} / {} / {}".format(info["detail_no"], info["sheet_no"], info["view_name"])
            if in_sync:
                self.Status = "Synced"
                self.AlertLevel = "OK"
            else:
                self.Status = "Out of Date"
                self.AlertLevel = "Mismatch"


# =============================================================================
# SELECTION / PICKING & LINKING
# =============================================================================

class GenericAnnotationSelectionFilter(ISelectionFilter):
    def AllowElement(self, element):
        return is_generic_annotation_instance(element)

    def AllowReference(self, reference, position):
        return True


def link_element_ids_to_view(document, elem_ids, cfg):
    """Returns (linked_count, blocked) - blocked = [(element id, reason)] for tags that
    were skipped because they changed in Central or are being edited by someone else."""
    target_view = cfg["target_view"]
    prefer_title = cfg["prefer_title"]
    trim_hyphen = TRIM_HYPHEN

    sheet_map = build_view_sheet_map(document)
    linked_count = 0
    blocked = []

    t = Transaction(document, "Link Callout Symbols to View")
    t.Start()
    try:
        for eid in elem_ids:
            el = document.GetElement(eid)
            if not is_generic_annotation_instance(el):
                continue
            reason = central_block_reason(document, el)
            if reason:
                blocked.append((eid_val(eid), reason))
                continue
            try:
                save_link_entity(el, target_view, prefer_title=prefer_title)
                apply_view_data_to_instance(el, target_view, sheet_map, prefer_title=prefer_title, trim_hyphen=trim_hyphen)
                linked_count += 1
            except Exception as ex:
                blocked.append((eid_val(eid), str(ex)))
        t.Commit()
    except Exception:
        if t.HasStarted():
            t.RollBack()
        raise

    return linked_count, blocked


def pick_and_link_tags_in_revit(document, ui_doc, cfg):
    target_view = cfg["target_view"]
    sel_filter = GenericAnnotationSelectionFilter()
    try:
        refs = ui_doc.Selection.PickObjects(
            ObjectType.Element,
            sel_filter,
            "Click placed callout tag(s) to link -> '{}' (Click Finish on Options Bar or ESC to cancel)".format(
                get_elem_name(target_view)
            ),
        )
    except OperationCanceledException:
        return False, "Tag picking cancelled."

    if not refs:
        return False, "No tags picked."

    elem_ids = [r.ElementId for r in refs]
    count, blocked = link_element_ids_to_view(document, elem_ids, cfg)
    msg = "Linked & synced {} tag(s) -> '{}' (Detail/Sheet/View Name/Description 1 updated).".format(
        count, get_elem_name(target_view)
    )
    if blocked:
        msg += "  SKIPPED {} tag(s) (changed in Central / edited by others) - see list: {}".format(
            len(blocked), "; ".join("ID {}: {}".format(b[0], b[1]) for b in blocked[:5]))
    return True, msg


def select_or_open_tag_view(document, ui_doc, element_id, owner_view_id):
    """If owner_view_id is not active, open that view; then select the tag (without zooming)."""
    try:
        if document.ActiveView is None or eid_val(document.ActiveView.Id) != eid_val(owner_view_id):
            host_view = document.GetElement(owner_view_id)
            if isinstance(host_view, View):
                ui_doc.ActiveView = host_view
        ids = System.Collections.Generic.List[ElementId]([element_id])
        ui_doc.Selection.SetElementIds(ids)
        return True, "Opened host view & highlighted tag {}.".format(eid_val(element_id))
    except Exception as ex:
        return False, "Could not open view / select tag: {}".format(ex)


# =============================================================================
# WPF WINDOW
# =============================================================================

class SmartCalloutWindow(forms.WPFWindow):
    def __init__(self, xaml_path, state=None):
        forms.WPFWindow.__init__(self, xaml_path)
        self.pending_action = None
        self.action_config = None
        self._state = state or {}

        self._sheet_map = build_view_sheet_map(doc)
        self._all_views = collect_linkable_views(doc, self._sheet_map)

        self._init_controls()
        self._wire_events()
        self._apply_view_filter()
        self._refresh_inspector_ui()

    def _get_preselected_generic_ids(self):
        ids = []
        for eid in uidoc.Selection.GetElementIds():
            el = doc.GetElement(eid)
            if is_generic_annotation_instance(el):
                ids.append(eid)
        return ids

    def _update_selection_banner(self):
        pre_sel = self._get_preselected_generic_ids()
        self.txtSelectionBanner.Text = (
            "Pre-selected in Revit: {} Generic Annotation tag(s) ready to link".format(len(pre_sel))
            if pre_sel else
            "Tip: Select tag(s) below or click 'Pick Placed Tag(s)' to link without re-drawing"
        )

    def _init_controls(self):
        av = doc.ActiveView
        av_type = "Sheet" if isinstance(av, ViewSheet) else VIEW_TYPE_LABELS.get(av.ViewType, str(av.ViewType))
        self.txtActiveViewInfo.Text = "Active View: [{}] {}".format(av_type, get_elem_name(av) if av else "-")

        self._update_selection_banner()

        # View type filter
        type_labels = sorted(set(v.ViewTypeLabel for v in self._all_views))
        self.cmbViewTypeFilter.Items.Clear()
        self.cmbViewTypeFilter.Items.Add("All Views")
        for tl in type_labels:
            self.cmbViewTypeFilter.Items.Add(tl)
        saved_vtf = self._state.get("view_type_filter", "All Views")
        vtf_idx = 0
        for i in range(self.cmbViewTypeFilter.Items.Count):
            if self.cmbViewTypeFilter.Items[i] == saved_vtf:
                vtf_idx = i
                break
        self.cmbViewTypeFilter.SelectedIndex = vtf_idx

        # Restore form fields (On Sheet Only & Trim Hyphen preset to True)
        self.txtSearch.Text = self._state.get("search", "")
        self.chkOnlyPlaced.IsChecked = bool(self._state.get("only_placed", True))
        self.chkShowUnlinked.IsChecked = bool(self._state.get("show_unlinked", True))
        if self._state.get("status"):
            self.txtStatusBar.Text = self._state["status"]

    def _wire_events(self):
        self.txtSearch.TextChanged += self._on_filter_changed
        self.cmbViewTypeFilter.SelectionChanged += self._on_filter_changed
        self.chkOnlyPlaced.Click += self._on_filter_changed
        self.chkShowUnlinked.Click += self._on_show_unlinked_changed

        self.btnPickAndLink.Click += self._on_pick_and_link
        self.btnLinkSelected.Click += self._on_link_selected
        self.btnSyncAll.Click += self._on_sync_all
        self.btnRefreshList.Click += self._on_sync_all
        self.btnSelectInRevit.Click += self._on_select_or_open_view
        self.lvLinked.SelectionChanged += self._on_linked_selection_changed
        self.lvLinked.MouseDoubleClick += self._on_select_or_open_view
        self.btnClose.Click += self._on_close

    def _save_state(self):
        vli = self.lvViews.SelectedItem
        li = self.lvLinked.SelectedItem
        return {
            "view_type_filter": self.cmbViewTypeFilter.SelectedItem or "All Views",
            "search": self.txtSearch.Text or "",
            "only_placed": bool(self.chkOnlyPlaced.IsChecked),
            "show_unlinked": bool(self.chkShowUnlinked.IsChecked),
            "selected_view_uid": vli.UniqueId if vli else self._state.get("selected_view_uid", ""),
            "selected_linked_id": li.ElementIdText if li else self._state.get("selected_linked_id", ""),
            "status": self.txtStatusBar.Text or "",
        }

    def _on_filter_changed(self, sender, args):
        self._apply_view_filter()

    def _on_show_unlinked_changed(self, sender, args):
        self._refresh_inspector_ui()

    def _apply_view_filter(self):
        q = (self.txtSearch.Text or "").strip().lower()
        vtype = self.cmbViewTypeFilter.SelectedItem or "All Views"
        only_placed = bool(self.chkOnlyPlaced.IsChecked)
        prev_uid = self._state.get("selected_view_uid", "")
        if self.lvViews.SelectedItem is not None:
            prev_uid = self.lvViews.SelectedItem.UniqueId

        filtered = []
        for item in self._all_views:
            if only_placed and not item.IsPlaced:
                continue
            if vtype != "All Views" and item.ViewTypeLabel != vtype:
                continue
            if q:
                hay = "{} {} {} {} {}".format(
                    item.ViewTypeLabel, item.ViewName, item.SheetNo, item.DetailNo, item.TitleOnSheet
                ).lower()
                if q not in hay:
                    continue
            filtered.append(item)

        self.lvViews.ItemsSource = filtered
        if filtered:
            sel_item = filtered[0]
            if prev_uid:
                for it in filtered:
                    if it.UniqueId == prev_uid:
                        sel_item = it
                        break
            self.lvViews.SelectedItem = sel_item

    def _refresh_inspector_ui(self):
        self._sheet_map = build_view_sheet_map(doc)
        show_unlinked = bool(self.chkShowUnlinked.IsChecked)
        items = collect_callout_instances(doc, include_unlinked=show_unlinked)
        rows = [LinkedInspectorItem(doc, inst, ld, self._sheet_map, trim_hyphen=TRIM_HYPHEN) for inst, ld in items]
        order = {"Missing View": 0, "Changed in Central": 1, "Out of Date": 2, "Unlinked": 3, "Synced": 4}
        rows.sort(key=lambda r: (order.get(r.Status, 9), r.TagSheet, r.PlacedIn))

        outdated = sum(1 for r in rows if r.Status == "Out of Date")
        missing = sum(1 for r in rows if r.Status == "Missing View")
        unlinked = sum(1 for r in rows if r.Status == "Unlinked")
        changed_c = sum(1 for r in rows if r.Status == "Changed in Central")
        self.lvLinked.ItemsSource = rows
        self.txtLinkedSummary.Text = (
            "CALLOUT TAGS ({})  |  Out of Date: {}  |  Missing View: {}  |  Unlinked: {}  |  Changed in Central: {}"
        ).format(len(rows), outdated, missing, unlinked, changed_c)

        prev_lid = self._state.get("selected_linked_id", "")
        if prev_lid and rows:
            for r in rows:
                if r.ElementIdText == prev_lid:
                    self.lvLinked.SelectedItem = r
                    break

    def _gather_config(self):
        vli = self.lvViews.SelectedItem
        if vli is None:
            forms.alert("Please select a Target View from the left list.", title="Smart Callout")
            return None
        return {
            "target_view": vli.View,
            "prefer_title": False,
        }

    def _on_pick_and_link(self, sender, args):
        cfg = self._gather_config()
        if cfg is None:
            return
        self.action_config = cfg
        self.pending_action = "pick_and_link"
        self._state = self._save_state()
        self.Close()

    def _on_link_selected(self, sender, args):
        cfg = self._gather_config()
        if cfg is None:
            return

        elem_ids = self._get_preselected_generic_ids()
        if not elem_ids and self.lvLinked.SelectedItem is not None:
            elem_ids = [self.lvLinked.SelectedItem.ElementId]

        if not elem_ids:
            forms.alert(
                "No callout tag selected.\n\nEither:\n"
                "1. Click 'Pick Placed Tag(s) in Revit & Link to View' to pick tags directly,\n"
                "2. Select a tag row in the bottom table, or\n"
                "3. Pre-select tag(s) in Revit before opening Smart Callout.",
                title="Smart Callout",
            )
            return

        try:
            linked_count, blocked = link_element_ids_to_view(doc, elem_ids, cfg)
        except Exception as ex:
            forms.alert("Error linking selected symbols:\n{}".format(ex), title="Smart Callout")
            return

        if blocked:
            forms.alert(
                "{} tag(s) were NOT changed:\n\n{}\n\n"
                "Synchronize with Central / Reload Latest, or ask the person editing them to "
                "Synchronize and relinquish, then try again.".format(len(blocked), "\n".join(blocked_lines(blocked))),
                title="Smart Callout - skipped tags")

        if linked_count == 0:
            if not blocked:
                forms.alert("None of the selected elements were Generic Annotation symbols.", title="Smart Callout")
            self._refresh_inspector_ui()
            return

        self._refresh_inspector_ui()
        self.txtStatusBar.Text = "Linked & updated {} tag(s) -> '{}' (Detail/Sheet/View Name/Description 1).".format(
            linked_count, get_elem_name(cfg["target_view"])
        )

    def _on_sync_all(self, sender, args):
        summary = sync_all_callouts(doc, use_transaction=True, trim_hyphen=TRIM_HYPHEN)
        self._sheet_map = build_view_sheet_map(doc)
        self._all_views = collect_linkable_views(doc, self._sheet_map)
        self._apply_view_filter()
        self._refresh_inspector_ui()

        msg = "Synced: {} updated, {} already up-to-date".format(
            summary["updated"], summary["unchanged"]
        )
        if summary["missing"]:
            msg += ", {} MISSING VIEW(S)".format(summary["missing"])
        if summary["blocked"]:
            msg += ", {} SKIPPED (changed in Central / edited by others)".format(len(summary["blocked"]))
        if summary["unlinked"]:
            msg += ", {} unlinked tag(s)".format(summary["unlinked"])
        self.txtStatusBar.Text = msg

        if summary["blocked"]:
            forms.alert(
                "{} tag(s) could not be updated:\n\n{}\n\n"
                "Synchronize with Central / Reload Latest, or ask the person editing them to "
                "Synchronize and relinquish, then run Sync again.".format(
                    len(summary["blocked"]), "\n".join(blocked_lines(summary["blocked"]))),
                title="Smart Callout - skipped tags")

        if summary["missing_details"]:
            lines = ["Some linked callouts point to deleted/missing views:"]
            for eid_int, tag_sheet, placed_in in summary["missing_details"][:15]:
                lines.append("  - ID {} | Sheet: {} | {}".format(eid_int, tag_sheet, placed_in))
            if len(summary["missing_details"]) > 15:
                lines.append("  ...and {} more (see table).".format(len(summary["missing_details"]) - 15))
            forms.alert("\n".join(lines), title="Missing Target Views")

    def _on_linked_selection_changed(self, sender, args):
        item = self.lvLinked.SelectedItem
        if item is None:
            return
        av = doc.ActiveView
        if av is not None and item.OwnerViewId is not None and eid_val(av.Id) == eid_val(item.OwnerViewId):
            try:
                ids = System.Collections.Generic.List[ElementId]([item.ElementId])
                uidoc.Selection.SetElementIds(ids)
                self._update_selection_banner()
                self.txtStatusBar.Text = "Highlighted tag {} in current view.".format(item.ElementIdText)
            except Exception as ex:
                self.txtStatusBar.Text = "Could not select tag: {}".format(ex)
        else:
            self.txtStatusBar.Text = (
                "Tag {} is in '{}' (Sheet: {}) — double-click or click 'Select / Open View' to open that view."
            ).format(item.ElementIdText, item.PlacedIn, item.TagSheet)

    def _on_select_or_open_view(self, sender, args):
        item = self.lvLinked.SelectedItem
        if item is None:
            return
        av = doc.ActiveView
        if av is not None and item.OwnerViewId is not None and eid_val(av.Id) == eid_val(item.OwnerViewId):
            try:
                ids = System.Collections.Generic.List[ElementId]([item.ElementId])
                uidoc.Selection.SetElementIds(ids)
                self._update_selection_banner()
                self.txtStatusBar.Text = "Selected & highlighted tag {} in current view.".format(item.ElementIdText)
            except Exception as ex:
                self.txtStatusBar.Text = "Could not select tag: {}".format(ex)
            return

        if item.OwnerViewId is None or eid_val(item.OwnerViewId) < 0:
            self.txtStatusBar.Text = "Could not determine host view for tag {}.".format(item.ElementIdText)
            return

        self.action_config = {
            "element_id": item.ElementId,
            "owner_view_id": item.OwnerViewId,
        }
        self.pending_action = "open_view"
        self._state = self._save_state()
        self._state["selected_linked_id"] = item.ElementIdText
        self.Close()

    def _on_close(self, sender, args):
        self.pending_action = None
        self.Close()


# =============================================================================
# ENTRY POINT
# =============================================================================

def main():
    if doc.IsFamilyDocument:
        forms.alert("Please run Smart Callout inside a Revit Project (.rvt), not a Family file.", title="Smart Callout")
        return

    # Shift+Click: instant 1-click Sync All across entire project
    if globals().get("__shiftclick__", False):
        summary = sync_all_callouts(doc, use_transaction=True)
        if summary["total"] == 0 and summary["unlinked"] == 0:
            forms.alert("No Smart Callout symbols found in this project yet.", title="Smart Callout Sync")
        else:
            msg = "Smart Callout Sync Complete:\n\n"
            msg += "  Total Linked Callouts : {}\n".format(summary["total"])
            msg += "  Updated               : {}\n".format(summary["updated"])
            msg += "  Already Up-to-Date    : {}\n".format(summary["unchanged"])
            if summary["unlinked"]:
                msg += "  Unlinked Callout Tags : {}\n".format(summary["unlinked"])
            if summary["missing"]:
                msg += "\n  Missing Target View: {}\n".format(summary["missing"])
                for eid_int, tag_sheet, placed_in in summary["missing_details"][:10]:
                    msg += "    - ID {} | Sheet: {} | {}\n".format(eid_int, tag_sheet, placed_in)
            if summary["blocked"]:
                msg += "\n  SKIPPED (changed in Central / edited by others): {}\n".format(len(summary["blocked"]))
                msg += "\n".join(blocked_lines(summary["blocked"], 8)) + "\n"
                msg += "  -> Synchronize with Central, then run Sync again.\n"
            forms.alert(msg, title="Smart Callout Sync")
        return

    xaml_path = os.path.join(os.path.dirname(__file__), "ui.xaml")
    state = {}

    while True:
        win = SmartCalloutWindow(xaml_path, state=state)
        win.ShowDialog()

        if win.pending_action == "pick_and_link" and win.action_config is not None:
            state = win._state
            _, msg = pick_and_link_tags_in_revit(doc, uidoc, win.action_config)
            state["status"] = msg
            continue
        elif win.pending_action == "open_view" and win.action_config is not None:
            state = win._state
            _, msg = select_or_open_tag_view(
                doc, uidoc,
                win.action_config["element_id"],
                win.action_config["owner_view_id"],
            )
            state["status"] = msg
            continue
        break


if __name__ == "__main__":
    main()
