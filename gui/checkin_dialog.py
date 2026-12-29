"""Review local changes, send them, and see what happened to each one."""
from qgis.PyQt.QtCore import QSize, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QBrush
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QDialog, QFrame, QHBoxLayout, QHeaderView, QStackedWidget, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget)

from . import theme, widgets
from ._compat import AmigoError
from .widgets import (
    OWN_COLUMNS_LOST, IconLabel, Notice, ThinProgress, button, change_words, fit_lines,
    has_own_columns, label, literal, plain_scroll_area, plural, save_first, size, tint_buttons,
    value_text)

ID = Qt.ItemDataRole.UserRole
GROUPS = (("I", "Added", "added"), ("U", "Edited", "edited"), ("D", "Deleted", "deleted"))
OPEN_ROWS = 50    # up to this many changes are shown unfolded
LISTED = 100      # rows named on the result page


def headline(result):
    """One line about a finished check-in. Never "nothing" without a reason."""
    saved = (size(result.added) + size(result.edited) + size(result.deleted)
             + size(result.already_there))
    left = sum(map(size, (result.conflicts, result.rejected, result.unknown, result.not_sent)))
    if saved and left:
        return "%s of %s checked in" % (format(saved, ","), plural(saved + left, "change"))
    if saved:
        return ("All %s are on AmigoCloud" % plural(saved, "change") if saved > 1
                else "Your change is on AmigoCloud")
    if left:
        return "Nothing was checked in"
    if result.set_aside:
        return "These changes can't be saved on AmigoCloud"
    return "There was nothing left to check in"


