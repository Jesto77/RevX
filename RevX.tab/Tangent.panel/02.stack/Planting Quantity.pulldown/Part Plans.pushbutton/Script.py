# -*- coding: utf-8 -*-
__title__ = "Planting Quantity\n(Selected Plans)"
__author__ = "Jesto Joy"
__doc__ = ("Same as Planting Quantity, but you first PICK the floor plan(s): "
           "only PLANTING filled regions in the selected plans are calculated, and "
           "PQ is COMBINED across all selected plans per filled region type. "
           "1) Copies each TAGGED PLANTING Filled Region's Area into Planting Area. "
           "2) Planting Quantity = round(Planting Area x Planting Density). "
           "3) PQ = round(total TAGGED Planting Area per view+type) x Planting Density. "
           "Untagged regions get PQ too, but Planting Area and Planting Quantity = 0.")

import math
from collections import OrderedDict
from pyrevit import revit, DB, forms, script

doc = revit.doc

AREA_PARAM = "Planting Area"          # instance (filled automatically)
DENSITY_PARAM = "Planting Density"    # type (filled manually)
QTY_PARAM = "Planting Quantity"       # instance (filled by formula)
PQ_PARAM = "PQ"                       # instance
TYPE_COMMENTS_VALUE = "PLANTING"


def type_name(t):
    p = t.get_Parameter(DB.BuiltInParameter.SYMBOL_NAME_PARAM)
    if p and p.HasValue:
        return p.AsString()
    return DB.Element.Name.__get__(t)


def type_comments(t):
    p = t.get_Parameter(DB.BuiltInParameter.ALL_MODEL_TYPE_COMMENTS)
    if p and p.HasValue:
        return (p.AsString() or "").strip()
    return ""


def to_sqm(val):
    try:
        return DB.UnitUtils.ConvertFromInternalUnits(
            val, DB.UnitTypeId.SquareMeters)
    except Exception:
        return DB.UnitUtils.ConvertFromInternalUnits(
            val, DB.DisplayUnitType.DUT_SQUARE_METERS)


def is_area_param(p):
    try:
        return p.Definition.GetDataType() == DB.SpecTypeId.Area
    except Exception:
        try:
            return p.Definition.ParameterType == DB.ParameterType.Area
        except Exception:
            return False


def num_value(p):
    """Numeric value of a parameter (area params returned in sq m)."""
    if p is None or not p.HasValue:
        return None
    if p.StorageType == DB.StorageType.Integer:
        return float(p.AsInteger())
    if p.StorageType == DB.StorageType.Double:
        val = p.AsDouble()
        return to_sqm(val) if is_area_param(p) else val
    return None


def set_num(p, value):
    if p is None or p.IsReadOnly:
        return False
    if p.StorageType == DB.StorageType.Integer:
        return p.Set(int(value))
    if p.StorageType == DB.StorageType.Double:
        return p.Set(float(value))
    if p.StorageType == DB.StorageType.String:
        return p.Set(str(value))
    return False


def set_area(p, sqm_value, internal_value):
    """Write the area; Area-type params take internal units, others sq m."""
    if p is None or p.IsReadOnly:
        return False
    if p.StorageType == DB.StorageType.Double:
        return p.Set(internal_value if is_area_param(p) else sqm_value)
    if p.StorageType == DB.StorageType.Integer:
        return p.Set(int(round_half_up(sqm_value)))
    return False


def round_half_up(x):
    return int(math.floor(x + 0.5))


def get_tagged_keys():
    """Set of (view id, element id) for every element that has a tag in its view."""
    keys = set()
    tags = (DB.FilteredElementCollector(doc)
            .OfClass(DB.IndependentTag)
            .WhereElementIsNotElementType()
            .ToElements())
    for tg in tags:
        vid = str(tg.OwnerViewId)
        ids = []
        try:                                    # Revit 2022+
            ids = list(tg.GetTaggedLocalElementIds())
        except Exception:
            try:
                el = tg.GetTaggedLocalElement()  # older versions
                if el is not None:
                    ids = [el.Id]
            except Exception:
                pass
        for eid in ids:
            keys.add((vid, str(eid)))
    return keys


# ---- collect PLANTING filled regions in the whole project (TAGGED only) ----
tagged_keys = get_tagged_keys()

regions = (DB.FilteredElementCollector(doc)
           .OfClass(DB.FilledRegion)
           .WhereElementIsNotElementType()
           .ToElements())

# ---- choose the floor plan(s): only plans that contain PLANTING regions ----
planting_frs = []                  # (filled region, its type, its view)
plan_counts = OrderedDict()        # view id str -> [view, count]
for fr in regions:
    t = doc.GetElement(fr.GetTypeId())
    if t is None or type_comments(t).upper() != TYPE_COMMENTS_VALUE:
        continue
    view = doc.GetElement(fr.OwnerViewId)
    if view is None:
        continue
    planting_frs.append((fr, t, view))
    if isinstance(view, DB.ViewPlan) and not view.IsTemplate:
        plan_counts.setdefault(str(view.Id), [view, 0])[1] += 1

if not plan_counts:
    forms.alert("No floor plans contain Filled Regions whose type "
                "Comments = '{}'.".format(TYPE_COMMENTS_VALUE),
                exitscript=True)

