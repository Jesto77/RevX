# -*- coding: utf-8 -*-
"""Recreate selected sheets + views as new named series."""
import re
import time
import clr
clr.AddReference('System.Data')
clr.AddReference('PresentationFramework')
clr.AddReference('PresentationCore')
clr.AddReference('WindowsBase')
from System.Data import DataTable
from System import Action, Boolean, String
from System.Windows import Visibility
from System.Windows.Controls import CheckBox, DataGridEditingUnit
from System.Windows.Input import Keyboard, ModifierKeys
from System.Windows.Threading import DispatcherPriority
from System.Collections.Generic import List
from pyrevit import revit, DB, forms, script

doc = revit.doc
output = script.get_output()


def eid(i):
    return i.Value if hasattr(i, 'Value') else i.IntegerValue


def valid(i):
    return i is not None and eid(i) != -1


def swap(text, find, new):
    pattern = u'(?<![A-Za-z0-9]){}(?![A-Za-z0-9])'.format(re.escape(find))
    return re.sub(pattern, lambda m: new, text, flags=re.IGNORECASE)


def series_name(text, find, new):
    out = swap(text, find, new)
    return out if out != text else u'{} - {}'.format(text, new)


def param_by_id(el, pid):
    for p in el.Parameters:
        if p.Id == pid:
            return p


def folders(el, is_sheet):
    """[(parameter id, folder value)] from the current browser organisation."""
    cls = DB.BrowserOrganization
    org = (cls.GetCurrentBrowserOrganizationForSheets(doc) if is_sheet
           else cls.GetCurrentBrowserOrganizationForViews(doc))
    if org is None:
        return []
    result = []
    for item in org.GetFolderItems(el.Id):
        p = param_by_id(el, item.ElementId)
        if p and p.StorageType == DB.StorageType.String and not p.IsReadOnly:
            result.append((item.ElementId, p.AsString() or u''))
    return result


def set_folders(src, dst, is_sheet, old_folder, new_folder, find, new):
    for pid, value in folders(src, is_sheet):
        p = param_by_id(dst, pid)
        if not p or p.IsReadOnly:
            continue
        if new_folder and old_folder and value == old_folder:
            p.Set(new_folder)
        else:
            p.Set(swap(value, find, new))


def all_sheets():
    col = DB.FilteredElementCollector(doc).OfClass(DB.ViewSheet)
    return sorted([s for s in col if not s.IsPlaceholder], key=lambda s: s.SheetNumber)


def views_by_name():
    col = DB.FilteredElementCollector(doc).OfClass(DB.View)
    return dict((v.Name, v) for v in col if not v.IsTemplate and not isinstance(v, DB.ViewSheet))


def placed_on_sheet(view):
    for s in all_sheets():
        if view.Id in s.GetAllPlacedViews():
            return True
    return False


def plan_viewports(sheet):
    result = []
    for vid in sheet.GetAllViewports():
        vp = doc.GetElement(vid)
        view = doc.GetElement(vp.ViewId)
        if isinstance(view, DB.ViewPlan):
            result.append((vp, view))
    return result


def copy_crop(src, dst):
    box = src.get_Parameter(DB.BuiltInParameter.VIEWER_VOLUME_OF_INTEREST_CROP)
    target = dst.get_Parameter(DB.BuiltInParameter.VIEWER_VOLUME_OF_INTEREST_CROP)
    if box and target and valid(box.AsElementId()):
        if not target.IsReadOnly:
            target.Set(box.AsElementId())
    else:
        dst.CropBoxActive = True
        shapes = src.GetCropRegionShapeManager().GetCropShape()
        if shapes.Count:
            dst.GetCropRegionShapeManager().SetCropShape(shapes[0])
        else:
            dst.CropBox = src.CropBox
    dst.CropBoxActive = src.CropBoxActive
    dst.CropBoxVisible = src.CropBoxVisible


def apply_matching_template(src, dst, find, new):
    if not valid(src.ViewTemplateId):
        return
    name = swap(doc.GetElement(src.ViewTemplateId).Name, find, new)
    for v in DB.FilteredElementCollector(doc).OfClass(DB.View):
        if v.IsTemplate and v.Name == name and v.ViewType == src.ViewType:
            dst.ViewTemplateId = v.Id
            return


