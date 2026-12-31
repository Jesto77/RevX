# -*- coding: utf-8 -*-
"""Set the edit points of floors / toposolids from the surrounding elements' edges.

1. Pick the SOURCE floors / toposolids (the outside ones), Finish.
2. Pick the floors / toposolids to EDIT (the inside ones), Finish.
3. Type the offset in mm: +25 above the source edge, -25 below, 0 flush.
"""

import math
import clr
clr.AddReference("System.Windows.Forms")
from System.Windows.Forms import Control, Keys
from System.Collections.Generic import List
from pyrevit import revit, DB, forms, script
from Autodesk.Revit.UI.Selection import ISelectionFilter, ObjectType
from Autodesk.Revit.Exceptions import OperationCanceledException

doc = revit.doc
uidoc = revit.uidoc

# A point this close (in plan) to a source edge takes that edge's height.
# Points farther away are graded between those that do.
SEARCH_MM = 300.0
# Points of different edited elements this close in plan are treated as one
JOIN_MM = 50.0
# Source edges this much farther than the closest one are also considered
SPREAD_MM = 100.0
# Smoothing may move a point this far from the source height to remove creases
SMOOTH_MM = 25.0
# Points tried one at a time (1 mm up / down) when Revit says the shape edit failed
MAX_RETRY_POINTS = 4
MM = 1.0 / 304.8

TYPES = [DB.Floor]
if hasattr(DB, 'Toposolid'):
    TYPES.append(DB.Toposolid)


def eid(i):
    return i.Value if hasattr(i, 'Value') else i.IntegerValue


class SlabFilter(ISelectionFilter):
    def __init__(self, skip=()):
        self.skip = set(skip)

    def AllowElement(self, el):
        return isinstance(el, tuple(TYPES)) and eid(el.Id) not in self.skip

    def AllowReference(self, ref, point):
        return False


def pick(prompt, skip=()):
    try:
        refs = uidoc.Selection.PickObjects(ObjectType.Element, SlabFilter(skip), prompt)
    except OperationCanceledException:
        script.exit()
    elements = [doc.GetElement(r) for r in refs]
    if not elements:
        script.exit()
    return elements


def faces_up(face):
    box = face.GetBoundingBox()
    return face.ComputeNormal((box.Min + box.Max) * 0.5).Z >= 0.2


def top_segments(element):
    """Outer edges of the top surface as straight 3D segments (no fold lines)."""
    opts = DB.Options()
    opts.DetailLevel = DB.ViewDetailLevel.Fine
    segments = []
    for solid in element.get_Geometry(opts):
        if not isinstance(solid, DB.Solid) or solid.Faces.Size == 0:
            continue
        for face in solid.Faces:
            if not faces_up(face):
                continue  # side or bottom face
            for loop in face.EdgeLoops:
                for edge in loop:
                    first, second = edge.GetFace(0), edge.GetFace(1)
                    if first and second and faces_up(first) and faces_up(second):
                        continue  # a fold line inside the source
                    pts = list(edge.Tessellate())
                    segments.extend(zip(pts[:-1], pts[1:]))
    return segments


CELL = 10.0  # feet


def index_segments(segments, limit):
    grid = {}
    for a, b in segments:
        for i in range(int(math.floor((min(a.X, b.X) - limit) / CELL)),
                       int(math.floor((max(a.X, b.X) + limit) / CELL)) + 1):
            for j in range(int(math.floor((min(a.Y, b.Y) - limit) / CELL)),
                           int(math.floor((max(a.Y, b.Y) + limit) / CELL)) + 1):
                grid.setdefault((i, j), []).append((a, b))
    return grid


def edge_candidates(point, grid, limit):
    """Heights of all source edges about as close as the closest one."""
    cell = (int(math.floor(point.X / CELL)), int(math.floor(point.Y / CELL)))
    hits = []
    for a, b in grid.get(cell, ()):
        d, t = along((point.X, point.Y), (a.X, a.Y), (b.X, b.Y))
        if d < limit:
            hits.append((d, a.Z + t * (b.Z - a.Z)))
    if not hits:
        return []
    closest = min(hits)[0]
    return [z for d, z in hits if d <= closest + SPREAD_MM * MM]