name_use = {}
for vid, (v, n) in plan_counts.items():
    name_use[v.Name] = name_use.get(v.Name, 0) + 1

labels = OrderedDict()             # label -> view id str
for vid, (v, n) in sorted(plan_counts.items(),
                          key=lambda kv: kv[1][0].Name.lower()):
    label = "{}   ({} planting region{})".format(
        v.Name, n, "" if n == 1 else "s")
    if name_use[v.Name] > 1:       # same plan name used twice
        label = "{} [ID {}]".format(label, vid)
    labels[label] = vid

chosen_labels = forms.SelectFromList.show(
    list(labels.keys()),
    title="Select Floor Plan(s) to calculate Planting Quantity",
    button_name="Calculate",
    multiselect=True,
)
if not chosen_labels:
    script.exit()
selected_view_ids = set(labels[l] for l in chosen_labels)
selected_view_names = [plan_counts[v][0].Name for v in selected_view_ids]

groups = OrderedDict()   # type id -> dict (COMBINED over the selected plans)
for fr, t, view in planting_frs:
    if str(fr.OwnerViewId) not in selected_view_ids:
        continue
    key = str(t.Id)
    g = groups.setdefault(key, {"type": t, "views": set(),
                                "tagged": [], "untagged": []})
    g["views"].add(view.Name)
    if (str(fr.OwnerViewId), str(fr.Id)) in tagged_keys:
        g["tagged"].append(fr)
    else:
        g["untagged"].append(fr)

if not groups:
    forms.alert("No Filled Regions found whose type Comments = '{}'."
                .format(TYPE_COMMENTS_VALUE), exitscript=True)

report = []
skipped = []
zeroed = 0
zero_fail = 0
with revit.Transaction("Planting Quantity"):
    for key, g in groups.items():
        g["view"] = ", ".join(sorted(g["views"]))
        # untagged regions: always reset Planting Area and Quantity to 0
        for fr in g["untagged"]:
            for pname in (AREA_PARAM, QTY_PARAM):
                if not set_num(fr.LookupParameter(pname), 0):
                    zero_fail += 1
        zeroed += len(g["untagged"])

        if not g["tagged"]:
            for fr in g["untagged"]:      # no total to base PQ on
                if not set_num(fr.LookupParameter(PQ_PARAM), 0):
                    zero_fail += 1
            skipped.append("{} [{}] : no tagged regions - nothing calculated (untagged set to 0)"
                           .format(type_name(g["type"]), g["view"]))
            continue
        t = g["type"]
        name = type_name(t)
        dens = num_value(t.LookupParameter(DENSITY_PARAM))

        total_area = 0.0
        area_fail = 0
        qty_fail = 0
        # Step 1 + 2: per-region Planting Area and Planting Quantity
        for fr in g["tagged"]:
            ap = fr.get_Parameter(DB.BuiltInParameter.HOST_AREA_COMPUTED)
            if ap is None or not ap.HasValue:
                area_fail += 1
                continue
            internal = ap.AsDouble()
            sqm = to_sqm(internal)
            total_area += sqm
            if not set_area(fr.LookupParameter(AREA_PARAM), sqm, internal):
                area_fail += 1
            if dens is not None:
                qty = round_half_up(sqm * dens)
                if not set_num(fr.LookupParameter(QTY_PARAM), qty):
                    qty_fail += 1

        if dens is None:
            skipped.append("{} [{}] : '{}' type parameter missing/empty - "
                           "Planting Area copied, Planting Quantity and PQ "
                           "not filled".format(name, g["view"], DENSITY_PARAM))
            report.append((g["view"], name, len(g["tagged"]), total_area,
                           round_half_up(total_area), "-", "-", area_fail,
                           "-"))
            continue

        # Step 3: PQ = rounded TOTAL area of this type over ALL selected
        # plans x density
        rounded_total = round_half_up(total_area)
        pq = round_half_up(rounded_total * dens)
        pq_fail = 0
        # PQ goes on tagged AND untagged regions of this type in the selected plans
        for fr in g["tagged"] + g["untagged"]:
            if not set_num(fr.LookupParameter(PQ_PARAM), pq):
                pq_fail += 1
        report.append((g["view"], name, len(g["tagged"]), total_area,
                       rounded_total, dens, pq, area_fail,
                       qty_fail + pq_fail))

out = script.get_output()
out.print_md("## Planting Quantity - TAGGED PLANTING filled regions")
out.print_md("**Plans calculated:** " + ", ".join(sorted(selected_view_names)))
rows = [[v, n, c, "{:.3f}".format(a), ta, d, pq, af, f] for
        (v, n, c, a, ta, d, pq, af, f) in report]
if rows:
    out.print_table(rows, columns=["Plans (combined)", "Type", "Count",
                                   "Total area (exact)",
                                   "Total area (rounded)", "Density", "PQ",
                                   "Area copy failed",
                                   "Qty/PQ write failed"])
for s in skipped:
    out.print_md("**Skipped:** " + s)
if zeroed:
    out.print_md("_{} untagged PLANTING filled region(s): Planting Area and "
                 "Planting Quantity set to 0, PQ filled ({} write failure(s))._"
                 .format(zeroed, zero_fail))