# -*- coding: utf-8 -*-
"""
Export & Merge DWG (one button)
For each selected plan view: makes one temporary Hidden Line copy of the
view, swaps shape-edited elements for flat copies, greys everything and
exports a single DWG with links merged in. Because everything is in ONE
view, Revit removes whatever is covered by the surface above it. Temporary
views and copies are deleted afterwards.
Author: Jesto Joy
"""

from pyrevit import revit, DB, forms, script
from System.Collections.Generic import List
import clr
import os
import traceback

doc = revit.doc
app = doc.Application
output = script.get_output()

# -----------------------------------------------------------------------------
# CONFIG
# -----------------------------------------------------------------------------

PATTERN_CATEGORIES = [
    DB.BuiltInCategory.OST_Floors,
    DB.BuiltInCategory.OST_Roofs,
    DB.BuiltInCategory.OST_Stairs,
]

try:
    PATTERN_CATEGORIES.append(DB.BuiltInCategory.OST_Toposolid)
except Exception:
    pass

try:
    PATTERN_CATEGORIES.append(DB.BuiltInCategory.OST_Topography)
except Exception:
    pass

EXPORT_SETUP_NAME = None

TEMP_PAT_SUFFIX = "_TMP_PAT"

GREY_RGB = (128, 128, 128)   # change this to lighten/darken the grey

# Set to True to force all elements, categories, and subcategories to export as grey.
APPLY_GREY_OVERRIDE = True

# Marker written to every flat-copy element's Comments parameter, and used
# to find/remove any of our temp views or copies left behind by a prior
# run that didn't clean up properly (crash, cancel, older script version).
COPY_MARKER = "RevX_DWG_TEMP_COPY"


# -----------------------------------------------------------------------------
# COMPATIBILITY
# -----------------------------------------------------------------------------

def eid_val(eid):
    try:
        return eid.Value
    except AttributeError:
        return eid.IntegerValue


# -----------------------------------------------------------------------------
# HELPERS - SHAPE EDITOR
# -----------------------------------------------------------------------------

def get_element_shape_editor(el):
    try:
        editor = el.SlabShapeEditor
        if editor is not None:
            return editor
    except AttributeError:
        pass
    except Exception:
        pass

    try:
        editor = el.GetSlabShapeEditor()
        if editor is not None:
            return editor
    except AttributeError:
        pass
    except Exception:
        pass

    return None


def is_shape_edited(el):
    editor = get_element_shape_editor(el)
    if editor is not None:
        try:
            return editor.IsEnabled
        except Exception:
            pass
    return False


# -----------------------------------------------------------------------------
# HELPERS - VIEW RANGE
# -----------------------------------------------------------------------------

def get_min_z_of_copies(document, copy_ids):
    min_z = 0.0
    for c_id in copy_ids:
        try:
            el = document.GetElement(c_id)
            if el is None:
                continue
            bb = el.get_BoundingBox(None)
            if bb is not None and bb.Min.Z < min_z:
                min_z = bb.Min.Z
        except Exception:
            pass
    return min_z


def extend_pat_view_range(view, min_z):
    try:
        vr = view.GetViewRange()
        rel = min_z - view.GenLevel.ProjectElevation - 1.0
        if rel >= vr.GetOffset(DB.PlanViewPlane.BottomClipPlane):
            return
        depth = vr.GetOffset(DB.PlanViewPlane.ViewDepthPlane)
        vr.SetOffset(DB.PlanViewPlane.BottomClipPlane, rel)
        vr.SetOffset(DB.PlanViewPlane.ViewDepthPlane, min(depth, rel - 1.0))
        view.SetViewRange(vr)
    except Exception:
        pass


# -----------------------------------------------------------------------------
# HELPERS - GREY OVERRIDE & HATCH PATTERN REMOVAL
# -----------------------------------------------------------------------------