def choose_anchors(points, candidates, outline, join):
    """candidates: {node: [z]}. Where sources disagree at a point, take the
    height that fits the slope set by the points where they agree."""
    anchors, unsure = {}, []
    for n, heights in candidates.items():
        if max(heights) - min(heights) <= 10.0 * MM:
            anchors[n] = max(heights)
        else:
            unsure.append(n)
    if anchors and unsure:
        expected, clashes = solve(points, anchors, outline, outline, join)
        for n in unsure:
            anchors[n] = min(candidates[n], key=lambda z: abs(z - expected[n]))
    else:
        for n in unsure:
            anchors[n] = max(candidates[n])
    return anchors


def smooth(points, heights, elements, limit):
    """Ease each element onto one end to end so Revit needs no fold lines.

    elements : [[node, ...]] one list per element; heights : {node: z}
    No point moves more than `limit`. Shared points stay shared.
    Returns (new heights, {element index: distance still off its slope}).
    """
    z = dict(heights)

    def off_plane(nodes):
        known = [(points[n][0], points[n][1], z[n]) for n in nodes]
        return dict((n, follow_slope(known, points[n]) - z[n]) for n in nodes)

    # only elements already close to a single slope; truly twisted ones are left
    usable = [e for e in elements
              if len(e) > 3 and max(abs(d) for d in off_plane(e).values()) <= limit]
    for sweep in range(300):
        moves = {}
        for e in usable:
            for n, d in off_plane(e).items():
                moves.setdefault(n, []).append(d)
        biggest = 0.0
        for n, ds in moves.items():
            new = z[n] + sum(ds) / len(ds)
            new = max(heights[n] - limit, min(heights[n] + limit, new))
            biggest = max(biggest, abs(new - z[n]))
            z[n] = new
        if biggest < 1e-6:
            break

    rough = {}
    for i, e in enumerate(elements):
        if len(e) > 3:
            worst = max(abs(d) for d in off_plane(e).values())
            if worst > 2.0 * MM:
                rough[i] = worst
    return z, rough


def find_ends(contacts):
    """(top, bottom) from [(x, y, z)] where the elements meet the sources.

    Each end is the middle of the contacts in the highest / lowest 15% of the
    height range.
    """
    low = min(c[2] for c in contacts)
    high = max(c[2] for c in contacts)
    band = 0.15 * (high - low)

    def middle(group):
        return tuple(sum(c[i] for c in group) / len(group) for i in range(3))

    return (middle([c for c in contacts if c[2] >= high - band]),
            middle([c for c in contacts if c[2] <= low + band]))


def two_point_height(top, bottom, x, y):
    """Uniform slope from `top` to `bottom`; level along lines across it."""
    dx, dy = bottom[0] - top[0], bottom[1] - top[1]
    if dx * dx + dy * dy < 1.0:  # no clear direction: stay level
        return (top[2] + bottom[2]) / 2.0
    t = ((x - top[0]) * dx + (y - top[1]) * dy) / (dx * dx + dy * dy)
    return top[2] + t * (bottom[2] - top[2])


