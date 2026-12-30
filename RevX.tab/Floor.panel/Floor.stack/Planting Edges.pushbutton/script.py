# -*- coding: utf-8 -*-
"""Set the edit points of floors / toposolids from the surrounding elements' edges.

1. Pick the SOURCE floors / toposolids (the outside ones), Finish.
2. Pick the floors / toposolids to EDIT (the inside ones), Finish.
3. Type the offset in mm: +25 above the source edge, -25 below, 0 flush.
"""

import math
from pyrevit import revit, DB, forms, script
from Autodesk.Revit.UI.Selection import ISelectionFilter, ObjectType
from Autodesk.Revit.Exceptions import OperationCanceledException

doc = revit.doc
uidoc = revit.uidoc

# A point this close (in plan) to a source edge takes that edge's height.
# Points farther away are graded between those that do.
SEARCH_MM = 500.0
# Points of different edited elements this close in plan are treated as one
JOIN_MM = 50.0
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


def top_segments(element):
    """Edges of the upward facing faces as straight 3D segments."""
    opts = DB.Options()
    opts.DetailLevel = DB.ViewDetailLevel.Fine
    segments = []
    for solid in element.get_Geometry(opts):
        if not isinstance(solid, DB.Solid) or solid.Faces.Size == 0:
            continue
        for face in solid.Faces:
            box = face.GetBoundingBox()
            middle = (box.Min + box.Max) * 0.5
            if face.ComputeNormal(middle).Z < 0.2:
                continue  # side or bottom face
            for loop in face.EdgeLoops:
                for edge in loop:
                    pts = list(edge.Tessellate())
                    segments.extend(zip(pts[:-1], pts[1:]))
    return segments


def edge_height(point, segments, limit):
    """Z of the closest source edge in plan, or None if nothing is close enough."""
    best_d, best_z = limit, None
    for a, b in segments:
        dx, dy = b.X - a.X, b.Y - a.Y
        length2 = dx * dx + dy * dy
        if length2 < 1e-12:
            continue
        t = ((point.X - a.X) * dx + (point.Y - a.Y) * dy) / length2
        t = max(0.0, min(1.0, t))
        d = math.hypot(point.X - a.X - t * dx, point.Y - a.Y - t * dy)
        z = a.Z + t * (b.Z - a.Z)
        # nearest wins; where two edges are equally near, take the higher one
        tie = 5.0 * MM
        if d < best_d - tie or (best_z is None and d < best_d) or (
                best_z is not None and d <= best_d + tie and z > best_z):
            best_d, best_z = min(d, best_d), z
    return best_z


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
                z[n] = new
        if change < 1e-7:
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


def apply_heights(element, wanted):
    """wanted: {vertex key: z}. Zero first, read where they land, then adjust."""
    editor = get_editor(element)
    for k, v in vertices(element).items():
        if k in wanted:
            editor.ModifySubElement(v, 0.0)
    doc.Regenerate()

    editor = get_editor(element)
    for k, v in vertices(element).items():
        if k in wanted:
            editor.ModifySubElement(v, wanted[k] - v.Position.Z)
    doc.Regenerate()

    after = vertices(element)
    wrong = [k for k, z in wanted.items()
             if k not in after or abs(after[k].Position.Z - z) > 1.0 * MM]
    if wrong:
        raise Exception('{} point(s) did not reach the target height'.format(len(wrong)))


def main():
    sources = pick('Select SOURCE floors/toposolids (outside), then click Finish')
    targets = pick('Select floors/toposolids to EDIT (inside), then click Finish',
                   [eid(s.Id) for s in sources])

    text = forms.ask_for_string(default='0', title='Edge Offset',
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

    problems = []
    t = DB.Transaction(doc, 'Edge Offset')
    t.Start()
    try:
        for target in targets:
            editor = get_editor(target)
            if not editor.IsEnabled:
                editor.Enable()
        doc.Regenerate()

        join = JOIN_MM * MM
        points, anchors, links, outline, owners = [], {}, [], [], []
        for target in targets:
            mine = {}  # vertex key -> node
            for k, v in vertices(target).items():
                n = node_for(v.Position, points, join)
                mine[k] = n
                z = edge_height(v.Position, segments, SEARCH_MM * MM)
                if z is not None:
                    anchors[n] = max(z + offset, anchors.get(n, z + offset))
            owners.append((target, mine))
            for loop in top_loops(target):
                order = chain(loop, set(mine.values()), points, join)
                pairs = list(zip(order, order[1:] + order[:1]))
                links.extend(pairs)
                outline.extend(pairs)

        if not anchors:
            raise Exception('No points are within {:.0f} mm of a source edge'.format(SEARCH_MM))
        heights, clashes = solve(points, anchors, links, outline, join)

        for target, mine in owners:
            sub = DB.SubTransaction(doc)
            sub.Start()
            try:
                apply_heights(target, dict((k, heights[n]) for k, n in mine.items()))
                sub.Commit()
            except Exception as ex:
                sub.RollBack()
                problems.append('{}: {}'.format(eid(target.Id), ex))
        t.Commit()
    except Exception as ex:
        t.RollBack()
        forms.alert(str(ex), exitscript=True)

    if clashes:
        problems.append('{} point(s) meet the middle of a neighbouring edge that cannot '
                        'bend to them without an extra point.'.format(len(clashes)))
    if problems:
        forms.alert('Please check:\n\n' + '\n'.join(problems))


main()