def build_grey_override():
    grey = DB.Color(GREY_RGB[0], GREY_RGB[1], GREY_RGB[2])
    ogs = DB.OverrideGraphicSettings()

    # 0. Force Halftone
    try:
        ogs.SetHalftone(True)
    except Exception:
        pass

    # 1. Force all projection lines and cut lines to grey
    try:
        ogs.SetProjectionLineColor(grey)
    except Exception:
        pass
    try:
        ogs.SetCutLineColor(grey)
    except Exception:
        pass

    # 2. Set foreground & background pattern colors to grey if patterns exist
    try:
        ogs.SetSurfaceForegroundPatternColor(grey)
    except Exception:
        pass
    try:
        ogs.SetSurfaceBackgroundPatternColor(grey)
    except Exception:
        pass
    try:
        ogs.SetCutForegroundPatternColor(grey)
    except Exception:
        pass
    try:
        ogs.SetCutBackgroundPatternColor(grey)
    except Exception:
        pass

    # 3. Clear Pattern IDs (removes solid fills and hatches)
    try:
        ogs.SetSurfaceForegroundPatternId(DB.ElementId.InvalidElementId)
    except Exception:
        pass
    try:
        ogs.SetSurfaceBackgroundPatternId(DB.ElementId.InvalidElementId)
    except Exception:
        pass
    try:
        ogs.SetCutForegroundPatternId(DB.ElementId.InvalidElementId)
    except Exception:
        pass
    try:
        ogs.SetCutBackgroundPatternId(DB.ElementId.InvalidElementId)
    except Exception:
        pass

    # 4. Completely disable and turn off visibility for ALL hatch/solid fill patterns
    try:
        ogs.SetSurfaceForegroundPatternVisible(False)
    except Exception:
        pass
    try:
        ogs.SetSurfaceBackgroundPatternVisible(False)
    except Exception:
        pass
    try:
        ogs.SetCutForegroundPatternVisible(False)
    except Exception:
        pass
    try:
        ogs.SetCutBackgroundPatternVisible(False)
    except Exception:
        pass

    return ogs


RAILING_CATEGORY_NAMES = [
    "OST_StairsRailing",
    "OST_Railings",
    "OST_StairsRailingBaluster",
    "OST_StairsRailingCut",
    "OST_RailingSystemTopRail",
    "OST_RailingSystemHandRail",
    "OST_RailingSystemTermination",
    "OST_RailingSystemSupport",
    "OST_RailingSystemTransition",
    "OST_RailingSystemBracket",
    "OST_RailingSystemPanel",
    "OST_RailingSystemSegment",
]


def strip_railing_hatches(view, document, ogs):
    """Explicitly targets all Railing categories, subcategories, and element instances 
    to remove solid fills/hatches and force clear wireframe lines."""
    for name in RAILING_CATEGORY_NAMES:
        try:
            if not hasattr(DB.BuiltInCategory, name):
                continue
            bic = getattr(DB.BuiltInCategory, name)
            cat = get_category(document, bic)
            if cat:
                if cat.get_AllowsVisibilityControl(view):
                    view.SetCategoryOverrides(cat.Id, ogs)
                subcats = cat.SubCategories
                if subcats:
                    for subcat in subcats:
                        try:
                            if subcat.get_AllowsVisibilityControl(view):
                                view.SetCategoryOverrides(subcat.Id, ogs)
                        except Exception:
                            pass

            # Apply direct element overrides to all Railing element instances in the view
            try:
                collector = DB.FilteredElementCollector(document, view.Id)\
                              .OfCategoryId(bic)\
                              .WhereElementIsNotElementType()
                for el in collector:
                    try:
                        view.SetElementOverrides(el.Id, ogs)
                    except Exception:
                        pass
            except Exception:
                pass
        except Exception:
            pass


def apply_grey_override_to_all_categories_and_subcategories(view, document, ogs):
    """Iterates through every Category AND Subcategory in the project (e.g. Stair Treads, 
    Railing Balusters, Line Styles) to ensure no subcomponent defaults to white."""
    for cat in document.Settings.Categories:
        # Override parent category
        try:
            if cat.get_AllowsVisibilityControl(view):
                view.SetCategoryOverrides(cat.Id, ogs)
        except Exception:
            pass

        # Override all subcategories (Stairs:Treads, Railings:Balusters, Lines:<Thin Lines>, etc.)
        try:
            subcats = cat.SubCategories
            if subcats:
                for subcat in subcats:
                    try:
                        if subcat.get_AllowsVisibilityControl(view):
                            view.SetCategoryOverrides(subcat.Id, ogs)
                    except Exception:
                        pass
        except Exception:
            pass

    # Strip hatches explicitly from all Railing elements and subcategories
    strip_railing_hatches(view, document, ogs)

    # Force all Revit Link instances and CAD Import instances in the view to grey
    apply_grey_override_to_links_and_imports(view, document, ogs)


