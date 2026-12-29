"""Colours, icons and the style sheet, all derived from the QGIS palette.

Nothing here assumes a light theme: text colours are nudged until they are
readable on the current background, so the panel follows Night Mapping, Blend
of Gray and system dark mode alike.
"""
from collections import namedtuple
from pathlib import Path

from qgis.PyQt.QtCore import QByteArray, QEvent, QRectF, QSize, Qt, QTimer
from qgis.PyQt.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap
from qgis.PyQt.QtSvg import QSvgRenderer
from qgis.PyQt.QtWidgets import QApplication

ICONS = Path(__file__).parent / "icons"
LOGO = Path(__file__).parent.parent / "icon.png"
BRAND = QColor("#38b8b8")  # the teal of the plugin icon

Colors = namedtuple(
    "Colors", "dark bar surface text muted line hover accent fill on_fill warning danger")


def _luminance(color):
    def channel(value):
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
    return (0.2126 * channel(color.redF()) + 0.7152 * channel(color.greenF())
            + 0.0722 * channel(color.blueF()))


def contrast(a, b):
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def mix(a, b, share):
    """`share` of colour b over colour a."""
    return QColor(*(round(x + (y - x) * share) for x, y in
                    zip((a.red(), a.green(), a.blue()), (b.red(), b.green(), b.blue()))))


def readable(color, *backgrounds):
    """The closest shade of `color` that has a 4.5:1 contrast on every background."""
    target = QColor("white") if _luminance(backgrounds[0]) < 0.18 else QColor("black")
    for step in range(21):
        shade = mix(color, target, step / 20)
        if all(contrast(shade, background) >= 4.5 for background in backgrounds):
            return shade
    return target


_colors = (None, None)


def colors():
    global _colors
    palette = QApplication.palette()
    if _colors[0] != palette.cacheKey():
        _colors = (palette.cacheKey(), _derive(palette))
    return _colors[1]


def _derive(palette):
    surface = palette.color(QPalette.ColorRole.Base)
    text = palette.color(QPalette.ColorRole.Text)
    dark = _luminance(surface) < 0.18
    hover = mix(surface, text, 0.05)
    # Headers are a shade of the list, not the window colour: some themes have a
    # window colour on which their own text colour cannot be read.
    bar = mix(surface, text, 0.06)
    grounds = (surface, bar, hover)
    fill = BRAND if dark else readable(BRAND, QColor("white"))
    return Colors(
        dark=dark, bar=bar, surface=surface, text=text,
        muted=readable(mix(text, surface, 0.4), *grounds),
        line=mix(surface, text, 0.16), hover=hover,
        accent=readable(BRAND, *grounds), fill=fill,
        on_fill=QColor("#0c2223") if dark else QColor("white"),
        warning=readable(QColor("#c77700"), *grounds),
        danger=readable(QColor("#d0392b"), *grounds))


_cache = {}


def pixmap(name, color, size=16):
    ratio = QApplication.instance().devicePixelRatio()
    key = (name, color.name(), size, ratio)
    if key not in _cache:
        svg = (ICONS / (name + ".svg")).read_text().replace("currentColor", color.name())
        image = QPixmap(round(size * ratio), round(size * ratio))
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        QSvgRenderer(QByteArray(svg.encode())).render(
            painter, QRectF(0, 0, image.width(), image.height()))
        painter.end()
        image.setDevicePixelRatio(ratio)
        _cache[key] = image
    return _cache[key]


def icon(name, color=None, size=16):
    c = colors()
    result = QIcon(pixmap(name, color or c.muted, size))
    result.addPixmap(pixmap(name, mix(c.surface, c.text, 0.3), size), QIcon.Mode.Disabled)
    highlight = QApplication.palette().color(QPalette.ColorRole.Highlight)
    chosen = QColor("white") if contrast(QColor("white"), highlight) >= 2.5 else QColor("black")
    result.addPixmap(pixmap(name, chosen, size), QIcon.Mode.Selected)
    return result


ICON_SIZE = QSize(16, 16)


def stylesheet():
    c = colors()
    names = {key: value.name() for key, value in c._asdict().items() if key != "dark"}
    names["fill_hover"] = mix(c.fill, c.on_fill, 0.12).name()
    names["fill_down"] = mix(c.fill, QColor("black"), 0.15).name()
    names["button"] = mix(c.surface, c.text, 0.04).name()
    names["button_hover"] = mix(c.surface, c.text, 0.10).name()
    names["button_down"] = mix(c.surface, c.text, 0.17).name()
    names["button_line"] = mix(c.surface, c.text, 0.28).name()
    names["off"] = mix(c.surface, c.text, 0.45).name()
    names["warning_wash"] = mix(c.surface, c.warning, 0.12).name()
    names["danger_wash"] = mix(c.surface, c.danger, 0.10).name()
    names["accent_wash"] = mix(c.surface, c.fill, 0.12).name()
    names["focus"] = mix(c.surface, c.text, 0.75).name()
    names["folder"] = (ICONS / "box").as_posix()
    sheet = _SHEET
    for key in sorted(names, key=len, reverse=True):
        sheet = sheet.replace("@" + key, names[key])
    return sheet