def make_view(src, new_name, ctx, cache):
    """Return the new view for src, creating its primary first if dependent."""
    find, new, match = ctx['find'], ctx['new'], ctx['match']
    existing = views_by_name().get(new_name)
    if existing:
        if placed_on_sheet(existing):
            raise Exception(u'View already on a sheet: ' + new_name)
        return existing

    primary_id = src.GetPrimaryViewId()
    if valid(primary_id):
        primary = doc.GetElement(primary_id)
        key = (eid(primary_id), new)
        parent = doc.GetElement(cache[key]) if key in cache else None
        if parent is None:
            pname = series_name(primary.Name, find, new)
            parent = views_by_name().get(pname)
            if parent is None:
                parent = doc.GetElement(primary.Duplicate(DB.ViewDuplicateOption.Duplicate))
                parent.Name = pname
                if match:
                    apply_matching_template(primary, parent, find, new)
                set_folders(primary, parent, False, ctx['old_folder'], ctx['folder'], find, new)
        ctx['pending'][key] = parent.Id
        view = doc.GetElement(parent.Duplicate(DB.ViewDuplicateOption.AsDependent))
    else:
        view = doc.GetElement(src.Duplicate(DB.ViewDuplicateOption.Duplicate))
        if match:
            apply_matching_template(src, view, find, new)
    view.Name = new_name
    doc.Regenerate()
    copy_crop(src, view)
    set_folders(src, view, False, ctx['old_folder'], ctx['folder'], find, new)
    return view


def place(sheet, view_id, src_vp):
    if not DB.Viewport.CanAddViewToSheet(doc, sheet.Id, view_id):
        raise Exception(u'Cannot place view: ' + doc.GetElement(view_id).Name)
    center = src_vp.GetBoxCenter()
    vp = DB.Viewport.Create(doc, sheet.Id, view_id, center)
    vp.ChangeTypeId(src_vp.GetTypeId())
    vp.Rotation = src_vp.Rotation
    if hasattr(vp, 'LabelOffset'):
        vp.LabelOffset = src_vp.LabelOffset
        vp.LabelLineLength = src_vp.LabelLineLength
    doc.Regenerate()
    vp.SetBoxCenter(center)


def copy_params(src, dst):
    skip = [int(DB.BuiltInParameter.SHEET_NUMBER), int(DB.BuiltInParameter.SHEET_NAME)]
    for p in src.Parameters:
        if p.IsReadOnly or not p.HasValue or eid(p.Id) in skip:
            continue
        q = param_by_id(dst, p.Id)
        if not q or q.IsReadOnly:
            continue
        try:
            kind = p.StorageType
            if kind == DB.StorageType.String:
                q.Set(p.AsString() or u'')
            elif kind == DB.StorageType.Integer:
                q.Set(p.AsInteger())
            elif kind == DB.StorageType.Double:
                q.Set(p.AsDouble())
            elif kind == DB.StorageType.ElementId:
                q.Set(p.AsElementId())
        except Exception:
            pass  # some built-ins refuse writes


def owned(sheet, category):
    col = DB.FilteredElementCollector(doc, sheet.Id).OfCategory(category)
    return list(col.WhereElementIsNotElementType())


def create_sheet(row, src, ctx, cache, notes):
    find, new = ctx['find'], ctx['new']
    views = [(vp, make_view(v, row['views'][eid(v.Id)], ctx, cache))
             for vp, v in plan_viewports(src)]

    blocks = owned(src, DB.BuiltInCategory.OST_TitleBlocks)
    type_id = blocks[0].GetTypeId() if blocks else DB.ElementId.InvalidElementId
    sheet = DB.ViewSheet.Create(doc, type_id)
    sheet.SheetNumber = row['number']
    sheet.Name = row['name']
    copy_params(src, sheet)
    set_folders(src, sheet, True, ctx['old_folder'], ctx['folder'], find, new)
    doc.Regenerate()

    for old, tb in zip(blocks, owned(sheet, DB.BuiltInCategory.OST_TitleBlocks)):
        copy_params(old, tb)
        move = old.Location.Point - tb.Location.Point
        if move.GetLength() > 0.001:
            DB.ElementTransformUtils.MoveElement(doc, tb.Id, move)

    for vp, view in views:
        place(sheet, view.Id, vp)

    for vid in src.GetAllViewports():
        vp = doc.GetElement(vid)
        view = doc.GetElement(vp.ViewId)
        if view.ViewType == DB.ViewType.Legend:
            if ctx['match']:
                wanted = views_by_name().get(swap(view.Name, find, new))
                if wanted and wanted.ViewType == DB.ViewType.Legend:
                    view = wanted
            place(sheet, view.Id, vp)

    for s in DB.FilteredElementCollector(doc, src.Id).OfClass(DB.ScheduleSheetInstance):
        if not s.IsTitleblockRevisionSchedule:
            DB.ScheduleSheetInstance.Create(doc, sheet.Id, s.ScheduleId, s.Point)

    if notes:
        ids = List[DB.ElementId]()
        for cat in (DB.BuiltInCategory.OST_TextNotes, DB.BuiltInCategory.OST_GenericAnnotation,
                    DB.BuiltInCategory.OST_Lines, DB.BuiltInCategory.OST_DetailComponents):
            for el in owned(src, cat):
                ids.Add(el.Id)
        if ids.Count:
            DB.ElementTransformUtils.CopyElements(
                src, ids, sheet, DB.Transform.Identity, DB.CopyPasteOptions())