def along(p, a, b):
    """(plan distance, fraction 0..1) of point p against segment a-b."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = 0.0
    if length2 > 1e-12:
        t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy), t


def solve(points, anchors, links, outline, join):
    """One height per node, shared by all edited elements.

    points  : [(x, y)] per node
    anchors : {node: z} nodes that take a source edge height
    links   : [(i, j)] neighbours along an element outline
    outline : [(i, j)] the same edges, used for nodes sitting part way along one
    Other nodes are graded evenly between their neighbours (by distance).
    """
    near = [dict() for p in points]
    for i, j in links:
        if i != j:
            d = math.hypot(points[i][0] - points[j][0], points[i][1] - points[j][1])
            near[i][j] = near[j][i] = 1.0 / max(d, 1e-6)

    # A node lying on another element's straight edge must sit on that edge
    seated = []
    for n, p in enumerate(points):
        for i, j in outline:
            if n in (i, j):
                continue
            d, t = along(p, points[i], points[j])
            if d <= join and 0.001 < t < 0.999:
                seated.append((n, i, j, t))
                if n not in anchors:
                    near[n] = {i: 1.0 - t, j: t}
                break

    z = dict(anchors)
    mean = sum(anchors.values()) / len(anchors)
    free = [n for n in range(len(points)) if n not in anchors]
    # nodes with a chain of neighbours leading to an anchor
    reached, grew = set(anchors), True
    while grew:
        grew = False
        for n in free:
            if n not in reached and any(m in reached for m in near[n]):
                reached.add(n)
                grew = True
    for n in free:
        z[n] = mean
    for sweep in range(5000):
        change = 0.0
        for n in free:
            if n in reached:
                new = (sum(w * z[m] for m, w in near[n].items())
                       / sum(near[n].values()))
                change = max(change, abs(new - z[n]))
                z[n] += 1.5 * (new - z[n])
        if change < 1e-5:
            break

    # Nothing connects these to a source: follow the general slope
    known = [(points[n][0], points[n][1], z[n]) for n in reached]
    for n in free:
        if n not in reached:
            z[n] = follow_slope(known, points[n])

    clashes = [points[n] for n, i, j, t in seated
               if abs(z[n] - (z[i] + t * (z[j] - z[i]))) > 3.0 * MM]
    return z, clashes


def follow_slope(anchors, point):
    """Height from the best-fit slope of (x, y, z) anchors, for unconnected points."""
    n = float(len(anchors))
    mx, my, mz = [sum(a[i] for a in anchors) / n for i in range(3)]
    sxx = sum((x - mx) ** 2 for x, y, z in anchors)
    syy = sum((y - my) ** 2 for x, y, z in anchors)
    sxy = sum((x - mx) * (y - my) for x, y, z in anchors)
    sxz = sum((x - mx) * (z - mz) for x, y, z in anchors)
    syz = sum((y - my) * (z - mz) for x, y, z in anchors)
    total = sxx + syy
    det = sxx * syy - sxy * sxy
    gx = gy = 0.0
    if det > 1e-6 * total * total:
        gx = (sxz * syy - syz * sxy) / det
        gy = (syz * sxx - sxz * sxy) / det
    elif total > 1e-9:
        gx, gy = sxz / total, syz / total
    return mz + gx * (point[0] - mx) + gy * (point[1] - my)


def get_editor(element):
    if hasattr(element, 'GetSlabShapeEditor'):
        return element.GetSlabShapeEditor()
    return element.SlabShapeEditor


def key(p):
    return (round(p.X, 4), round(p.Y, 4))


def vertices(element):
    return dict((key(v.Position), v) for v in get_editor(element).SlabShapeVertices)


def top_loops(element):
    """Outline loops of the upward faces, each a list of plan points."""
    opts = DB.Options()
    opts.DetailLevel = DB.ViewDetailLevel.Fine
    loops = []
    for solid in element.get_Geometry(opts):
        if not isinstance(solid, DB.Solid) or solid.Faces.Size == 0:
            continue
        for face in solid.Faces:
            box = face.GetBoundingBox()
            if face.ComputeNormal((box.Min + box.Max) * 0.5).Z < 0.2:
                continue
            for curves in face.GetEdgesAsCurveLoops():
                loop = []
                for curve in curves:
                    loop.extend((p.X, p.Y) for p in list(curve.Tessellate())[:-1])
                loops.append(loop)
    return loops


def chain(loop, nodes, points, join):
    """The element's nodes lying on this loop, in order around it."""
    found, run = [], 0.0
    for a, b in zip(loop, loop[1:] + loop[:1]):
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        for n in nodes:
            d, t = along(points[n], a, b)
            if d <= join:
                found.append((run + t * length, n))
        run += length
    ordered = []
    for pos, n in sorted(found):
        if n not in ordered:
            ordered.append(n)
    return ordered