def apply_grey_override_to_links_and_imports(view, document, ogs):
    """Ensures all Revit Link instances and CAD Import instances in the view 
    are explicitly forced to By Host View and overridden with grey graphics."""
    
    # 1. Overriding Revit Link Instances
    try:
        link_collector = DB.FilteredElementCollector(document, view.Id)\
                           .OfCategory(DB.BuiltInCategory.OST_RvtLinks)\
                           .WhereElementIsNotElementType()
        for link_inst in link_collector:
            # Set Link Visibility to By Host View if possible
            try:
                if hasattr(DB, "RevitLinkGraphicsSettings") and hasattr(DB, "LinkVisibility"):
                    link_settings = DB.RevitLinkGraphicsSettings()
                    link_settings.LinkVisibilityType = DB.LinkVisibility.ByHostView
                    view.SetLinkOverrides(link_inst.Id, link_settings)
            except Exception:
                pass
            
            # Direct element override on the link instance
            try:
                view.SetElementOverrides(link_inst.Id, ogs)
            except Exception:
                pass
    except Exception:
        pass

    # 2. Overriding CAD / DWG Import Instances
    try:
        import_collector = DB.FilteredElementCollector(document, view.Id)\
                             .OfCategory(DB.BuiltInCategory.OST_ImportObjectStyles)\
                             .WhereElementIsNotElementType()
        for imp_inst in import_collector:
            try:
                view.SetElementOverrides(imp_inst.Id, ogs)
            except Exception:
                pass
    except Exception:
        pass

    try:
        if hasattr(DB, "ImportInstance"):
            import_cls_collector = DB.FilteredElementCollector(document, view.Id)\
                                     .OfClass(clr.GetClrType(DB.ImportInstance))\
                                     .WhereElementIsNotElementType()
            for imp_inst in import_cls_collector:
                try:
                    view.SetElementOverrides(imp_inst.Id, ogs)
                except Exception:
                    pass
    except Exception:
        pass


# -----------------------------------------------------------------------------
# HELPERS - FILE / EXPORT (shared by both the per-view export and the merge)
# -----------------------------------------------------------------------------

def safe_filename(name):
    bad = '\\/:*?"<>|'
    for ch in bad:
        name = name.replace(ch, "_")
    return name.strip()