class Window(forms.WPFWindow):
    def __init__(self):
        forms.WPFWindow.__init__(self, 'ui.xaml')
        selected = [eid(i) for i in revit.uidoc.Selection.GetElementIds()]
        self.boxes = []
        for s in all_sheets():
            box = CheckBox()
            box.Content = u'{} - {}'.format(s.SheetNumber, s.Name).replace('_', '__')
            box.Tag = s
            box.ToolTip = u'{} - {}'.format(s.SheetNumber, s.Name)
            box.Click += self.on_tick
            box.IsChecked = eid(s.Id) in selected
            self.boxes.append(box)
            self.sheet_lb.Items.Add(box)
        self.series = None
        self.rows = None
        self.data = []
        self.anchor = None
        self.running = False
        self.stop = False
        self.cancel_btn.Click += self.on_cancel
        self.Closing += self.on_closing
        self.filter_tb.TextChanged += self.on_filter
        self.all_btn.Click += self.on_all
        self.none_btn.Click += self.on_none
        self.series_btn.Click += self.on_series
        self.preview_btn.Click += self.on_preview
        self.create_btn.Click += self.on_create

    def on_tick(self, sender, args):
        shift = (Keyboard.Modifiers & ModifierKeys.Shift) == ModifierKeys.Shift
        shown = [b for b in self.boxes if b.Visibility == Visibility.Visible]
        if shift and self.anchor in shown:
            a, b = sorted([shown.index(self.anchor), shown.index(sender)])
            for box in shown[a:b + 1]:
                box.IsChecked = sender.IsChecked
        self.anchor = sender

    def on_cancel(self, sender, args):
        self.stop = True
        self.cancel_btn.IsEnabled = False

    def on_closing(self, sender, args):
        if self.running:
            self.stop = True
            args.Cancel = True

    def show_progress(self, done, total, started, number):
        left = total - done
        if done:
            secs = int((time.time() - started) / done * left)
            eta = u'about {} min {:02d} s left'.format(secs // 60, secs % 60)
        else:
            eta = u'time estimate appears after the first sheet'
        self.progress_pb.Maximum = total
        self.progress_pb.Value = done
        self.status_tb.Text = u'Working on {} | {} of {} done, {} pending | {}'.format(
            number, done, total, left, eta)
        # let the window repaint and take the Stop click
        self.Dispatcher.Invoke(DispatcherPriority.Background, Action(lambda: None))

    def on_filter(self, sender, args):
        text = self.filter_tb.Text.lower()
        for b in self.boxes:
            label = u'{} - {}'.format(b.Tag.SheetNumber, b.Tag.Name).lower()
            b.Visibility = Visibility.Visible if text in label else Visibility.Collapsed

    def on_all(self, sender, args):
        for b in self.boxes:
            if b.Visibility == Visibility.Visible:
                b.IsChecked = True

    def on_none(self, sender, args):
        for b in self.boxes:
            b.IsChecked = False

    def sources(self):
        return [b.Tag for b in self.boxes if b.IsChecked]

    def source_folder(self, src):
        values = folders(src[0], True)
        return values[0][1] if values else u''

    def on_series(self, sender, args):
        src = self.sources()
        names = [n.strip() for n in self.series_tb.Text.split(',') if n.strip()]
        if not src or not names:
            forms.alert('Tick source sheets and type at least one series name.')
            return
        old = self.source_folder(src)
        existing = {}
        for s in all_sheets():
            values = folders(s, True)
            if values:
                existing.setdefault(values[0][1], []).append(s.SheetNumber)
        codes = [int(m.group(1)) for m in (re.match(r'(\d+)', f) for f in existing) if m]
        next_code = max(codes + [0])
        match = re.match(r'^(.*?)(\d{3})$', src[0].SheetNumber)

        table = DataTable()
        for col in ('Series', 'Browser folder', 'Start number'):
            table.Columns.Add(col, String)
        for name in names:
            found = [f for f in existing
                     if re.search(u'(?<![A-Za-z]){}(?![A-Za-z])'.format(re.escape(name)), f, re.I)]
            if found:
                folder = found[0]
            else:
                next_code += 1
                folder = u'{:02d}-{} LAYOUT'.format(next_code, name.upper()) if old else u''
            start = u''
            numbers = []
            for n in existing.get(folder, []):
                m = re.match(r'^(.*?)(\d+)$', n)
                if m:
                    numbers.append((int(m.group(2)), m.group(1), len(m.group(2))))
            code = re.match(r'(\d\d)', folder)
            old_code = re.match(r'(\d\d)', old)
            if numbers:
                last, prefix, width = max(numbers)
                start = prefix + str(last + 1).zfill(width)
            elif match and code and old_code and match.group(1).endswith(old_code.group(1)):
                start = match.group(1)[:-2] + code.group(1) + '001'
            table.Rows.Add(name.upper(), folder, start)
        self.series = table
        self.series_dg.ItemsSource = table.DefaultView

    def commit(self, grid):
        grid.CommitEdit(DataGridEditingUnit.Row, True)

    def on_preview(self, sender, args):
        src = self.sources()
        find = self.find_tb.Text.strip()
        if not src or not find or self.series is None:
            forms.alert('Tick sheets, fill "Replace text" and press "Suggest numbers" first.')
            return
        self.commit(self.series_dg)
        table = DataTable()
        table.Columns.Add('Create', Boolean)
        for col in ('Sheet number', 'Sheet name', 'View names', 'Source'):
            table.Columns.Add(col, String)
        self.data = []
        for line in self.series.Rows:
            new = line['Series']
            m = re.match(r'^(.*?)(\d+)$', line['Start number'].strip())
            if not m:
                forms.alert(u'Type a start number for ' + new)
                return
            old_folder = self.source_folder(src)
            for i, sheet in enumerate(src):
                number = m.group(1) + str(int(m.group(2)) + i).zfill(len(m.group(2)))
                names = [series_name(v.Name, find, new) for _, v in plan_viewports(sheet)]
                table.Rows.Add(True, number, series_name(sheet.Name, find, new),
                               u'; '.join(names), sheet.SheetNumber)
                self.data.append((sheet, find, new, old_folder, line['Browser folder'].strip()))
        table.DefaultView.AllowDelete = False
        table.DefaultView.AllowNew = False
        self.rows_dg.CanUserSortColumns = False
        self.rows = table
        self.rows_dg.ItemsSource = table.DefaultView

    def on_create(self, sender, args):
        if self.rows is None:
            forms.alert('Preview the list first.')
            return
        self.commit(self.rows_dg)
        match = bool(self.match_cb.IsChecked)
        notes = bool(self.notes_cb.IsChecked)
        cache, report = {}, []
        group = DB.TransactionGroup(doc, 'Create sheet series')
        group.Start()
        todo = [(line, item) for line, item in zip(self.rows.Rows, self.data) if line['Create']]
        self.running, self.stop = True, False
        self.main_grid.IsEnabled = False
        self.cancel_btn.IsEnabled = True
        self.progress_sp.Visibility = Visibility.Visible
        started = time.time()
        for done, (line, (src, find, new, old_folder, folder)) in enumerate(todo):
            self.show_progress(done, len(todo), started, line['Sheet number'])
            if self.stop:
                report.append(['-', 'Stopped', '{} sheet(s) not created'.format(len(todo) - done)])
                break
            number = line['Sheet number'].strip()
            names = [n.strip() for n in line['View names'].split(';') if n.strip()]
            plans = plan_viewports(src)
            if any(s.SheetNumber == number for s in all_sheets()):
                report.append([number, 'Skipped', 'Sheet number already exists'])
                continue
            if len(names) != len(plans):
                report.append([number, 'Skipped', 'Need {} view name(s)'.format(len(plans))])
                continue
            row = {'number': number, 'name': line['Sheet name'].strip(),
                   'views': dict((eid(v.Id), n) for (_, v), n in zip(plans, names))}
            ctx = {'find': find, 'new': new, 'match': match, 'old_folder': old_folder,
                   'folder': folder, 'pending': {}}
            t = DB.Transaction(doc, u'Sheet ' + number)
            t.Start()
            try:
                create_sheet(row, src, ctx, cache, notes)
                if t.Commit() != DB.TransactionStatus.Committed:
                    raise Exception('Revit rolled back the change')
                cache.update(ctx['pending'])
                report.append([number, 'Created', row['name']])
            except Exception as ex:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                report.append([number, 'Failed', unicode(ex)])
        group.Assimilate()
        self.running = False
        self.Close()
        if report:
            output.print_table(report, columns=['Sheet', 'Result', 'Details'])


Window().ShowDialog()