def node_for(p, points, join):
    for n, q in enumerate(points):
        if math.hypot(p.X - q[0], p.Y - q[1]) <= join:
            return n
    points.append((p.X, p.Y))
    return len(points) - 1


class StopOnError(DB.IFailuresPreprocessor):
    """Undo on any Revit error, so Reset Shape is never applied."""
    def __init__(self):
        self.messages = []

    def PreprocessFailures(self, accessor):
        errors = []
        for f in accessor.GetFailureMessages():
            if f.GetSeverity() == DB.FailureSeverity.Warning:
                accessor.DeleteWarning(f)
            else:
                errors.append(f.GetDescriptionText())
        if not errors:
            return DB.FailureProcessingResult.Continue
        self.messages.extend(errors)
        return DB.FailureProcessingResult.ProceedWithRollBack


def change(jobs):
    """jobs: [(element, {vertex key: offset})]. One transaction, one rebuild.

    Returns an error text or None.
    """
    t = DB.Transaction(doc, 'Planting Edges')
    t.Start()
    handler = StopOnError()
    options = t.GetFailureHandlingOptions()
    options.SetFailuresPreprocessor(handler)
    options.SetClearAfterRollback(True)
    t.SetFailureHandlingOptions(options)
    try:
        for element, offsets in jobs:
            editor = get_editor(element)
            if not editor.IsEnabled:
                editor.Enable()
                doc.Regenerate()
                editor = get_editor(element)
            for k, v in vertices(element).items():
                if k in offsets:
                    editor.ModifySubElement(v, offsets[k])
        if t.Commit() == DB.TransactionStatus.Committed:
            return None
        return '; '.join(handler.messages) or 'Revit rejected the shape'
    except Exception as ex:
        if t.HasStarted() and not t.HasEnded():
            t.RollBack()
        return str(ex)


def change_with_nudge(element, offsets, order):
    """Retry a refused element with small 1 mm changes. Returns an error or None."""
    error = change([(element, offsets)])
    if not error:
        return None
    for k in order[:MAX_RETRY_POINTS]:
        for step in (1, -1):
            trial = dict(offsets)
            trial[k] += step * MM
            if not change([(element, trial)]):
                return None
    for step in (1, -1):
        if not change([(element, dict((k, z + step * MM) for k, z in offsets.items()))]):
            return None
    return error


