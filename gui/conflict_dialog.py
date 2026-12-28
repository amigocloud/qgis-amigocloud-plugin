"""Resolve conflicts one row at a time: original, yours, AmigoCloud's."""
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QButtonGroup, QDialog, QFrame, QGridLayout, QHBoxLayout, QPushButton, QSizePolicy,
    QStackedWidget, QVBoxLayout, QWidget)

from . import theme
from ._compat import AmigoError
from .widgets import (
    ElidedLabel, IconLabel, Notice, ValueLabel, button, fit_lines, label, literal,
    plain_scroll_area, plural, save_first, value_text)

INTRO = {
    "edited": "You and someone else changed the same fields of this row. Choose which value to "
              "keep for each one.",
    "deleted_here": "You deleted this row, but someone else has changed it on AmigoCloud since.",
    "deleted_there": "You edited this row, but someone else has deleted it on AmigoCloud.",
}
# (choice, what it does, what happens next)
DELETED = {
    "deleted_here": (
        ("mine", "Delete it anyway", "The row is removed from AmigoCloud when you check in."),
        ("theirs", "Keep the AmigoCloud version", "The row comes back to your copy.")),
    "deleted_there": (
        ("mine", "Keep my version", "The row is added to AmigoCloud again when you check in."),
        ("theirs", "Accept the deletion", "The row and your edits to it are removed from "
                                          "your copy.")),
}


