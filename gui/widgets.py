"""Small shared widgets and wording helpers."""
import html
import re
import unicodedata
from datetime import datetime, timezone

from qgis.PyQt.QtCore import QEvent, QSize, Qt
from qgis.PyQt.QtGui import QPainter
from qgis.PyQt.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QToolButton, QVBoxLayout)

from . import theme

# --- wording -----------------------------------------------------------------


def plural(count, one, many=None):
    return "%s %s" % (format(count, ","), one if count == 1 else (many or one + "s"))


def size(value):
    """Results may carry a number or the list of ids."""
    return value if isinstance(value, int) else len(value or ())


def change_words(added, edited, deleted):
    parts = [(added, "added"), (edited, "edited"), (deleted, "deleted")]
    return ", ".join("%s %s" % (format(n, ","), word) for n, word in parts if n)


def ago(moment, now=None):
    """'just now', '2 min ago', '3 h ago', then a date. Takes a datetime or ISO text."""
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
        except ValueError:
            return moment
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    seconds = ((now or datetime.now(timezone.utc)) - moment).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return "%d min ago" % (seconds // 60)
    if seconds < 86400:
        return "%d h ago" % (seconds // 3600)
    return "on " + moment.astimezone().strftime("%d %b %Y").lstrip("0")


def plain(text):
    """For sorting and searching: no case and no accents."""
    letters = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in letters if not unicodedata.combining(c))


def value_text(value, names=None):
    """How a field value reads in the review and conflict tables. ``names``: what
    the layer's form shows for some values, such as the choices of a column."""
    if value is None:
        return "empty"
    if names and value in names:
        return names[value]
    if value == "":
        return "empty text"
    moment = re.fullmatch(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d:\d\d)(\.\d+)?Z", str(value))
    if moment:
        part = (moment[3] or "").rstrip("0").rstrip(".")
        return "%s %s%s UTC" % (moment[1], moment[2], part)
    return str(value)


def literal(text):
    """Text for a tooltip or the second line of a message box. Qt reads those as HTML when they
    look like it, and what other people typed must be shown, not run: an image could be loaded."""
    if "<" not in text and "&" not in text:
        return text
    return '<span style="white-space: pre-wrap">%s</span>' % html.escape(text)


OWN_COLUMNS_LOST = ("Deleted rows come back without the values of columns that exist only in "
                    "your copy.")


def has_own_columns(row):
    return bool(row.local_columns or row.kept_columns)


# --- widgets -----------------------------------------------------------------


def set_property(widget, name, value):
    """Set a style property and re-evaluate the style sheet for the widget."""
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def set_font(widget, bold, scale):
    font = widget.font()
    font.setBold(bold)
    if font.pointSizeF() > 0:  # negative when a theme sets the size in pixels
        font.setPointSizeF(font.pointSizeF() * scale)
    widget.setFont(font)


def draw_flags(*flags):
    """Text drawing flags as the plain number that Qt asks for (Qt 5 and 6)."""
    return sum(int(getattr(flag, "value", flag)) for flag in flags)


def label(text="", tone="text", bold=False, scale=1.0, wrap=False, parent=None):
    result = QLabel(text, parent)
    result.setTextFormat(Qt.TextFormat.PlainText)
    result.setProperty("tone", tone)
    result.setWordWrap(wrap)
    set_font(result, bold, scale)
    return result


class ElidedLabel(QLabel):
    """One line that shortens with an ellipsis instead of widening the panel."""

    def __init__(self, text="", tone="text", bold=False, scale=1.0, parent=None):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setProperty("tone", tone)
        set_font(self, bold, scale)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setText(text)

    def minimumSizeHint(self):
        return QSize(24, super().minimumSizeHint().height())

    def _elided(self):
        return self.fontMetrics().elidedText(
            self.text(), Qt.TextElideMode.ElideRight, self.contentsRect().width())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(self.contentsRect(),
                         draw_flags(Qt.AlignmentFlag.AlignVCenter, Qt.AlignmentFlag.AlignLeft),
                         self._elided())

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            self.setToolTip(literal(self.text()) if self._elided() != self.text() else "")
        return super().event(event)


def field(placeholder, name):
    result = QLineEdit()
    result.setProperty("kind", "field")
    result.setPlaceholderText(placeholder)
    result.setAccessibleName(name)
    result.setClearButtonEnabled(True)
    return result


def fit_lines(text, metrics, width, lines=3):
    """Wrap to at most `lines` lines; the last one ends in an ellipsis if text is left."""
    words, result = " ".join(text.split()).split(" "), []
    while words and len(result) < lines - 1:
        line = words.pop(0)
        while words and metrics.horizontalAdvance(line + " " + words[0]) <= width:
            line += " " + words.pop(0)
        result.append(metrics.elidedText(line, Qt.TextElideMode.ElideRight, width))
    if words:
        result.append(metrics.elidedText(" ".join(words), Qt.TextElideMode.ElideRight, width))
    return "\n".join(result)


def plain_scroll_area():
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setProperty("kind", "plain")
    return area


class ValueLabel(QLabel):
    """A field value: up to three lines, the whole text in the tooltip."""

    def __init__(self, text, tone="text"):
        super().__init__()
        self.full = text
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setProperty("tone", tone)
        self.setToolTip(literal(text))
        self.setMinimumWidth(40)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(fit_lines(self.full, self.fontMetrics(), self.width()))
        theme.later(self, self.updateGeometry)  # layouts ignore it during a resize


class IconLabel(QLabel):
    def __init__(self, name="", size=14, parent=None):
        super().__init__(parent)
        self._size = size
        self._name = self._color = None
        self.setFixedWidth(size)
        self.setMinimumHeight(size)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if name:
            self.show_icon(name)

    def show_icon(self, name, tone="muted"):
        color = getattr(theme.colors(), tone)
        if (name, color) != (self._name, self._color):
            self._name, self._color = name, color
            self.setPixmap(theme.pixmap(name, color, self._size))


def button(text, kind="plain", tooltip="", on_click=None, parent=None):
    """kind: "primary" (one per view) or "plain"."""
    result = QPushButton(text, parent)
    result.setProperty("kind", kind)
    result.setToolTip(tooltip)
    result.setAutoDefault(False)
    result.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    if on_click:
        result.clicked.connect(lambda *_: on_click())
    return result


def split_button(tooltip, on_click):
    """The small arrow at the right of a button that can do its work in other ways too."""
    result = QToolButton()
    result.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
    result.setProperty("kind", "split")
    result.setProperty("glyph", "chevron")
    result.setIconSize(theme.ICON_SIZE)
    result.setToolTip(tooltip)
    result.setAccessibleName(tooltip)
    result.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    result.clicked.connect(lambda *_: on_click())
    return result


def tick_box(text="", on_click=None):
    result = QCheckBox(text)
    result.setProperty("kind", "tick")
    if on_click:
        result.clicked.connect(lambda *_: on_click())
    return result


def names_words(names, most=3):
    """'A, B and C', or 'A, B, C and 7 more'."""
    names = list(names)
    shown, more = names[:most], len(names) - most
    if more > 0:
        return "%s and %d more" % (", ".join(shown), more)
    return " and ".join(filter(None, (", ".join(shown[:-1]), shown[-1] if shown else "")))


def icon_button(name, tooltip, on_click=None, parent=None):
    result = QToolButton(parent)
    result.setProperty("kind", "flat")
    result.setProperty("glyph", name)
    result.setIconSize(theme.ICON_SIZE)
    result.setToolTip(tooltip)
    result.setAccessibleName(tooltip)
    result.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    if on_click:
        result.clicked.connect(lambda *_: on_click())
    return result


def tint_buttons(root):
    """Give every icon button below `root` an icon in the current theme colours."""
    for child in root.findChildren(QToolButton):
        if child.property("glyph"):
            child.setIcon(theme.icon(child.property("glyph")))


class ThinProgress(QProgressBar):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("kind", "thin")
        self.setTextVisible(False)
        self.setFixedHeight(4)

    def show_percent(self, percent):
        """0-100, or a negative number while the total is unknown."""
        self.setRange(0, 0 if percent < 0 else 100)
        if percent >= 0:
            self.setValue(percent)


class Notice(QFrame):
    """A message strip: icon, text, up to two actions, and close."""

    ICONS = {"accent": "check", "warning": "warning", "danger": "error"}

    def __init__(self, closable=True, parent=None):
        super().__init__(parent)
        self.setObjectName("notice")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._action = self._other = None
        self._tone = "accent"
        self.icon = IconLabel(size=16)
        self.title = label(bold=True, wrap=True)
        self.text = label(wrap=True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.action = button("", on_click=lambda: self._run(self._action))
        self.other = button("", on_click=lambda: self._run(self._other))
        self.closer = icon_button("close", "Dismiss this message", self.hide)
        self.closer.setVisible(closable)
        column = QVBoxLayout()
        column.setSpacing(3)
        column.addWidget(self.title)
        column.addWidget(self.text)
        column.addWidget(self.action, 0, Qt.AlignmentFlag.AlignLeft)
        column.addWidget(self.other, 0, Qt.AlignmentFlag.AlignLeft)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 6, 8)
        row.setSpacing(8)
        row.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(column, 1)
        row.addWidget(self.closer, 0, Qt.AlignmentFlag.AlignTop)
        self.hide()

    def show_message(self, title, text="", tone="accent", action="", on_action=None,
                     other="", on_other=None):
        self._tone, self._action, self._other = tone, on_action, on_other
        self.title.setText(title)
        self.title.setVisible(bool(title))
        self.text.setText(text)
        self.text.setVisible(bool(text))
        self.action.setText(action)
        self.action.setVisible(bool(action))
        self.other.setText(other)
        self.other.setVisible(bool(other))
        set_property(self, "tone", tone)
        self.retint()
        self.show()

    def retint(self):
        self.icon.show_icon(self.ICONS[self._tone], self._tone)

    def _run(self, action):
        self.hide()
        action()


# --- questions ---------------------------------------------------------------


def question(parent, title, text, yes, no="Cancel", danger=False):
    """A yes/no box whose buttons say what they do. `no` is the safe default."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning if danger else QMessageBox.Icon.Question)
    box.setWindowTitle("AmigoCloud")
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(title)
    box.setInformativeText(literal(text))
    box.yes = box.addButton(yes, QMessageBox.ButtonRole.DestructiveRole if danger
                            else QMessageBox.ButtonRole.AcceptRole)
    box.no = box.addButton(no, QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(box.no if danger else box.yes)
    box.setEscapeButton(box.no)
    return box


def ask(parent, *args, **options):
    box = question(parent, *args, **options)
    box.exec()
    return box.clickedButton() is box.yes


def save_first(controller, ds, name, parent):
    """Offer to save unsaved layer edits. False means: do not continue."""
    if not controller.needs_save(ds):
        return True
    if not ask(parent, "Save your edits to %s first?" % name,
               "The layer has edits that are not saved yet.", "Save edits and continue"):
        return False
    saved, message = controller.save_edits(ds)
    if not saved:
        box = QMessageBox(QMessageBox.Icon.Warning, "AmigoCloud",
                          "Your edits could not be saved", parent=parent)
        box.setInformativeText(literal(message))
        box.exec()
    return saved