def main():
    sources = pick('Select SOURCE floors/toposolids (outside), then click Finish')
    targets = pick('Select floors/toposolids to EDIT (inside), then click Finish',
                   [eid(s.Id) for s in sources])

    # Shift+Click: one uniform slope from the highest to the lowest source contact
    even_mode = (bool(globals().get('__shiftclick__', False))
                 or Control.ModifierKeys.HasFlag(Keys.Shift))  # or Shift held
    title = 'Planting Edges - top to bottom' if even_mode else 'Planting Edges'
    text = forms.ask_for_string(default='0', title=title,
                                prompt='Offset from source edge in mm (+ up, - down):')
    if text is None:
        return
    try:
        offset = float(text.strip().replace(',', '.')) * MM
    except ValueError:
        forms.alert('"{}" is not a number.'.format(text), exitscript=True)

    segments = []
    for source in sources:
        segments.extend(top_segments(source))
    segments = index_segments(segments, SEARCH_MM * MM)

    problems = []
    group = DB.TransactionGroup(doc, 'Planting Edges')
    group.Start()

    # Read every element first: enable editing, note its points and outline
    t = DB.Transaction(doc, 'Planting Edges - read')
    t.Start()
    for target in targets:
        editor = get_editor(target)
        if not editor.IsEnabled:
            editor.Enable()
    doc.Regenerate()

    join = JOIN_MM * MM
    points, candidates, outline, owners = [], {}, [], []
    for target in targets:
        mine = {}  # vertex key -> node
        for k, v in vertices(target).items():
            n = node_for(v.Position, points, join)
            mine[k] = n
            found = edge_candidates(v.Position, segments, SEARCH_MM * MM)
            if found:
                candidates.setdefault(n, []).extend(z + offset for z in found)
        # An edge used by one face is the outline; used by two it is a fold line
        used = {}
        for loop in top_loops(target):
            order = chain(loop, set(mine.values()), points, join)
            for i, j in zip(order, order[1:] + order[:1]):
                if i != j:
                    pair = (min(i, j), max(i, j))
                    used[pair] = used.get(pair, 0) + 1
        sides = [pair for pair, count in used.items() if count == 1]
        outline.extend(sides)
        owners.append((target, mine, sides))

    # Where each point sits at offset zero, so the final update needs one pass
    for target, mine, sides in owners:
        editor = get_editor(target)
        for v in vertices(target).values():
            editor.ModifySubElement(v, 0.0)
    doc.Regenerate()
    bases = [dict((k, v.Position.Z) for k, v in vertices(target).items())
             for target, mine, sides in owners]
    t.RollBack()  # leave elements untouched until each one is applied
    anchors = {} if even_mode else choose_anchors(points, candidates, outline, join)

    if (not candidates) if even_mode else (not anchors):
        group.RollBack()
        forms.alert('No points are within {:.0f} mm of a source edge'.format(SEARCH_MM),
                    exitscript=True)
    refused = []
    if even_mode:
        heights, clashes = {}, []
        # top and bottom come from where the elements meet the sources
        contacts = []
        for n, found in candidates.items():
            found = sorted(found)
            contacts.append((points[n][0], points[n][1], found[len(found) // 2]))
        top, bottom = find_ends(contacts)
        for n, (x, y) in enumerate(points):
            heights[n] = two_point_height(top, bottom, x, y)
    else:
        heights, clashes = solve(points, anchors, outline, outline, join)

        # Points inside an element follow the slope of its own outline
        for target, mine, sides in owners:
            ring = set(n for pair in sides for n in pair)
            known = [(points[n][0], points[n][1], heights[n]) for n in ring]
            for n in set(mine.values()):
                if n not in ring and n not in anchors and known:
                    top = bottom = 0.0
                    for x, y, zk in known:
                        w = 1.0 / max((points[n][0] - x) ** 2 + (points[n][1] - y) ** 2, 1e-9)
                        top += w * (zk - follow_slope(known, (x, y)))
                        bottom += w
                    heights[n] = follow_slope(known, points[n]) + top / bottom

        heights, rough = smooth(points, heights,
                                [sorted(set(mine.values())) for target, mine, sides in owners],
                                SMOOTH_MM * MM)
        for i, worst in sorted(rough.items()):
            problems.append('{}: still creased, source heights are {:.0f} mm off one '
                            'slope.'.format(eid(owners[i][0].Id), worst / MM))

    jobs = []
    for (target, mine, sides), base in zip(owners, bases):
        if any(n not in heights for n in mine.values()):
            continue
        offsets = dict((k, heights[n] - base[k]) for k, n in mine.items())
        order = sorted(offsets, key=lambda k: mine[k] in anchors)
        jobs.append((target, offsets, order))

    # Everything at once; only if Revit objects, go element by element
    if change([(target, offsets) for target, offsets, order in jobs]):
        for target, offsets, order in jobs:
            error = change_with_nudge(target, offsets, order)
            if error:
                problems.append('{}: not changed. {}'.format(eid(target.Id), error))
                refused.append(target.Id)
    group.Assimilate()

    if even_mode:
        # no popup: anything Revit refused is simply left selected
        if refused:
            uidoc.Selection.SetElementIds(List[DB.ElementId](refused))
        return

    if clashes:
        problems.append('{} point(s) meet the middle of a neighbouring edge that cannot '
                        'bend to them without an extra point.'.format(len(clashes)))
    if problems:
        forms.alert('Please check:\n\n' + '\n'.join(problems))


main()