# QToolButton/QPushButton rules match on the "kind" property only, so native
# controls inside the panel (inputs, menus, tables) keep the QGIS look.
_SHEET = """
#surface { background: @surface; border: none; }
#bar { background: @bar; border: none; border-bottom: 1px solid @line; }
#footer { background: @bar; border: none; border-top: 1px solid @line; }
#section { background: @bar; border: none; border-bottom: 1px solid @line; }
#card { background: @surface; border: 1px solid transparent; border-bottom: 1px solid @line; }
#card:hover { background: @hover; }
#card:focus { border: 1px solid @fill; }
QLabel[tone] { padding: 0; margin: 0; border: none; }
QScrollArea[kind="plain"] { border: none; background: @surface; }
QLabel[tone="text"] { color: @text; background: transparent; }
QLabel[tone="muted"] { color: @muted; background: transparent; }
QLabel[tone="accent"] { color: @accent; background: transparent; }
QLabel[tone="warning"] { color: @warning; background: transparent; }
QLabel[tone="danger"] { color: @danger; background: transparent; }

QPushButton[kind], QToolButton[kind="split"] {
  border: 1px solid @button_line; border-radius: 4px; padding: 3px 11px; margin: 0; outline: none;
  background: @button; color: @text; }
QPushButton[kind="plain"], QPushButton[kind="primary"], QToolButton[kind="split"] {
  min-height: 18px; }
QPushButton[kind]:hover, QToolButton[kind="split"]:hover { background: @button_hover; }
QPushButton[kind]:pressed, QToolButton[kind="split"]:pressed { background: @button_down; }
QPushButton[kind]:focus, QToolButton[kind="split"]:focus { border-color: @focus; }
QPushButton[kind="primary"] { background: @fill; border-color: @fill; color: @on_fill;
  font-weight: 600; }
QPushButton[kind="primary"]:hover { background: @fill_hover; }
QPushButton[kind="primary"]:pressed { background: @fill_down; }
QPushButton[kind="primary"]:focus { border: 2px solid @text; padding: 2px 10px; }
QPushButton[kind]:disabled { background: @button; border-color: @line; color: @off; }
QPushButton[joined="true"] { border-top-right-radius: 0; border-bottom-right-radius: 0; }
QToolButton[kind="split"] { border-left: none; padding: 3px 2px;
  border-top-left-radius: 0; border-bottom-left-radius: 0; }
QToolButton[kind="split"]::menu-indicator { image: none; }
QToolButton[kind="split"]:focus { border: 1px solid @focus; }

QPushButton[kind="choice"] { text-align: left; padding: 5px 9px; background: @surface; }
QPushButton[kind="choice"]:hover { background: @button_hover; }
QPushButton[kind="choice"]:checked { background: @accent_wash; border-color: @accent; }
QPushButton[kind="choice"]:focus { border-color: @focus; }

QLineEdit[kind="field"] { border: 1px solid @button_line; border-radius: 4px; padding: 4px 5px;
  background: @surface; color: @text; }
QLineEdit[kind="field"]:focus { border-color: @accent; }
QLineEdit[kind="field"]:disabled { color: @off; }

QToolButton[kind="flat"] { border: 1px solid transparent; border-radius: 4px; padding: 3px;
  background: transparent; }
QToolButton[kind="flat"]:hover { background: @button_hover; }
QToolButton[kind="flat"]:pressed { background: @button_down; }
QToolButton[kind="flat"]:focus { border-color: @focus; }
QToolButton[kind="flat"]::menu-indicator { image: none; }

QProgressBar[kind="thin"] { background: @line; border: none; border-radius: 2px;
  min-height: 4px; max-height: 4px; height: 4px; padding: 0; margin: 0; }
QProgressBar[kind="thin"]::chunk { background: @fill; border-radius: 2px; }

QCheckBox[kind="tick"] { color: @text; background: transparent; spacing: 6px; }
QTreeWidget[kind="checks"]::indicator, QCheckBox[kind="tick"]::indicator {
  width: 14px; height: 14px; border: 1px solid @muted; border-radius: 3px; background: @surface; }
QCheckBox[kind="tick"]::indicator:focus { border-color: @focus; }
QTreeWidget[kind="checks"]::indicator:checked, QCheckBox[kind="tick"]::indicator:checked {
  border: none; width: 16px; height: 16px; image: url("@folder/on.svg"); }
QTreeWidget[kind="checks"]::indicator:indeterminate,
QCheckBox[kind="tick"]::indicator:indeterminate {
  border: none; width: 16px; height: 16px; image: url("@folder/some.svg"); }

#notice { background: @accent_wash; border: none; border-bottom: 1px solid @line; }
#notice[tone="warning"] { background: @warning_wash; }
#notice[tone="danger"] { background: @danger_wash; }
#panel { background: @surface; border: 1px solid @line; border-radius: 4px; }
"""


def later(owner, callback):
    """Run after the current event. Dropped if `owner` is gone by then."""
    timer = QTimer(owner)
    timer.setSingleShot(True)
    timer.timeout.connect(callback)
    timer.timeout.connect(timer.deleteLater)
    timer.start(0)


class Themed:
    """Mixin for top-level pieces: applies the sheet now and on theme changes."""

    _theme_key = None

    def apply_theme(self):
        if self._theme_key is None:
            # With an application style sheet, as in QGIS, widgets are not told.
            changed = getattr(QApplication.instance(), "paletteChanged", None)
            if changed is not None:
                changed.connect(self._palette_changed)
        sheet = stylesheet()
        if sheet != self._theme_key:
            self._theme_key = sheet
            self.setStyleSheet(sheet)
            self.theme_changed()

    def theme_changed(self):
        """Redraw anything that is not covered by the style sheet (icons)."""

    def _palette_changed(self, *_):
        later(self, self.apply_theme)

    def changeEvent(self, event):
        super().changeEvent(event)
        if self._theme_key and event.type() == QEvent.Type.PaletteChange:
            # Not now: Qt is walking over the widgets that a redraw would replace.
            later(self, self.apply_theme)