class ChoiceButton(QPushButton):
    """A value you can pick. The check mark, not only the colour, shows the pick."""

    def __init__(self, text, name):
        super().__init__()
        self.full = text
        self.setCheckable(True)
        self.setAutoDefault(False)
        self.setProperty("kind", "choice")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(96)
        self.setAccessibleName(name)
        self.setToolTip(literal(text))
        self.toggled.connect(self._mark)

    def _mark(self, on):
        self.setIcon(theme.icon("check", theme.colors().accent) if on else theme.icon("blank"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        room = self.width() - 46  # borders, padding, the check mark and its gap
        # A plain "&" would be taken for a keyboard shortcut.
        self.setText(fit_lines(self.full, self.fontMetrics(), room).replace("&", "&&"))
        theme.later(self, self.updateGeometry)  # layouts ignore it during a resize


class ConflictDialog(theme.Themed, QDialog):
    switch = pyqtSignal(str)  # asks the panel for another action, "check_in"

    def __init__(self, controller, ds, parent=None):
        super().__init__(parent)
        self.controller, self.ds = controller, ds
        self.name = self._row().name
        self.conflicts = []
        self.choices = {}   # amigo_id -> {column: "mine"|"theirs"}, or "mine"|"theirs"
        self.index = 0
        self._running = False
        self.unread = False     # the copy could not be read
        self.groups = {}
        self.setObjectName("surface")
        self.setWindowTitle("Resolve conflicts: %s" % self.name)
        self.resize(760, 500)
        self.setMinimumSize(560, 340)

        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_row_page())
        self.pages.addWidget(self._build_done_page())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.pages)
        controller.datasetChanged.connect(self._on_dataset)
        controller.operationFinished.connect(self._on_finished)
        controller.failed.connect(self._on_failed)
        self.apply_theme()
        self.reload()

    def _row(self):
        return next((row for row in self.controller.datasets() if row.id == self.ds), None)

    def _build_row_page(self):
        page = QWidget()
        self.position = label(tone="muted")
        self.title = ElidedLabel(bold=True, scale=1.25)
        self.map_button = button("Show on map", on_click=self.zoom,
                                 tooltip="Zoom the map to this row")
        self.intro = label(wrap=True)
        self.failure = Notice()
        self.area = plain_scroll_area()
        self.previous = button("Previous", on_click=lambda: self.go(-1),
                               tooltip="Go back without losing your choices")
        self.next = button("Next", on_click=lambda: self.go(1),
                           tooltip="Skip this row for now")
        self.hint = label(tone="muted", wrap=True)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.keep_button = button("Keep these values", "primary", on_click=self.resolve)

        title_row = QHBoxLayout()
        title_row.addWidget(self.title, 1)
        title_row.addWidget(self.map_button)
        head = QVBoxLayout()
        head.setContentsMargins(16, 14, 16, 10)
        head.setSpacing(4)
        head.addWidget(self.position)
        head.addLayout(title_row)
        head.addWidget(self.intro)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(16, 10, 16, 16)
        bottom.setSpacing(8)
        bottom.addWidget(self.previous)
        bottom.addWidget(self.next)
        bottom.addWidget(self.hint, 1)
        bottom.addWidget(self.keep_button)
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addLayout(head)
        column.addWidget(self.failure)
        column.addWidget(self.area, 1)
        column.addLayout(bottom)
        return page

    def _build_done_page(self):
        page = QWidget()
        self.done_icon = IconLabel(size=32)
        self.done_text = label(tone="muted", wrap=True)
        self.close_button = button("Close", on_click=self.close)
        self.check_in_button = button("Check in…", "primary", on_click=self._go_check_in)
        column = QVBoxLayout(page)
        column.setContentsMargins(16, 16, 16, 16)
        column.setSpacing(8)
        column.addStretch(2)
        column.addWidget(self.done_icon)
        column.addWidget(label("All conflicts are resolved", bold=True, scale=1.25, wrap=True))
        column.addWidget(self.done_text)
        column.addStretch(3)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        row.addWidget(self.close_button)
        row.addWidget(self.check_in_button)
        column.addLayout(row)
        return page

    # --- content ---

    def reload(self):
        shown = self.current().amigo_id if self.conflicts else None
        try:
            self.conflicts = list(self.controller.conflicts(self.ds))
        except AmigoError as error:
            self.unread = True
            self.failure.show_message("Your copy could not be read", error.message, "danger",
                                      "Try again", self.reload)
            self.pages.setCurrentIndex(0)
            for one in (self.map_button, self.previous, self.next, self.keep_button):
                one.setEnabled(False)
            return
        if self.unread:
            self.unread = False
            self.failure.hide()
            self.map_button.setEnabled(True)
        ids = [conflict.amigo_id for conflict in self.conflicts]
        if shown in ids:
            self.index = ids.index(shown)
        self.index = max(0, min(self.index, len(ids) - 1))
        if self.conflicts:
            self.pages.setCurrentIndex(0)
            self.show_conflict()
        else:
            self._show_done()

    def current(self):
        return self.conflicts[self.index]

    def show_conflict(self):
        conflict = self.current()
        self.position.setText("Conflict %d of %d" % (self.index + 1, len(self.conflicts)))
        self.title.setText(conflict.label or "Row without a name")
        self.intro.setText(INTRO[conflict.kind])
        row = self._row()
        self.map_button.setVisible(conflict.fid is not None and row is not None
                                   and row.geo != "table")
        content = QFrame()
        content.setObjectName("surface")
        column = QVBoxLayout(content)
        column.setContentsMargins(16, 6, 16, 8)
        column.setSpacing(10)
        self.groups = {}
        if conflict.kind == "edited":
            column.addLayout(self._field_table(conflict))
        else:
            self._deleted_choice(column, conflict)
        column.addStretch(1)
        self.area.setWidget(content)
        self.previous.setVisible(len(self.conflicts) > 1)
        self.next.setVisible(len(self.conflicts) > 1)
        self._show_buttons()
        next(iter(self.groups.values()))["mine"].setFocus()

    def _values(self, field):
        if field.is_geometry:
            return "Original shape", "Your shape", "Their shape"
        return tuple(value_text(v, field.names) for v in (field.base, field.mine, field.theirs))

    @staticmethod
    def _title(field):
        return "Shape" if field.is_geometry else field.label or field.column

    def _title_label(self, field):
        result = ValueLabel(self._title(field))
        result.setToolTip("" if field.is_geometry else literal(field.column))
        return result

    def _grid(self, titles):
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        for i, title in enumerate(titles):
            grid.addWidget(label(title, bold=True), 0, i)
        grid.setColumnStretch(0, 3)
        for i in range(1, len(titles)):
            grid.setColumnStretch(i, 4)
        return grid

    def _field_table(self, conflict):
        grid = self._grid(("Column", "Original", "Yours", "AmigoCloud"))
        line = 1
        if len(conflict.fields) > 1:
            grid.addWidget(button("Use all mine", on_click=lambda: self.use_all("mine")), 1, 2)
            grid.addWidget(button("Use all theirs", on_click=lambda: self.use_all("theirs")), 1, 3)
            line = 2
        picked = self.choices.get(conflict.amigo_id, {})
        for field in conflict.fields:
            title = self._title(field)
            base, mine, theirs = self._values(field)
            grid.addWidget(self._title_label(field), line, 0)
            grid.addWidget(ValueLabel(base, "muted"), line, 1)
            group = QButtonGroup(self.area)
            for place, side, value, whose in ((2, "mine", mine, "yours"),
                                              (3, "theirs", theirs, "AmigoCloud")):
                choice = ChoiceButton(value, "%s, %s: %s" % (title, whose, value))
                choice.setChecked(picked.get(field.column) == side)
                choice._mark(choice.isChecked())
                choice.clicked.connect(
                    lambda *_, c=field.column, s=side: self._pick(c, s))
                group.addButton(choice)
                grid.addWidget(choice, line, place)
                self.groups.setdefault(field.column, {})[side] = choice
            line += 1
        return grid

    def _deleted_choice(self, column, conflict):
        picked = self.choices.get(conflict.amigo_id)
        group = QButtonGroup(self.area)
        for side, title, consequence in DELETED[conflict.kind]:
            choice = ChoiceButton(title, "%s. %s" % (title, consequence))
            choice.setToolTip(consequence)
            choice.setChecked(picked == side)
            choice._mark(choice.isChecked())
            choice.setMinimumWidth(210)
            choice.clicked.connect(lambda *_, s=side: self._pick(None, s))
            group.addButton(choice)
            self.groups.setdefault(None, {})[side] = choice
            row = QHBoxLayout()
            row.setSpacing(12)
            row.addWidget(choice, 2)
            row.addWidget(label(consequence, tone="muted", wrap=True), 3)
            column.addLayout(row)
        if not conflict.fields:
            return
        column.addSpacing(8)
        here = conflict.kind == "deleted_there"
        grid = self._grid(("Column", "Original", "Your edit" if here else "AmigoCloud now"))
        for line, field in enumerate(conflict.fields, 1):
            base, mine, theirs = self._values(field)
            grid.addWidget(self._title_label(field), line, 0)
            grid.addWidget(ValueLabel(base, "muted"), line, 1)
            grid.addWidget(ValueLabel(mine if here else theirs), line, 2)
        column.addLayout(grid)

    def _pick(self, column, side):
        ids = self.current().amigo_id
        if column is None:
            self.choices[ids] = side
        else:
            self.choices.setdefault(ids, {})[column] = side
        self._show_buttons()

    def use_all(self, side):
        for column, pair in self.groups.items():
            pair[side].setChecked(True)
            self._pick(column, side)

    def _missing(self):
        picked = self.choices.get(self.current().amigo_id)
        if self.current().kind != "edited":
            return 0 if picked in ("mine", "theirs") else 1
        return sum(1 for field in self.current().fields if field.column not in (picked or {}))

    def _show_buttons(self):
        missing = self._missing()
        edited = self.current().kind == "edited"
        self.previous.setEnabled(self.index > 0 and not self._running)
        self.next.setEnabled(self.index + 1 < len(self.conflicts) and not self._running)
        self.keep_button.setText("Keep these values" if edited else "Continue")
        self.keep_button.setEnabled(not missing and not self._running)
        if self._running:
            self.hint.setText("Saving your choice…")
        elif missing and edited:
            self.hint.setText("Choose a value for %s" % (
                "each field" if missing == len(self.current().fields) and missing > 1
                else plural(missing, "more field") if missing < len(self.current().fields)
                else "this field"))
        else:
            self.hint.setText("Choose what to do" if missing else "")

    def go(self, step):
        self.index += step
        self.show_conflict()

    def zoom(self):
        self.controller.zoom_to(self.ds, self.current().amigo_id)

    def resolve(self):
        if not save_first(self.controller, self.ds, self.name, self):
            return
        conflict = self.current()
        picked = self.choices[conflict.amigo_id]
        if isinstance(picked, dict):  # columns can have changed since they were picked
            picked = {field.column: picked[field.column] for field in conflict.fields}
        self._running = True
        self.failure.hide()
        self._show_buttons()
        self.controller.resolve(self.ds, conflict.amigo_id, picked)

    def _show_done(self):
        row = self._row()
        waiting = row is not None and row.pending.added + row.pending.edited + row.pending.deleted
        self.done_icon.show_icon("check", "accent")
        self.done_text.setText(
            "%s ready to check in to AmigoCloud."
            % (plural(waiting, "change") + (" is" if waiting == 1 else " are"))
            if waiting else "Your copy now matches AmigoCloud. There is nothing to check in.")
        self.check_in_button.setVisible(bool(waiting))
        self.pages.setCurrentIndex(1)
        (self.check_in_button if waiting else self.close_button).setFocus()

    def _go_check_in(self):
        self.close()
        self.switch.emit("check_in")

    # --- controller signals ---

    def _on_dataset(self, ds):
        if ds == self.ds:
            theme.later(self, self._reload_if_open)

    def _reload_if_open(self):
        if not self.isVisible() or self._running:
            return
        if self._row() is None:
            self.close()
        else:
            before = None if self.unread or self.pages.currentIndex() else self.conflicts
            try:
                same = list(self.controller.conflicts(self.ds)) == before
            except AmigoError:
                same = False
            if not same:
                self.reload()

    def _on_finished(self, ds, kind, result):
        if ds == self.ds and kind == "resolve":
            self._running = False
            self.reload()

    def _on_failed(self, ds, title, message):
        if ds == self.ds:
            self._running = False
            self.reload()
            if self.conflicts:
                self.failure.show_message(title, message, "danger")

    def theme_changed(self):
        self.failure.retint()
        if self.conflicts and self.pages.currentIndex() == 0 and not self.unread:
            self.show_conflict()