def safe_delete(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def list_dwgs(folder):
    try:
        return set([f for f in os.listdir(folder) if f.lower().endswith(".dwg")])
    except Exception:
        return set()


def get_newest_new_dwg(folder, before_files):
    after_files = list_dwgs(folder)
    new_files   = list(after_files - before_files)
    if not new_files:
        return None
    paths = [os.path.join(folder, f) for f in new_files]
    paths.sort(key=lambda x: os.path.getmtime(x), reverse=True)
    return paths[0]


def get_export_options(document, setup_name=None):
    if setup_name:
        try:
            names = [s.Name for s in
                     DB.FilteredElementCollector(document)
                       .OfClass(DB.ExportDWGSettings)]
            if setup_name in names:
                opts = DB.DWGExportOptions.GetPredefinedOptions(
                    document, setup_name)
            else:
                opts = DB.DWGExportOptions()
        except Exception:
            opts = DB.DWGExportOptions()
    else:
        opts = DB.DWGExportOptions()

    opts.MergedViews = True

    # Use true/RGB color so the grey overrides come through as-drawn
    try:
        opts.Colors = DB.ExportColorMode.TrueColorPerView
    except Exception:
        pass

    return opts


# -----------------------------------------------------------------------------
# HELPERS - CATEGORIES / VIEWS
# -----------------------------------------------------------------------------

def get_category(document, bic):
    try:
        return DB.Category.GetCategory(document, bic)
    except Exception:
        return None


def collect_categories(document, view, category_type):
    cats = []
    for c in document.Settings.Categories:
        try:
            if (c.CategoryType == category_type
                    and c.get_AllowsVisibilityControl(view)):
                cats.append(c)
        except Exception:
            pass
    return cats


UNWANTED_CATEGORY_NAMES = [
    "OST_ModelText",
    "OST_FilledRegion",
    "OST_DetailComponents",
]


def hide_unwanted_categories(view, document):
    for name in UNWANTED_CATEGORY_NAMES:
        try:
            if hasattr(DB.BuiltInCategory, name):
                bic = getattr(DB.BuiltInCategory, name)
                cat = get_category(document, bic)
                if cat and cat.get_AllowsVisibilityControl(view):
                    view.SetCategoryHidden(cat.Id, True)
        except Exception:
            pass



def duplicate_view(view, new_name):
    new_id   = view.Duplicate(DB.ViewDuplicateOption.Duplicate)
    new_view = doc.GetElement(new_id)

    test_name = new_name
    i = 1
    while True:
        try:
            new_view.Name = test_name
            break
        except Exception:
            i += 1
            test_name = "{}_{}".format(new_name, i)
    return new_view


def detach_view_template(view):
    try:
        view.ViewTemplateId = DB.ElementId.InvalidElementId
    except Exception:
        pass


def prepare_overlay_view(source_view, target_view):
    try:
        target_view.Scale = source_view.Scale
    except Exception:
        pass

    try:
        target_view.CropBoxActive = source_view.CropBoxActive
    except Exception:
        pass

    try:
        target_view.CropBox = source_view.CropBox
    except Exception:
        pass

    try:
        target_view.CropBoxVisible = False
    except Exception:
        pass

    try:
        p = target_view.get_Parameter(
            DB.BuiltInParameter.VIEWER_ANNOTATION_CROP_ACTIVE)
        if p and not p.IsReadOnly:
            p.Set(0)
    except Exception:
        pass


def force_hidden_line(view):
    """Solid surfaces must hide everything below them."""
    view.DisplayStyle = DB.DisplayStyle.HLR
    try:
        p = view.get_Parameter(DB.BuiltInParameter.VIEW_SHOW_HIDDEN_LINES)
        if p and not p.IsReadOnly:
            p.Set(0)    # none - no dashed lines for covered elements
    except Exception:
        pass
    try:
        view.SetUnderlayBaseLevel(DB.ElementId.InvalidElementId)
    except Exception:
        pass


def hide_categories(view, categories):
    for cat in categories:
        try:
            view.SetCategoryHidden(cat.Id, True)
        except Exception:
            pass


def hide_categories_by_ids(view, ids_to_hide, categories):
    for cat in categories:
        try:
            if eid_val(cat.Id) in ids_to_hide:
                view.SetCategoryHidden(cat.Id, True)
        except Exception:
            pass


def validate_pattern_categories(document, bic_list):
    valid       = []
    pattern_ids = set()
    for bic in bic_list:
        cat = get_category(document, bic)
        if cat is not None:
            valid.append(cat)
            pattern_ids.add(eid_val(cat.Id))
    return valid, pattern_ids


# -----------------------------------------------------------------------------
# HELPERS - EXPORT
# -----------------------------------------------------------------------------

def export_views_raw(document, folder, export_name, candidate_names, view_ids, options):
    for name in [export_name] + list(candidate_names):
        safe_delete(os.path.join(folder, safe_filename(name) + ".dwg"))

    before = list_dwgs(folder)

    ids = List[DB.ElementId]()
    for vid in view_ids:
        ids.Add(vid)

    export_ok = document.Export(folder, export_name, ids, options)

    after      = list_dwgs(folder)
    new_files  = sorted(after - before)
    return [os.path.join(folder, f) for f in new_files], export_ok


# -----------------------------------------------------------------------------
# HELPERS - VERIFY COPIES
# -----------------------------------------------------------------------------

def verify_and_hide_originals(document, pat_view, copied_elements_map, flat_copies):
    safe_to_hide  = List[DB.ElementId]()
    unsafe_copies = []

    for orig_id, c_id in copied_elements_map:
        if c_id not in flat_copies:
            unsafe_copies.append(c_id)
            continue

        copied_el = document.GetElement(c_id)
        if copied_el is None:
            unsafe_copies.append(c_id)
            continue

        try:
            bb = copied_el.get_BoundingBox(pat_view)
            if bb is not None:
                safe_to_hide.Add(orig_id)
            else:
                unsafe_copies.append(c_id)
        except Exception:
            unsafe_copies.append(c_id)

    if safe_to_hide.Count > 0:
        try:
            pat_view.HideElements(safe_to_hide)
        except Exception:
            pass

    return unsafe_copies


# -----------------------------------------------------------------------------
# MAIN
# -----------------------------------------------------------------------------

def main():
    pattern_cats, pattern_ids = validate_pattern_categories(
        doc, PATTERN_CATEGORIES)
    if not pattern_cats:
        output.print_md("**Stopped:** none of the pattern categories "
                         "(Floors/Roofs/Stairs/Toposolid/Topography) "
                         "resolved to a valid Category in this document/version.")
        return

    selected_views = forms.select_views(
        title="Select plan views to export as DWG",
        filterfunc=lambda v: isinstance(v, DB.ViewPlan) and not v.IsTemplate
    )

    if not selected_views:
        output.print_md("**Stopped:** no views were selected.")
        return

    folder = forms.pick_folder(title="Choose export folder")
    if not folder:
        output.print_md("**Stopped:** no export folder was chosen.")
        return

    options  = get_export_options(doc, EXPORT_SETUP_NAME)
    grey_ogs = build_grey_override()

    for source_view in selected_views:
        base_name = safe_filename(source_view.Name)

        flat_copies         = []
        copied_elements_map = []
        temp_ids            = []

        try:
            with revit.Transaction(
                    "Create temp export views: " + source_view.Name):

                # ONE VIEW for everything, so covered lines are removed
                pat_view = duplicate_view(
                    source_view, source_view.Name + TEMP_PAT_SUFFIX)
                detach_view_template(pat_view)
                prepare_overlay_view(source_view, pat_view)
                force_hidden_line(pat_view)
                try:
                    pat_view.DetailLevel = DB.ViewDetailLevel.Fine
                except Exception:
                    pass

                anno_cats = collect_categories(
                    doc, pat_view, DB.CategoryType.Annotation)
                hide_categories(pat_view, anno_cats)
                hide_unwanted_categories(pat_view, doc)

                # GREY & PATTERN REMOVAL OVERRIDE - Applies to ALL Categories AND Subcategories
                if APPLY_GREY_OVERRIDE:
                    apply_grey_override_to_all_categories_and_subcategories(pat_view, doc, grey_ogs)

                # SCAN & COPY SHAPE-EDITED ELEMENTS
                for cat in pattern_cats:
                    try:
                        collector = (
                            DB.FilteredElementCollector(doc, source_view.Id)
                              .OfCategoryId(cat.Id)
                              .WhereElementIsNotElementType()
                        )
                        for el in collector:
                            if is_shape_edited(el):
                                try:
                                    ids_to_copy = List[DB.ElementId]()
                                    ids_to_copy.Add(el.Id)
                                    copied_ids = \
                                        DB.ElementTransformUtils.CopyElements(
                                            doc, ids_to_copy, DB.XYZ.Zero)
                                    for c_id in copied_ids:
                                        copied_elements_map.append(
                                            (el.Id, c_id))
                                except Exception:
                                    pass
                    except Exception:
                        pass

                # REGENERATE AFTER ALL COPIES
                if copied_elements_map:
                    try:
                        doc.Regenerate()
                    except Exception:
                        pass

                    # RESET SLAB SHAPE ON COPIES
                    for orig_id, c_id in copied_elements_map:
                        try:
                            copied_el = doc.GetElement(c_id)
                            if copied_el is None:
                                continue

                            editor = get_element_shape_editor(copied_el)
                            if editor is not None:
                                editor.ResetSlabShape()
                                flat_copies.append(c_id)
                        except Exception:
                            pass

                    # EXTEND VIEW RANGE IF COPIES BELOW LEVEL
                    if flat_copies:
                        min_z = get_min_z_of_copies(doc, flat_copies)
                        extend_pat_view_range(pat_view, min_z)
                        try:
                            doc.Regenerate()
                        except Exception:
                            pass

                    # VERIFY COPIES VISIBLE THEN HIDE ORIGINALS
                    unsafe_copies = verify_and_hide_originals(
                        doc, pat_view, copied_elements_map, flat_copies)

                    # DELETE UNSAFE COPIES
                    for c_id in unsafe_copies:
                        try:
                            doc.Delete(c_id)
                            if c_id in flat_copies:
                                flat_copies.remove(c_id)
                        except Exception:
                            pass

                doc.Regenerate()

                temp_ids = [pat_view.Id] + flat_copies

            # EXPORT - MergedViews=True keeps linked models inside the DWG
            raw_paths, export_ok = export_views_raw(
                doc, folder, base_name, [pat_view.Name], [pat_view.Id], options)

            if not raw_paths:
                output.print_md(
                    "**{}**: Export() returned {} but no DWG file was found "
                    "in `{}` afterward.".format(
                        source_view.Name, export_ok, folder))
                continue

            final_target = os.path.join(folder, base_name + ".dwg")
            if len(raw_paths) == 1 and raw_paths[0] != final_target:
                os.rename(raw_paths[0], final_target)
                raw_paths = [final_target]

            for p in raw_paths:
                output.print_md("**{}**: exported `{}`".format(
                    source_view.Name, p))

        except Exception:
            output.print_md("**{}**: FAILED —".format(source_view.Name))
            output.print_code(traceback.format_exc())

        finally:
            all_to_delete = list(temp_ids) + [
                c_id for _, c_id in copied_elements_map
                if c_id not in flat_copies
            ]

            if all_to_delete:
                with revit.Transaction(
                        "Delete temp export objects: " + source_view.Name):
                    for eid in all_to_delete:
                        try:
                            doc.Delete(eid)
                        except Exception:
                            pass


main()