class CheckinDialog(theme.Themed, QDialog):
    switch = pyqtSignal(str)  # asks the panel for another action, "resolve"

    def __init__(self, controller, ds, parent=None):
        super().__init__(parent)
        self.controller, self.ds = controller, ds
        self.name = self._row().name
        self.changes = []
        self.by_id = {}
        self.labels = {}
        self.unticked = set()
        self.unread = False     # the copy could not be read
        self.reasons = []
        self._running = ""
        self._recount = QTimer(self)
        self._recount.setSingleShot(True)
        self._recount.setInterval(0)
        self._recount.timeout.connect(self._show_totals)
        self.setWindowTitle("Check in: %s" % self.name)
        self.setObjectName("surface")
        self.resize(700, 640)
        self.setMinimumSize(420, 380)

        self.pages = QStackedWidget()
        for page in (self._build_review(), self._build_sending(), self._build_result()):
            self.pages.addWidget(page)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.pages)

        controller.datasetChanged.connect(self._on_dataset)
        controller.progress.connect(self._on_progress)
        controller.operationFinished.connect(self._on_finished)
        controller.failed.connect(self._on_failed)
        self.apply_theme()
        self.reload()
        self.tree.setFocus()

    def _row(self):
        return next((row for row in self.controller.datasets() if row.id == self.ds), None)

    # --- review ---

    def _build_review(self):
        page = QWidget()
        self.failure = Notice()
        self.warning = Notice(closable=False)
        self.tree = QTreeWidget()
        self.tree.setProperty("kind", "checks")
        self.tree.setAccessibleName("Changes to check in")
        self.tree.setHeaderLabels(["Row", "Before", "After"])
        self.tree.setAlternatingRowColors(False)
        self.tree.setIndentation(18)
        self.tree.setIconSize(QSize(14, 14))
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.tree.header()
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.tree.itemExpanded.connect(self._fill_row)
        self.tree.itemChanged.connect(self._on_ticked)
        self.tree.currentItemChanged.connect(lambda *_: self._show_current())
        self.tree.itemDoubleClicked.connect(self._on_double_click)
        self.show_button = button("Show on map", on_click=self.zoom,
                                  tooltip="Zoom the map to the selected row")
        self.discard_button = button("Discard this change…", on_click=self.discard,
                                     tooltip="Put the selected row back to what AmigoCloud has")
        tools = QHBoxLayout()
        tools.setSpacing(6)
        tools.addWidget(self.show_button)
        tools.addWidget(self.discard_button)
        tools.addStretch(1)

        self.columns = QFrame()
        self.columns.setObjectName("panel")
        self.columns.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.columns_layout = QVBoxLayout(self.columns)
        self.columns_layout.setContentsMargins(12, 10, 10, 10)
        self.columns_layout.setSpacing(8)

        self.summary = label(tone="muted", wrap=True)
        self.cancel_button = button("Cancel", on_click=self.close)
        self.send_button = button("", "primary", on_click=self.send)
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        bottom.addWidget(self.summary, 1)
        bottom.addWidget(self.cancel_button)
        bottom.addWidget(self.send_button)

        head = QVBoxLayout()
        head.setContentsMargins(16, 16, 16, 12)
        head.setSpacing(4)
        head.addWidget(label("Check in changes to %s" % self.name, bold=True, scale=1.25,
                             wrap=True))
        head.addWidget(label("Everyone who uses this dataset will see the changes you tick.",
                             tone="muted", wrap=True))
        body = QVBoxLayout()
        body.setContentsMargins(16, 12, 16, 16)
        body.setSpacing(10)
        body.addWidget(self.tree, 1)
        body.addLayout(tools)
        body.addWidget(self.columns)
        body.addSpacing(2)
        body.addLayout(bottom)
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addLayout(head)
        column.addWidget(self.failure)
        column.addWidget(self.warning)
        column.addLayout(body, 1)
        return page

    def reload(self):
        """Read the pending changes again, keeping ticks and the selected row."""
        self._show_columns()
        try:
            conflicted = {item.amigo_id for item in self.controller.conflicts(self.ds)}
            changes = [c for c in self.controller.pending(self.ds) if c.amigo_id not in conflicted]
        except AmigoError as error:
            self.unread = True
            self.failure.show_message("Your copy could not be read", error.message, "danger",
                                      "Try again", self.reload)
            self._show_totals()
            return
        if self.unread:
            self.unread = False
            self.failure.hide()
        self._show_warning(len(conflicted), sum(1 for c in changes if c.error))
        if changes != self.changes or not self.tree.topLevelItemCount():
            self.changes = changes
            self.by_id = {c.amigo_id: c for c in changes}
            self.labels = {c.amigo_id: c.label for c in changes}
            self._fill_tree()
        self._show_totals()

    def _show_warning(self, conflicts, rejected):
        if conflicts:
            self.warning.show_message(
                "", "%s left out until you resolve %s." % (
                    plural(conflicts, "conflicting row") + (" is" if conflicts == 1 else " are"),
                    "it" if conflicts == 1 else "them"),
                "warning", "Resolve", lambda: self._leave("resolve"))
        elif rejected:
            self.warning.show_message(
                "", "AmigoCloud did not accept %s last time. The reason is shown on the row. Fix "
                "it in the layer, or untick it to send the rest." % plural(rejected, "row"),
                "warning")
        else:
            self.warning.hide()

    def _leave(self, action):
        self.close()
        self.switch.emit(action)

    def _fill_tree(self):
        c = theme.colors()
        tree = self.tree
        current = tree.currentItem()
        current = current.data(0, ID) if current else None
        tree.blockSignals(True)
        tree.clear()
        self.reasons = []
        unfold = len(self.changes) <= OPEN_ROWS
        chosen = first = None  # what was selected; else the first row to fix, or the first row
        for op, title, icon in GROUPS:
            rows = [change for change in self.changes if change.op == op]
            rows.sort(key=lambda change: not change.error)  # what needs fixing comes first
            if not rows:
                continue
            looks = (theme.icon(icon, c.accent, 14), theme.icon("warning", c.warning, 14))
            items = [self._row_item(change, looks[bool(change.error)]) for change in rows]
            group = QTreeWidgetItem(["%s (%s)" % (title, format(len(rows), ","))])
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            group.addChildren(items)  # all at once: one by one is slow for thousands
            tree.addTopLevelItem(group)
            group.setFirstColumnSpanned(True)
            for change, item in zip(rows, items):
                if unfold or change.error:
                    self._fill_row(item)
                    item.setExpanded(True)
                if change.amigo_id == current:
                    chosen = item
                if first is None or change.error and not first[1]:
                    first = item, change.error
            group.setExpanded(True)
        tree.blockSignals(False)
        self._show_group_ticks()
        self._size_columns()
        if chosen is not None:
            tree.setCurrentItem(chosen)
        elif first is not None:
            tree.setCurrentItem(first[0])
            if first[1]:
                tree.scrollToItem(first[0], QAbstractItemView.ScrollHint.PositionAtTop)

    def _size_columns(self):
        width = self.tree.viewport().width()
        self.tree.setColumnWidth(0, round(width * 0.42))
        self.tree.setColumnWidth(1, round(width * 0.27))
        for item, text in self.reasons:
            item.setText(0, fit_lines(text, self.tree.fontMetrics(), width - 64))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        theme.later(self, self._size_columns)

    def _row_item(self, change, icon):
        item = QTreeWidgetItem([change.label or "Row without a name"])
        item.setData(0, ID, change.amigo_id)
        item.setToolTip(0, literal(item.text(0)))
        if change.can_be_saved:
            item.setCheckState(0, Qt.CheckState.Unchecked if change.amigo_id in self.unticked
                               else Qt.CheckState.Checked)
        else:
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        item.setIcon(0, icon)
        if self._lines(change) or change.error:
            item.setChildIndicatorPolicy(
                QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
        return item

    @staticmethod
    def _lines(change):
        """[(title, tooltip, before, after)] worth showing; None where there is no such side."""
        lines = [((field.label or field.column)
                  + ("" if field.writable or change.op != "U" else " (can't be saved)"),
                  field.column if field.writable or change.op != "U" else
                  field.column + "\nAmigoCloud sets this column itself",
                  value_text(field.before, field.names) if change.op != "I" else None,
                  value_text(field.after, field.names) if change.op != "D" else None)
                 for field in change.fields
                 if change.op == "U" or field.before is not None or field.after is not None]
        if change.geometry_changed and change.op == "U":
            lines.append(("Shape", "Shape", None, "Shape changed"))
        return lines

    def _fill_row(self, item):
        """The lines below a row, made when it is first unfolded."""
        change = self.by_id.get(item.data(0, ID))
        if change is None or item.childCount():
            return
        c = theme.colors()
        reasons = [(c.danger, "Not accepted: %s" % change.error)] if change.error else []
        if not change.can_be_saved:
            reasons.append((c.warning, "This change can't be saved on AmigoCloud, which sets "
                                       "these values itself. Discard it to clear the list."))
        for color, text in reasons:
            reason = QTreeWidgetItem(item)
            reason.setForeground(0, QBrush(color))
            reason.setToolTip(0, literal(text))
            reason.setFirstColumnSpanned(True)
            self.reasons.append((reason, text))
        for title, tip, *sides in self._lines(change):
            line = QTreeWidgetItem(item, [title])
            line.setToolTip(0, literal(tip))
            line.setForeground(0, QBrush(c.muted))
            for index, text in enumerate(sides, 1):
                if text is not None:
                    line.setText(index, text.replace("\n", " "))
                    line.setToolTip(index, literal(text))
                    if text in (value_text(None), value_text("")):
                        line.setForeground(index, QBrush(c.muted))

    def _change_items(self):
        for i in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(i)
            for j in range(group.childCount()):
                yield group.child(j)

    def _on_ticked(self, item, column):
        state = item.checkState(0)
        if item.parent() is None:       # a group: do its rows in one go
            rows = [item.child(i) for i in range(item.childCount())]
            self.tree.blockSignals(True)
            for row in rows:
                if row.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    row.setCheckState(0, state)
            self.tree.blockSignals(False)
        elif item.data(0, ID) is not None:
            rows = [item]
        else:
            return      # a line below a row
        change = (self.unticked.difference_update if state == Qt.CheckState.Checked
                  else self.unticked.update)
        change([row.data(0, ID) for row in rows])
        self._recount.start()

    def _show_group_ticks(self):
        """Each group's box: all, none or some of its rows."""
        self.tree.blockSignals(True)
        for i, op in enumerate(op for op, _, _ in GROUPS if any(
                change.op == op for change in self.changes)):
            ticks = {change.amigo_id not in self.unticked for change in self.changes
                     if change.op == op and change.can_be_saved}
            if ticks:
                self.tree.topLevelItem(i).setCheckState(
                    0, Qt.CheckState.PartiallyChecked if len(ticks) == 2
                    else Qt.CheckState.Checked if True in ticks else Qt.CheckState.Unchecked)
        self.tree.blockSignals(False)

    def ticked(self):
        return [c for c in self.changes if c.can_be_saved and c.amigo_id not in self.unticked]

    def _show_totals(self):
        self._show_group_ticks()
        ticked = self.ticked()
        counts = [sum(1 for c in ticked if c.op == op) for op, _, _ in GROUPS]
        row = self._row()
        allowed = row is not None and row.can_edit and not self.unread
        able = sum(1 for c in self.changes if c.can_be_saved)
        if self.unread:
            self.summary.setText("")
        elif not self.changes:
            self.summary.setText("You have no changes to check in.")
        elif not able:
            self.summary.setText("These changes can't be saved on AmigoCloud.")
        elif not ticked:
            self.summary.setText("Tick the changes you want to send.")
        else:
            left = able - len(ticked)
            self.summary.setText("Will send %s.%s" % (
                change_words(*counts), " %s stays here." % plural(left, "change") if left == 1
                else " %s stay here." % plural(left, "change") if left else "")
                + (" AmigoCloud also deletes the rows linked to the deleted ones in %s."
                   % " and ".join(row.deletes_in) if counts[2] and row and row.deletes_in else ""))
        self.send_button.setText("Check in %s" % plural(len(ticked), "change")
                                 if ticked else "Check in")
        self.send_button.setEnabled(bool(ticked) and allowed and not self._running)
        self._show_current()

    def _current_change(self):
        item = self.tree.currentItem()
        while item is not None and item.data(0, ID) is None:
            item = item.parent()
        if item is None:
            return None
        return self.by_id.get(item.data(0, ID))

    def _show_current(self):
        change = self._current_change()
        row = self._row()
        self.show_button.setEnabled(change is not None and change.op != "D"
                                    and row is not None and row.geo != "table")
        self.discard_button.setEnabled(change is not None and not self._running
                                       and not self.unread)

    def zoom(self):
        change = self._current_change()
        self.controller.zoom_to(self.ds, change.row or change.amigo_id)     # a photo: its row

    def _on_double_click(self, *_):
        if self.show_button.isEnabled():
            self.zoom()

    def discard(self):
        change = self._current_change()
        text = "The %s goes back to what AmigoCloud has. This can't be undone." % (
            "photo" if change.row else "row")
        if change.op == "D" and has_own_columns(self._row()):
            text += " " + OWN_COLUMNS_LOST
        if save_first(self.controller, self.ds, self.name, self) and widgets.ask(
                self, "Discard your change to %s?" % (change.label or "this row"), text,
                "Discard change", "Keep my change", danger=True):
            self.controller.discard(self.ds, [change.amigo_id])

    # --- columns that exist only here ---

    def _show_columns(self):
        while self.columns_layout.count():
            old = self.columns_layout.takeAt(0).widget()
            old.hide()
            old.deleteLater()
        row = self._row()
        names = row.local_columns if row else []
        self.columns.setVisible(bool(names))
        admin = self.controller.permission == "ADMIN"
        for name in names:
            line = QWidget()
            icon = IconLabel("columns", 16)
            icon.show_icon("columns", "accent")
            busy = self._running == "column:" + name
            text = label("Adding “%s” to AmigoCloud…" % name if busy
                         else "New column “%s” exists only in your copy." % name, wrap=True)
            add = button("Add to AmigoCloud", on_click=lambda n=name: self._add_column(n),
                         tooltip="Everyone who uses the dataset gets this column"
                         if admin else "Only a project administrator can add columns")
            add.setEnabled(admin and not self._running)
            keep = button("Keep only here", on_click=lambda n=name: self._keep_column(n),
                          tooltip="Its values are never sent to AmigoCloud")
            keep.setEnabled(not self._running)
            layout = QHBoxLayout(line)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(8)
            layout.addWidget(icon)
            layout.addWidget(text, 1)
            layout.addWidget(add)
            layout.addWidget(keep)
            self.columns_layout.addWidget(line)

    def _add_column(self, name):
        if save_first(self.controller, self.ds, self.name, self):
            self._running = "column:" + name
            self.reload()
            self.controller.push_column(self.ds, name)

    def _keep_column(self, name):
        self.controller.keep_column_local(self.ds, name)
        self.reload()

    # --- sending ---

    def _build_sending(self):
        page = QWidget()
        self.sending_title = label(bold=True, scale=1.25, wrap=True)
        self.sending_text = label(tone="muted", wrap=True)
        self.sending_bar = ThinProgress()
        column = QVBoxLayout(page)
        column.setContentsMargins(16, 16, 16, 16)
        column.setSpacing(8)
        column.addStretch(2)
        column.addWidget(self.sending_title)
        column.addWidget(self.sending_bar)
        column.addWidget(self.sending_text)
        column.addStretch(3)
        row = QHBoxLayout()
        row.addWidget(label("You can close this window. The check-in continues.",
                            tone="muted", wrap=True), 1)
        row.addWidget(button("Close", on_click=self.close))
        column.addLayout(row)
        return page

    def send(self):
        if self.controller.needs_save(self.ds):
            before = self.changes
            if not save_first(self.controller, self.ds, self.name, self):
                return
            self.reload()
            if self.unread:
                return
            if self.changes != before:
                self.failure.show_message(
                    "", "Your edits are saved and added to the list. Review them, then check in.")
                return
        ids = [change.amigo_id for change in self.ticked()]
        self._running = "check_in"
        self.failure.hide()
        self.sending_title.setText("Checking in %s…" % plural(len(ids), "change"))
        self.sending_text.setText("Starting")
        self.sending_bar.show_percent(-1)
        self.pages.setCurrentIndex(1)
        self.controller.check_in(self.ds, ids)

    # --- result ---

    def _build_result(self):
        page = QWidget()
        self.result_area = plain_scroll_area()
        self.result_title = label(bold=True, scale=1.25, wrap=True)
        self.back_button = button("Back to the list", on_click=self._back)
        self.resolve_button = button("", "primary", on_click=lambda: self._leave("resolve"))
        self.done_button = button("Done", "primary", on_click=self.close)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.back_button)
        row.addStretch(1)
        row.addWidget(self.done_button)
        row.addWidget(self.resolve_button)
        column = QVBoxLayout(page)
        column.setContentsMargins(16, 16, 16, 16)
        column.setSpacing(12)
        column.addWidget(self.result_title)
        column.addWidget(self.result_area, 1)
        column.addLayout(row)
        return page

    def _back(self):
        self.reload()
        self.pages.setCurrentIndex(0)

    def show_result(self, result):
        content = QFrame()
        content.setObjectName("surface")
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 4, 8, 0)
        column.setSpacing(16)
        added, edited, deleted = map(size, (result.added, result.edited, result.deleted))
        saved = added + edited + deleted
        conflicts, rejected = result.conflicts, result.rejected
        unknown, not_sent = result.unknown, result.not_sent
        there = result.already_there
        self.result_title.setText(headline(result))

        if saved:
            self._section(column, "check", "accent", "Saved",
                          change_words(added, edited, deleted) + ".", [])
        if there:
            self._section(
                column, "check", "accent", "Already saved",
                "%s on AmigoCloud before this check-in, so nothing had to be sent."
                % (plural(len(there), "change") + (" was" if len(there) == 1 else " were")), [])
        if result.set_aside:
            self._section(
                column, "warning", "warning", "Can't be saved on AmigoCloud",
                "AmigoCloud sets these columns itself. The rows show its values again; what you "
                "had entered is listed here.",
                [(self._label(one.amigo_id), "%s, %s" % (one.column, value_text(one.value)))
                 for one in result.set_aside])
        if rejected:
            self._section(
                column, "error", "danger", "Not accepted by AmigoCloud",
                "%s in your copy. Fix the cause, then check in again."
                % (plural(len(rejected), "row") + (" stays" if len(rejected) == 1 else " stay")),
                [(self._label(ids), reason) for ids, reason in rejected])
        if conflicts:
            self._section(
                column, "conflict", "warning", "Changed by someone else too",
                "Choose which values to keep. Nothing of yours or theirs was overwritten.",
                [(self._label(ids), "") for ids in conflicts])
        if unknown:
            self._section(
                column, "offline", "warning", "Not confirmed",
                "AmigoCloud did not answer in time, so it is not known if these were saved. They "
                "stay in your list. Check in again when you are online; nothing will be sent "
                "twice.",
                [(self._label(ids), "") for ids in unknown])
        if not_sent:
            self._section(
                column, "upload", "warning", "Not sent yet",
                ("You stopped before these were sent. They" if result.stopped
                 else "These changes") + " are still in your list. Check in again to send them.",
                [(self._label(ids), "") for ids in not_sent])
        column.addStretch(1)
        self.result_area.setWidget(content)
        self.resolve_button.setText("Resolve %s" % plural(len(conflicts), "conflict"))
        self.resolve_button.setVisible(bool(conflicts))
        widgets.set_property(self.done_button, "kind", "plain" if conflicts else "primary")
        self.back_button.setVisible(bool(rejected or unknown or not_sent))
        self.pages.setCurrentIndex(2)
        (self.resolve_button if conflicts else self.done_button).setFocus()

    def _label(self, ids):
        return self.labels.get(ids) or "Row without a name"

    def _section(self, column, icon_name, tone, title, text, rows):
        icon = IconLabel(size=18)
        icon.show_icon(icon_name, tone)
        lines = QVBoxLayout()
        lines.setSpacing(3)
        lines.addWidget(label(title, bold=True, wrap=True))
        lines.addWidget(label(text, tone="muted", wrap=True))
        if rows:
            lines.addSpacing(3)
        for name, reason in rows[:LISTED]:
            line = label("%s: %s" % (name, reason) if reason else name, wrap=True)
            line.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            lines.addWidget(line)
        if len(rows) > LISTED:
            lines.addWidget(label("and %s more" % format(len(rows) - LISTED, ","), tone="muted"))
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(lines, 1)
        column.addLayout(row)

    # --- controller signals ---

    def _on_dataset(self, ds):
        if ds == self.ds and self._running != "check_in" and self.pages.currentIndex() == 0:
            if self._row() is None:
                self.close()
            else:
                # Several signals can arrive in a row; read the changes once.
                theme.later(self, self._reload_if_open)

    def _reload_if_open(self):
        if self.isVisible() and self.pages.currentIndex() == 0:
            self.reload()

    def _on_progress(self, ds, percent, text):
        if ds == self.ds:
            self.sending_bar.show_percent(percent)
            self.sending_text.setText(text)

    def _on_finished(self, ds, kind, result):
        if ds != self.ds:
            return
        if kind == "check_in" and self._running == "check_in":
            self._running = ""
            if result is None:
                self._back()
                self.failure.show_message("", "You stopped the check-in. Nothing was sent.",
                                          "warning")
            else:
                self.show_result(result)
        elif kind == "push_column":
            self._running = ""
            self.reload()

    def _on_failed(self, ds, title, message):
        if ds != self.ds:
            return
        self._running = ""
        self.pages.setCurrentIndex(0)
        self.reload()
        row = self._row()
        if row is not None and row.schema_changed:
            self.failure.show_message(title, message, "warning", "Get updates",
                                      lambda: self._leave("get_updates"))
        else:
            self.failure.show_message(title, message, "danger")

    def theme_changed(self):
        tint_buttons(self)
        self.failure.retint()
        self.warning.retint()
        if self.changes:
            self._fill_tree()
            self._show_columns()
