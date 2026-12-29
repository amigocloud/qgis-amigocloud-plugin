"""One dataset in the panel: what state it is in and the one thing to do next."""
import re
from collections import namedtuple

from qgis.PyQt.QtCore import QRect, QRectF, Qt, pyqtSignal
from qgis.PyQt.QtGui import QPainter, QPainterPath, QPen
from qgis.PyQt.QtWidgets import (
    QBoxLayout, QFrame, QHBoxLayout, QLabel, QMenu, QSizePolicy, QVBoxLayout, QWidget)

from . import theme
from .widgets import (
    ElidedLabel, IconLabel, ThinProgress, ago, button, change_words, draw_flags, icon_button,
    literal, plural, set_font, set_property, split_button, tick_box)

CHECK_OUT_TIP = ("Copies the dataset to this computer so you can edit it.\n"
                 "It is not locked: other people can still edit it on AmigoCloud.")
AREA_TIP = ("Copies only what is inside the current map view.\n"
            "It is not locked: other people can still edit it on AmigoCloud.")

MARGINS = (11, 7, 7, 8)
TILE_GAP = 10
GAP = 5
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter

# icon/tone/text describe the state; action is the primary button's job.
Status = namedtuple("Status", "kind icon tone text action caption primary")
CAPTIONS = {
    "check_out": "Check out", "check_in": "Check in", "get_updates": "Get updates",
    "resolve": "Resolve", "open": "Show",
}


def geometry_words(row):
    one = {"point": "point", "line": "line", "polygon": "polygon"}.get(row.geo, "row")
    if row.feature_count is None:
        return {"row": "Table"}.get(one, one.capitalize() + "s")
    return plural(row.feature_count, one)


def can_be_picked(row):
    """Can it be one of several datasets to check out?"""
    return not row.checked_out and not row.busy


def updates_words(row):
    return plural(sum(row.remote), "update") + " from others"


def linked_words(row):
    """What the button says that checks out the datasets linked with this one."""
    return ("Check out %s too" % row.linked[0].replace("&", "&&") if len(row.linked) == 1
            else "Check out %d linked datasets" % len(row.linked))


def describe(row):
    """The state to show: busy, then a problem, then what the dataset needs."""
    if row.busy:
        return Status("busy", "", "muted", str(row.busy), None, "", False)
    status = _needs(row)
    if row.error:
        text = row.error
        if status.kind in ("pending", "conflicts"):     # an error must not hide these
            text = "%s. %s" % (status.text, text)
        return status._replace(kind="error", icon="error", tone="danger", text=text)
    return status


def _needs(row):
    """The first thing that applies, most urgent first."""
    pending = row.pending
    changes = pending.added + pending.edited + pending.deleted if row.checked_out else 0

    def status(kind, icon, tone, text, action):
        return Status(kind, icon, tone, text, action, CAPTIONS[action],
                      action in ("check_in", "resolve", "get_updates"))

    if not row.checked_out:
        words = geometry_words(row) + ("" if row.can_edit else ", view only")
        return status("available", "", "muted", words, "check_out")
    if pending.conflicts:
        return status("conflicts", "conflict", "warning",
                      plural(pending.conflicts, "conflict") + " to resolve", "resolve")
    if changes and row.can_edit:
        words = change_words(pending.added, pending.edited, pending.deleted)
        if pending.rejected:
            return status("pending", "warning", "warning",
                          "%s. %s rejected" % (words, format(pending.rejected, ",")), "check_in")
        return status("pending", "edited", "accent", words, "check_in")
    if changes:
        return status("pending", "lock", "warning",
                      change_words(pending.added, pending.edited, pending.deleted)
                      + ". You can't check in here", "open")
    if row.schema_changed:
        return status("columns", "columns", "accent", "Columns changed on AmigoCloud",
                      "get_updates")
    if any(row.remote):
        return status("updates", "download", "accent", updates_words(row), "get_updates")
    if row.local_columns:
        return status("local", "columns", "accent",
                      plural(len(row.local_columns), "new column") + " only in your copy",
                      "check_in")._replace(caption="Review", primary=False)
    words = "Up to date"
    if row.checked_at:
        words += ", checked " + ago(row.checked_at)
    return status("current", "check", "muted", words, "open")


class GeometryTile(QWidget):
    """Filled when the dataset is on this computer, an outline when it is not."""

    SIDE = 36

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(self.SIDE, self.SIDE)
        self._row = None

    def show_row(self, row):
        self._row = row
        where = "On this computer" if row.checked_out else "On AmigoCloud only"
        self.setToolTip("%s\n%s" % (geometry_words(row), where))
        self.update()

    def paintEvent(self, event):
        row, c = self._row, theme.colors()
        if row is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        box = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        shape = QPainterPath()
        shape.addRoundedRect(box, 6, 6)
        glyph = row.geo if row.geo in ("point", "line", "polygon") else "table"
        picture = row.thumbnail
        if picture is not None and not picture.isNull():
            painter.save()
            painter.setClipPath(shape)
            scaled = picture.scaled(self.size() * self.devicePixelRatioF(),
                                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                    Qt.TransformationMode.SmoothTransformation)
            scaled.setDevicePixelRatio(self.devicePixelRatioF())
            size = scaled.size() / scaled.devicePixelRatio()
            painter.drawPixmap(round((self.width() - size.width()) / 2),
                               round((self.height() - size.height()) / 2), scaled)
            painter.restore()
            painter.setPen(QPen(c.line, 1))
            painter.drawPath(shape)
            badge = QPainterPath()
            badge.addRoundedRect(QRectF(self.SIDE - 18, self.SIDE - 18, 18, 18), 4, 4)
            painter.fillPath(badge, c.fill if row.checked_out else c.surface)
            painter.drawPixmap(self.SIDE - 16, self.SIDE - 16, theme.pixmap(
                glyph, c.on_fill if row.checked_out else c.muted, 14))
            return
        if row.checked_out:
            painter.fillPath(shape, c.fill)
            color = c.on_fill
        else:
            painter.setPen(QPen(theme.mix(c.surface, c.text, 0.28), 1))
            painter.drawPath(shape)
            color = c.muted
        painter.drawPixmap(8, 8, theme.pixmap(glyph, color, 20))


class StatusText(QLabel):
    """Wrapped text that is always exactly as tall as its width asks for."""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        set_font(self, False, 0.92)

    def needed(self, width):
        # Not heightForWidth: that never goes below the height set last time.
        return self.fontMetrics().boundingRect(
            QRect(0, 0, max(width, 60), 9999),
            draw_flags(Qt.AlignmentFlag.AlignLeft, Qt.TextFlag.TextWordWrap),
            self.text()).height()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        theme.later(self, self._settle)

    def _settle(self):
        """The card estimates the width before the layout runs; this is the real one."""
        if self.height() != self.needed(self.width()):
            self.setFixedHeight(self.needed(self.width()))


class DatasetCard(QFrame):
    """Emits `requested(ds, action)`; the dock decides what an action does.

    While several datasets are being chosen it has a box to tick and no other buttons,
    and emits `picked(ds, ticked)`."""

    requested = pyqtSignal(int, str)
    picked = pyqtSignal(int, bool)
    moved = pyqtSignal(object, int)

    def __init__(self, ds, parent=None):
        super().__init__(parent)
        self.ds = ds
        self.row = self.status = None
        self.picking = False
        self.setObjectName("card")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        self.tick = tick_box()
        self.tick.toggled.connect(lambda on: self.picked.emit(self.ds, on))
        self.tick.hide()
        self.tile = GeometryTile()
        self.name = ElidedLabel(bold=True)
        self.flags = {}
        self.more = icon_button("more", "More actions", self.open_menu)
        self.status_icon = IconLabel()
        self.text = StatusText()
        self.text.setMinimumWidth(40)  # it wraps instead of widening the panel
        self.main = button("", on_click=self.run_primary)
        self.split = split_button("Other ways to check out",
                                  lambda: self._popup(self.area_menu(), self.split))
        self.progress = ThinProgress()
        self.cancel = button("Cancel", on_click=lambda: self.requested.emit(self.ds, "cancel"))

        top = QHBoxLayout()
        top.setSpacing(4)
        top.addWidget(self.name, 1)
        for name in ("download", "area", "lock"):
            self.flags[name] = IconLabel(name)
            top.addWidget(self.flags[name])
        top.addWidget(self.more)
        buttons = QHBoxLayout()
        buttons.setSpacing(0)
        buttons.addWidget(self.main)
        buttons.addWidget(self.split)
        buttons.addWidget(self.cancel)
        self.status_icon.setFixedHeight(self.text.fontMetrics().height())
        words = QHBoxLayout()
        words.setSpacing(GAP)
        words.addWidget(self.status_icon, 0, Qt.AlignmentFlag.AlignTop)
        words.addWidget(self.text, 1)
        self.bottom = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.bottom.addLayout(words, 1)
        self.bottom.addLayout(buttons)
        self.bottom.setAlignment(words, Qt.AlignmentFlag.AlignVCenter)
        self.bottom.setAlignment(buttons, RIGHT)
        self.bottom.setSpacing(GAP + 1)
        column = QVBoxLayout()
        column.setSpacing(2)
        column.addLayout(top)
        column.addLayout(self.bottom)
        column.addWidget(self.progress)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(*MARGINS)
        outer.setSpacing(TILE_GAP)
        outer.addWidget(self.tick, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(self.tile, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(column, 1)

    def show_row(self, row, redraw=False):
        status = describe(row)
        if not redraw and row == self.row and status == self.status:
            return  # the usual case when the whole list is checked again
        self.row, self.status = row, status
        busy = status.kind == "busy"
        picking = self.picking and can_be_picked(row)
        self.tick.setVisible(picking)
        self.tick.setAccessibleName("Select %s" % row.name)
        self.tile.show_row(row)
        self.name.setText(row.name)
        self._words = status.text
        set_property(self.text, "tone", status.tone if status.tone == "danger" else "muted"
                     if status.kind in ("available", "current", "busy") else "text")
        self.status_icon.setVisible(bool(status.icon))
        if status.icon:
            self.status_icon.show_icon(status.icon, status.tone)
        self.main.setVisible(not busy and not picking)
        self.main.setText(status.caption)
        self.main.setToolTip(self._tooltip(status))
        self.main.setAccessibleName("%s %s" % (status.caption, row.name))
        set_property(self.main, "kind", "primary" if status.primary else "plain")
        split = status.action == "check_out" and row.geo != "table"
        self.split.setVisible(split and not busy and not picking)
        set_property(self.main, "joined", "true" if split else "false")
        self.split.setIcon(theme.icon("chevron"))
        self.cancel.setVisible(busy and row.can_cancel)
        self.cancel.setEnabled(not row.stopping)
        self.cancel.setAccessibleName("Cancel, %s" % row.name)
        self.progress.setVisible(busy)
        self.progress.show_percent(row.progress if row.progress is not None else -1)
        self.more.setIcon(theme.icon("more"))
        self.more.setAccessibleName("More actions for %s" % row.name)
        self.more.setEnabled(not busy)
        self.more.setVisible(not picking)
        self._show_flags(row, status)
        self.setAccessibleName("%s, %s" % (row.name, status.text))
        self._fit()

    def pick(self, picking, ticked=False):
        """Start or stop being one of several to choose from."""
        if picking != self.picking:
            self.picking = picking
            self.show_row(self.row, redraw=True)
        if ticked != self.tick.isChecked():
            self.tick.blockSignals(True)
            self.tick.setChecked(ticked)
            self.tick.blockSignals(False)

    def show_progress(self, percent, text):
        self.progress.show_percent(percent)
        self._words = text
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        """Put the button beside the status when that takes at most two lines, else below it."""
        if self.status is None:
            return
        words = self._words
        full = (self.width() - MARGINS[0] - MARGINS[2] - GeometryTile.SIDE - TILE_GAP
                - (0 if self.tick.isHidden() else self.tick.sizeHint().width() + TILE_GAP)
                - (self.status_icon.width() + GAP if self.status.icon else 0))
        shown = [w for w in (self.main, self.split, self.cancel) if not w.isHidden()]
        beside = full - sum(w.sizeHint().width() for w in shown) - GAP - 1
        metrics = self.text.fontMetrics()
        if self.status.kind == "current" and metrics.horizontalAdvance(words) > beside:
            words = "Up to date"  # the footer says when that was checked
        # Break between "3 added," and "2 edited", never inside them or inside "1,204".
        words = re.sub(r"(?<=\d) ", "\u00a0", words)
        self.text.setText(re.sub(r"(?<=\d),(?=\d)", ",\u2060", words))
        longest = max(map(metrics.horizontalAdvance, words.split(" ")))
        two_lines = 2 * metrics.lineSpacing() + 2
        stacked = beside < longest or self.text.needed(beside) > two_lines
        self.bottom.setDirection(QBoxLayout.Direction.TopToBottom if stacked
                                 else QBoxLayout.Direction.LeftToRight)
        self.text.setFixedHeight(self.text.needed(full if stacked else beside))

    def _show_flags(self, row, status):
        waiting = any(row.remote) and row.checked_out and status.kind != "updates"
        flags = {
            "download": (waiting, "accent", updates_words(row)),
            "area": (row.checked_out and row.area_only, "muted",
                     "Only part of the dataset is on this computer"),
            "lock": (not row.can_edit, "muted",
                     "View only. " + (row.read_only_reason or "You can't edit this dataset.")),
        }
        for name, (shown, tone, tip) in flags.items():
            self.flags[name].setVisible(bool(shown))
            self.flags[name].setToolTip(literal(tip))
            self.flags[name].show_icon(name, tone)

    def _tooltip(self, status):
        return {
            "check_out": CHECK_OUT_TIP,
            "check_in": "Review your changes, then send them to AmigoCloud",
            "get_updates": "Bring in changes from AmigoCloud. Your own edits are kept.",
            "resolve": "Choose what to keep where you and someone else changed the same row",
            "open": "Show this dataset in the map",
        }.get(status.action, "")

    # --- actions ---

    def run_primary(self):
        if not self.tick.isHidden():
            self.tick.toggle()
        elif self.status and self.status.action:
            self.requested.emit(self.ds, self.status.action)

    def _add(self, menu, icon, text, action, enabled=True, tip=""):
        item = menu.addAction(theme.icon(icon), text)
        item.setEnabled(enabled)
        item.setToolTip(literal(tip))
        item.triggered.connect(lambda *_: self.requested.emit(self.ds, action))

    def area_menu(self):
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        self._add(menu, "download", "Everything", "check_out", tip=CHECK_OUT_TIP)
        self._add(menu, "area", "Only the area in the map", "check_out_area", tip=AREA_TIP)
        return menu

    def menu(self):
        """Everything that can be done with this dataset, in the same order every time."""
        row = self.row
        if not row.checked_out:
            menu = QMenu(self)
            menu.setToolTipsVisible(True)
            self._add(menu, "download", "Check out", "check_out", tip=CHECK_OUT_TIP)
            if row.geo != "table":
                self._add(menu, "area", "Check out only the area in the map", "check_out_area",
                          tip=AREA_TIP)
            return menu
        menu = QMenu(self)
        changes = row.pending.added + row.pending.edited + row.pending.deleted
        self._add(menu, "map", "Show in the map", "open")
        self._add(menu, "download", "Get updates", "get_updates")
        if row.linked:
            self._add(menu, "download", linked_words(row), "check_out_linked",
                      tip="Then you can see and choose the rows that belong together")
        menu.addSeparator()
        if row.pending.conflicts:
            self._add(menu, "conflict", "Resolve conflicts…", "resolve")
        self._add(menu, "upload", "Check in…", "check_in",
                  row.can_edit and bool(changes or row.local_columns))
        self._add(menu, "refresh", "Discard my changes…", "discard",
                  bool(changes or row.pending.conflicts))
        menu.addSeparator()
        self._add(menu, "deleted", "Remove from this computer…", "remove")
        return menu

    def open_menu(self):
        self._popup(self.menu(), self.more)

    def _popup(self, menu, anchor):
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.popup(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.run_primary()
        elif key == Qt.Key.Key_Menu:
            self.open_menu()
        elif key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            self.moved.emit(self, 1 if key == Qt.Key.Key_Down else -1)
        else:
            super().keyPressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if (event.button() == Qt.MouseButton.LeftButton and not self.tick.isHidden()
                and self.rect().contains(event.pos())):
            self.tick.toggle()

    def contextMenuEvent(self, event):
        if self.status.kind != "busy" and not self.picking:
            menu = self.menu()
            menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            menu.popup(event.globalPos())

    def mouseDoubleClickEvent(self, event):
        if self.row.checked_out and self.status.kind != "busy":
            self.requested.emit(self.ds, "open")
