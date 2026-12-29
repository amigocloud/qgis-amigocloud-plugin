"""The panel and its dialogs, driven by a fake controller.

Render every state to PNG files, to look at them:

    python3 -m tests.test_gui OUTPUT_FOLDER ["Night Mapping"]
"""
import os
import re
import sys
import time
import unittest
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from qgis.PyQt.QtCore import QEvent, QObject, QPoint, Qt, pyqtSignal
    from qgis.PyQt.QtGui import (
        QColor, QHelpEvent, QKeyEvent, QPainter, QPalette, QPixmap, QTextDocument)
    from qgis.PyQt.QtWidgets import (
        QAbstractButton, QApplication, QLabel, QLineEdit, QMainWindow, QToolButton,
        QTreeWidgetItemIterator, QWidget)
except ImportError:
    raise unittest.SkipTest("PyQGIS is not installed")

from core.errors import CheckoutBusy
from core.schema import SchemaDiff
from core.store import Change, Conflict, ConflictField, Counts, FieldChange, Orphan
from core.sync import CheckinResult, UpdateResult
from gui import theme
from gui.card import describe
from gui.checkin_dialog import CheckinDialog
from gui.conflict_dialog import ConflictDialog
from gui.connect_page import recognise
from gui.dock import AmigoDock, updates_message
from gui.widgets import ElidedLabel, ago, literal, question, value_text

ROOT = Path(__file__).parent.parent
FAKE_TOKEN = "E:" + "Ab1" * 12 + "xy"
LINK = "https://app.amigocloud.com/dashboard/#/project-dashboard/123/datasets"
JARGON = re.compile(r"\b(pull|push|outbox|xmin|schema|commit|sync|amigo_id|dataset_\d+)", re.I)


@dataclass
class DatasetRow:
    """Same fields as bridge.controller.DatasetRow (checked by a test)."""
    id: int
    name: str
    geo: str = "point"
    feature_count: int = None
    checked_out: bool = False
    area_only: bool = False
    can_edit: bool = True
    read_only_reason: str = ""
    pending: Counts = field(default_factory=Counts)
    remote: tuple = (0, 0, 0)
    schema_changed: bool = False
    local_columns: list = field(default_factory=list)
    busy: str = None
    progress: int = 0
    error: str = ""
    synced_at: str = None
    last_updated: str = ""
    thumbnail: QPixmap = None
    checked_at: datetime = None
    can_cancel: bool = False
    stopping: bool = False
    kept_columns: list = field(default_factory=list)
    linked: list = field(default_factory=list)
    deletes_in: list = field(default_factory=list)


class FakeController(QObject):
    connectionChanged = pyqtSignal()
    datasetsChanged = pyqtSignal()
    datasetChanged = pyqtSignal(int)
    progress = pyqtSignal(int, int, str)
    operationFinished = pyqtSignal(int, str, object)
    failed = pyqtSignal(int, str, str)
    severalFinished = pyqtSignal(object)

    def __init__(self, rows=(), state="ready", project="Riverside field survey",
                 permission="ADMIN"):
        super().__init__()
        self.connection_state = state
        self.problem = "offline" if state == "error" else ""
        self.checked_at = None
        self.token_unprotected = False
        self.unreadable = False
        self.project_name = project
        self.identity_label = "ana@example.org"
        self.login_host = "app.amigocloud.com"
        self.login_email = ""
        self.uses_token = True
        self.permission = permission
        self.rows = list(rows)
        self.known_projects = []
        self.changes = {}
        self.conflicting = {}
        self.unsaved = set()
        self.calls = []

    def __getattr__(self, name):
        """Actions only record that they were asked for."""
        if name in ("connect_to", "log_in", "disconnect_account", "select_project", "refresh",
                    "check_out", "check_out_several",
                    "open_layer", "get_updates", "check_in", "resolve", "discard",
                    "remove_checkout", "push_column", "keep_column_local", "zoom_to", "cancel", "check_out_linked",
                    "cancel_connect", "forget_old_token"):
            return lambda *args, **options: self.calls.append((name,) + args + tuple(
                options.values()))
        raise AttributeError(name)

    def datasets(self):
        return self.rows

    def projects(self):
        return self.known_projects

    def project_link(self):
        return "https://app.amigocloud.com/projects/123"

    def pending(self, ds):
        self._read()
        return list(self.changes.get(ds, ()))

    def conflicts(self, ds):
        self._read()
        return list(self.conflicting.get(ds, ()))

    def _read(self):
        if self.unreadable:
            raise CheckoutBusy()

    def needs_save(self, ds):
        return ds in self.unsaved

    def save_edits(self, ds):
        self.unsaved.discard(ds)
        return True, ""

    def change(self, ds, **values):
        self.rows = [replace(row, **values) if row.id == ds else row for row in self.rows]
        self.datasetChanged.emit(ds)


# --- sample data ---


def uid(n):
    return "%032x" % n


def picture():
    image = QPixmap(200, 120)
    image.fill(QColor("#dfe8d5"))
    painter = QPainter(image)
    painter.fillRect(20, 30, 90, 60, QColor("#8fb996"))
    painter.fillRect(100, 10, 60, 90, QColor("#e0a458"))
    painter.end()
    return image


def every_state():
    R = DatasetRow
    here = dict(checked_out=True, feature_count=1204, synced_at="2026-01-02T03:04:05Z")
    return [
        R(1, "Hydrants", **here, pending=Counts(3, 2, 1)),
        R(2, "Inspection zones", "polygon", **here, pending=Counts(0, 4, 0, conflicts=2)),
        R(3, "Pipes", "line", **here, remote=(1, 3, 1)),
        R(4, "Valves", **here, schema_changed=True),
        R(5, "Manholes", **here),
        R(6, "Parcels in the historic centre and the northern industrial district 2026", "polygon",
          **here, area_only=True, can_edit=False,
          read_only_reason="Your token only allows viewing."),
        R(7, "Pumps", **here, busy="Getting updates, 1,200 of 4,100", progress=29,
          can_cancel=True),
        R(8, "Service requests", "table", **here, pending=Counts(0, 3, 0, rejected=1),
          remote=(2, 0, 0)),
        R(9, "Reservoirs", "polygon", **here,
          error="AmigoCloud did not answer. Your changes are safe on this computer."),
        R(10, "Aerial survey plots", "polygon", feature_count=88, thumbnail=picture()),
        R(11, "Bus stops", feature_count=1),
        R(12, "Contour lines", "line", feature_count=2104332),
        R(13, "Contractors", "table", feature_count=57),
        R(14, "Property boundaries published by the regional cadastre office", "polygon",
          feature_count=90211, can_edit=False, read_only_reason="This dataset is read only."),
        R(15, "Trees", busy="Starting", progress=-1, can_cancel=True),
        R(16, "Wells"),
    ]


def more_states():
    """The rarer ones."""
    R = DatasetRow
    here = dict(checked_out=True, feature_count=1204)
    return [
        R(21, "Bridges", **here, pending=Counts(0, 3, 0), error="Could not reach AmigoCloud. "
          "Check your internet connection."),
        R(22, "Culverts", "line", **here, can_cancel=True, stopping=True, progress=40,
          busy="Stopping. Waiting for AmigoCloud to confirm what was sent"),
        R(23, "Fences", "line", **here, busy="Discarding changes", progress=-1),
        R(24, "Lamps", **here, error="The copy on this computer was removed, perhaps in another "
          "QGIS window. Edits saved since then could not be kept."),
        R(25, "Signs", **here, checked_at=datetime.now(timezone.utc) - timedelta(minutes=4)),
    ]


def sample_changes():
    F = FieldChange
    return [
        Change(uid(1), "I", [F("name", None, "Hydrant 1044"), F("status", None, "New"),
                             F("pressure", None, 5.2), F("notes", None, None)],
               True, "Hydrant 1044", fid=1),
        Change(uid(2), "I", [F("name", None, "Hydrant 1045")], True, "Hydrant 1045", fid=2),
        Change(uid(3), "I", [], True, "", fid=3),
        Change(uid(4), "U", [F("status", "A", "R", "Condition", {"A": "Active",
                                                                "R": "Needs repair"}),
                             F("inspected_on", None, "2026-05-14", "Inspected on")],
               False, "Hydrant 17", fid=4),
        Change(uid(5), "U", [F("description", "Next to the old post office, behind the fence",
                               "Moved to the corner of Main Street and Second Avenue")],
               True, "Hydrant 203", fid=5),
        Change(uid(6), "D", [F("name", "Hydrant 9", None), F("status", "Retired", None)],
               False, "Hydrant 9"),
    ]


def unsavable_changes():
    """AmigoCloud sets some columns itself."""
    F = FieldChange
    return [
        Change(uid(4), "U", [F("number", 17, 18, "Number", writable=False),
                             F("status", "Active", "Retired", "Status")], False, "Hydrant 17", fid=4),
        Change(uid(5), "U", [F("number", 203, 204, "Number", writable=False)], False,
               "Hydrant 203", fid=5)]


def rejected_changes():
    changes = sample_changes()
    changes[3] = replace(changes[3], error='value "Needs repair" is not allowed in "status"')
    return changes


def sample_conflicts():
    F = ConflictField
    return [
        Conflict(uid(20), "edited", "Zone 12, riverside", [
            F("status", "O", "C", "U", label="Current status",
              names={"O": "Open", "C": "Closed", "U": "Under review"}),
            F("inspector", None, "Ana", "Luis"),
            F("description", "Fence damaged", "Fence repaired on the north side, gate still open",
              "Fence repaired, waiting for the final inspection of the gate"),
            F("wkb_geometry", b"a", b"b", b"c", is_geometry=True)], fid=20),
        Conflict(uid(21), "deleted_here", "Zone 14", [F("status", "Open", None, "Closed")]),
        Conflict(uid(22), "deleted_there", "Zone 15",
                 [F("status", "Open", "Closed", None), F("crew", "A", "B", None)], fid=22),
    ]


def app():
    if QApplication.instance() is None:
        from qgis.testing import start_app
        start_app()
    return QApplication.instance()


def settle():
    for _ in range(4):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def texts(root):
    """Every text a user can read below a widget, menus and tooltips included."""
    found = []
    for widget in [root] + root.findChildren(QWidget):
        found += [widget.toolTip(), widget.accessibleName(), widget.windowTitle()]
        if isinstance(widget, (QAbstractButton, QLabel)):
            found.append(widget.text())
        if isinstance(widget, QLineEdit):
            found.append(widget.placeholderText())
        if hasattr(widget, "invisibleRootItem"):
            it = QTreeWidgetItemIterator(widget)
            while it.value():
                found += [it.value().text(i) for i in range(3)]
                it += 1
    return [text for text in found if text]


class GuiCase(unittest.TestCase):
    def setUp(self):
        app()
        self.controller = FakeController(every_state())
        self.controller.changes[1] = sample_changes()
        self.controller.conflicting[2] = sample_conflicts()

    def dock(self, controller=None, width=300):
        dock = AmigoDock(controller or self.controller)
        self.addCleanup(self._drop, dock)
        dock.resize(width, 900)
        dock.show()
        settle()
        return dock

    def dialog(self, kind, ds):
        dialog = kind(self.controller, ds)
        self.addCleanup(self._drop, dialog)
        dialog.show()
        settle()
        return dialog

    @staticmethod
    def _drop(widget):
        widget.hide()
        widget.deleteLater()
        settle()

    def press(self, widget, key):
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(widget, QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier))
        settle()


class DescribeTest(unittest.TestCase):
    def test_each_state_has_one_action(self):
        rows = {row.id: describe(row) for row in every_state_without_pictures()}
        expected = {
            1: ("pending", "3 added, 2 edited, 1 deleted", "check_in"),
            2: ("conflicts", "2 conflicts to resolve", "resolve"),
            3: ("updates", "5 updates from others", "get_updates"),
            4: ("columns", "Columns changed on AmigoCloud", "get_updates"),
            5: ("current", "Up to date", "open"),
            7: ("busy", "Getting updates, 1,200 of 4,100", None),
            8: ("pending", "3 edited. 1 rejected", "check_in"),
            9: ("error", "AmigoCloud did not answer. Your changes are safe on this computer.",
                "open"),
            11: ("available", "1 point", "check_out"),
            12: ("available", "2,104,332 lines", "check_out"),
            13: ("available", "57 rows", "check_out"),
            14: ("available", "90,211 polygons, view only", "check_out"),
            16: ("available", "Points", "check_out"),
        }
        for ds, (kind, text, action) in expected.items():
            with self.subTest(ds=ds):
                self.assertEqual((rows[ds].kind, rows[ds].text, rows[ds].action),
                                 (kind, text, action))

    def test_priority(self):
        row = DatasetRow(1, "x", checked_out=True, busy="Working", error="Bad",
                         pending=Counts(1, 0, 0, conflicts=1), schema_changed=True,
                         remote=(1, 0, 0))
        order = []
        for off in ({}, {"busy": None}, {"error": ""}, {"pending": Counts(1)},
                    {"pending": Counts()}, {"schema_changed": False}, {"remote": (0, 0, 0)}):
            row = replace(row, **off)
            order.append(describe(row).kind)
        self.assertEqual(order, ["busy", "error", "conflicts", "pending", "columns", "updates",
                                 "current"])

    def test_changes_without_permission_cannot_be_sent(self):
        row = DatasetRow(1, "x", checked_out=True, can_edit=False, pending=Counts(1))
        self.assertEqual(describe(row).action, "open")

    def test_an_error_does_not_hide_the_changes(self):
        texts = {row.id: describe(row).text for row in more_states()}
        self.assertTrue(texts[21].startswith("3 edited. Could not reach"))
        self.assertEqual(describe(more_states()[0]).action, "check_in")
        self.assertEqual(texts[25], "Up to date, checked 4 min ago")
        row = DatasetRow(1, "x", checked_out=True, pending=Counts(conflicts=2), error="Bad.")
        self.assertEqual(describe(row).text, "2 conflicts to resolve. Bad.")

    def test_new_local_column(self):
        row = DatasetRow(1, "x", checked_out=True, local_columns=["crew"])
        self.assertEqual((describe(row).text, describe(row).caption, describe(row).action),
                         ("1 new column only in your copy", "Review", "check_in"))

    def test_values(self):
        self.assertEqual(value_text("2026-11-27T14:30:00.500Z"), "2026-11-27 14:30:00.5 UTC")
        self.assertEqual(value_text("2026-11-27T14:30:00.000Z"), "2026-11-27 14:30:00 UTC")
        self.assertEqual(value_text(None), "empty")
        self.assertEqual(value_text(0), "0")
        self.assertEqual(value_text("B", {"B": "Good"}), "Good")
        self.assertEqual(value_text("X", {"B": "Good"}), "X")
        self.assertEqual(value_text(0, {1: "Yes", 0: "No"}), "No")

    def test_ago(self):
        now = datetime(2026, 5, 14, 12, tzinfo=timezone.utc)
        self.assertEqual(ago(now, now), "just now")
        self.assertEqual(ago(now - timedelta(minutes=2), now), "2 min ago")
        self.assertEqual(ago("2026-05-14T09:00:00Z", now), "3 h ago")
        self.assertEqual(ago("2026-05-01T12:00:00Z", now), "on 1 May 2026")


def every_state_without_pictures():
    with mock.patch(__name__ + ".picture", return_value=None):
        return every_state()


class DockTest(GuiCase):
    def test_fits_a_narrow_panel(self):
        for controller in (self.controller, FakeController(state="none", project="")):
            dock = self.dock(controller)
            self.assertLessEqual(dock.minimumSizeHint().width(), 300)
            self.assertEqual(dock.width(), 300)

    def test_status_text_is_never_cut(self):
        dock = self.dock()
        for width in range(270, 480, 15):
            dock.resize(width, 900)
            settle()
            for card in dock.list_page.cards.values():
                self.assertGreaterEqual(card.text.height(), card.text.needed(card.text.width()),
                                        (width, card.row.name))

    def test_cards_stay_inside_the_panel(self):
        page = self.dock().list_page
        for card in page.cards.values():
            self.assertLessEqual(card.width(), page.scroll.viewport().width())
            for child in card.findChildren(QWidget):
                if child.isVisible():
                    right = child.mapTo(card, child.rect().bottomRight())
                    self.assertLessEqual(right.x(), card.width(), card.row.name)
                    self.assertLessEqual(right.y(), card.height(), card.row.name)

    def test_sections_and_buttons(self):
        page = self.dock().list_page
        self.assertEqual((page.mine.count.text(), page.others.count.text()), ("9", "7"))
        captions = {ds: card.main.text() for ds, card in page.cards.items()
                    if card.main.isVisible()}
        self.assertEqual(captions, {
            1: "Check in", 2: "Resolve", 3: "Get updates", 4: "Get updates", 5: "Show",
            6: "Show", 8: "Check in", 9: "Show", 10: "Check out", 11: "Check out",
            12: "Check out", 13: "Check out", 14: "Check out", 16: "Check out"})
        self.assertTrue(page.cards[11].split.isVisible())
        self.assertFalse(page.cards[13].split.isVisible(), "a table has no area")

    def test_buttons_call_the_controller(self):
        page = self.dock().list_page
        page.cards[11].main.click()
        page.cards[3].main.click()
        page.cards[5].main.click()
        page.cards[7].cancel.click()
        area = page.cards[11].area_menu().actions()[1]
        area.trigger()
        self.assertEqual(self.controller.calls, [
            ("check_out", 11), ("get_updates", 3), ("open_layer", 5), ("cancel", 7),
            ("check_out", 11, True)])

    def test_check_out_says_it_does_not_lock(self):
        page = self.dock().list_page
        self.assertIn("not locked", page.cards[11].main.toolTip())

    def test_one_dataset_changes_only_its_card(self):
        page = self.dock().list_page
        card = page.cards[5]
        card.setFocus()
        self.controller.change(5, pending=Counts(1))
        self.assertIs(page.cards[5], card)
        self.assertEqual(card.main.text(), "Check in")
        self.assertTrue(card.hasFocus())
        self.controller.change(11, checked_out=True)
        settle()
        self.assertEqual(page.mine.count.text(), "10")
        names = [c.row.name for c in page.visible_cards()[:10]]
        self.assertEqual(names, sorted(names, key=str.casefold))

    def test_progress(self):
        page = self.dock().list_page
        self.controller.progress.emit(7, 60, "Getting updates, 2,460 of 4,100")
        self.assertEqual(page.cards[7].progress.value(), 60)
        self.assertIn("2,460", page.cards[7].text.text().replace("\u2060", ""))
        self.assertEqual(page.cards[15].progress.maximum(), 0, "total unknown")

    def test_search(self):
        page = self.dock().list_page
        page.search.setText("con")
        self.assertEqual([c.row.id for c in page.visible_cards()], [12, 13])
        self.controller.change(16, name="Árboles")
        page.search.setText("arb")
        self.assertEqual([c.row.id for c in page.visible_cards()], [16])
        page.search.setText("zzz")
        self.assertIs(page.body.currentWidget(), page.message)
        self.assertIn("zzz", page.message.title.text())
        page.message.action.click()
        self.assertEqual(page.search.text(), "")
        self.assertIs(page.body.currentWidget(), page.scroll)

    def test_keyboard(self):
        dock = self.dock()
        dock.activateWindow()
        page = dock.list_page
        page.search.setFocus()
        page.search.setText("hydr")
        self.press(page.search, Qt.Key.Key_Return)
        self.assertTrue(page.cards[1].hasFocus())
        page.search.clear()
        self.press(page.cards[1], Qt.Key.Key_Down)
        self.assertTrue(page.cards[2].hasFocus())
        self.press(page.cards[2], Qt.Key.Key_Up)
        self.press(page.cards[1], Qt.Key.Key_Up)
        self.assertTrue(page.search.hasFocus())
        page.focus_card(page.cards[5])
        self.press(page.cards[5], Qt.Key.Key_Return)
        self.assertEqual(self.controller.calls, [("open_layer", 5)])

    def test_every_button_can_be_reached_and_named(self):
        dock = self.dock()
        self.controller.known_projects = [{"id": 1, "name": "One"}]
        for button in dock.findChildren(QAbstractButton):
            if button.metaObject().className() == "QToolButton" and button.property("glyph"):
                self.assertTrue(button.toolTip() and button.accessibleName(),
                                button.property("glyph"))
            if button.property("kind"):
                self.assertNotEqual(button.focusPolicy(), Qt.FocusPolicy.NoFocus, button.text())
        for card in dock.list_page.cards.values():
            self.assertIn(card.row.name, card.main.accessibleName() or card.row.name)

    def test_states_of_the_connection(self):
        controller = FakeController(state="none", project="")
        dock = self.dock(controller)
        self.assertIs(dock.pages.currentWidget(), dock.connect_page)
        controller.connection_state = "connecting"
        controller.connectionChanged.emit()
        self.assertIs(dock.pages.currentWidget(), dock.waiting)
        controller.project_name = "Riverside"
        controller.connectionChanged.emit()
        self.assertIs(dock.pages.currentWidget(), dock.list_page)
        self.assertIn("Loading", dock.list_page.message.title.text())
        controller.connection_state = "ready"
        controller.connectionChanged.emit()
        controller.datasetsChanged.emit()
        self.assertIn("No datasets yet", dock.list_page.message.title.text())
        self.assertEqual(dock.list_page.footer.text(), "Not checked yet")
        controller.checked_at = datetime.now(timezone.utc)
        controller.datasetsChanged.emit()
        self.assertEqual(dock.list_page.footer.text(), "Checked for updates just now")
        controller.rows = every_state()
        controller.datasetsChanged.emit()
        self.assertIs(dock.list_page.body.currentWidget(), dock.list_page.scroll)
        controller.connection_state, controller.problem = "error", "offline"
        controller.connectionChanged.emit()
        controller.failed.emit(0, "Offline", "No network.")
        self.assertTrue(dock.list_page.offline.isVisible())
        self.assertEqual(dock.list_page.footer.text(), "Offline. Last checked just now")
        self.assertIn("No network.", dock.list_page.offline.text.text())
        self.assertIs(dock.list_page.body.currentWidget(), dock.list_page.scroll,
                      "checked-out data stays usable offline")

    def test_refused_token_leads_to_a_new_one(self):
        controller = FakeController(every_state(), state="error")
        controller.problem = "token"
        dock = self.dock(controller)
        controller.failed.emit(0, "Could not connect", "AmigoCloud did not accept this token.")
        page, form = dock.list_page, dock.connect_page
        self.assertEqual(page.offline.title.text(), "Your token was not accepted")
        self.assertEqual(page.footer.text(), "Not connected")
        self.assertFalse(page.offline.other.isVisible())
        page.offline.action.click()
        self.assertIs(dock.pages.currentWidget(), form)
        self.assertEqual(form.link.text(), controller.project_link())
        controller.connectionChanged.emit()         # a check in the background
        self.assertIs(dock.pages.currentWidget(), form, "stays while the user is typing")
        form.form_back.click()
        self.assertIs(dock.pages.currentWidget(), page)
        self.assertTrue(page.offline.isVisible())
        page.offline.action.click()
        form.token.setText(FAKE_TOKEN)
        form.connect_button.click()
        self.assertEqual(controller.calls, [("connect_to", FAKE_TOKEN, form.link.text())])
        controller.connection_state, controller.project_name = "connecting", ""
        controller.connectionChanged.emit()
        self.assertTrue(form.cancel_button.isVisible())
        controller.connection_state = "error"
        controller.connectionChanged.emit()
        controller.failed.emit(0, "Could not connect", "Wrong again.")
        self.assertTrue(form.problem.isVisible())
        form.form_back.click()
        self.assertEqual(controller.calls[-1], ("cancel_connect",))
        dock.change_connection()
        form.token.setText(FAKE_TOKEN)
        form.connect_button.click()
        controller.connection_state, controller.project_name = "ready", "Riverside"
        controller.connectionChanged.emit()
        self.assertIs(dock.pages.currentWidget(), page)
        self.assertEqual(form.token.text(), "")
        self.assertIn("Change token…", [a.text() for a in dock.account_menu().actions()])

    def test_locked_token_offers_both_ways(self):
        controller = FakeController(every_state(), state="error")
        controller.problem = "password"
        dock = self.dock(controller)
        notice = dock.list_page.offline
        self.assertEqual((notice.action.text(), notice.other.text()),
                         ("Enter master password", "Paste the token again"))
        notice.action.click()
        self.assertEqual(controller.calls, [("refresh",)])
        dock._on_connection()
        notice.other.click()
        self.assertIs(dock.pages.currentWidget(), dock.connect_page)

    def test_unprotected_token_is_mentioned_once(self):
        controller = FakeController(every_state())
        controller.token_unprotected = True
        dock = self.dock(controller)
        notice = dock.list_page.notice
        self.assertEqual(notice.title.text(), "Your token is not protected")
        notice.action.click()
        self.assertEqual(controller.calls, [("forget_old_token",)])
        controller.connectionChanged.emit()
        self.assertFalse(notice.isVisible())

    def test_linked_datasets_are_offered(self):
        self.controller.change(1, linked=["Visits"])
        dock = self.dock()
        self.controller.operationFinished.emit(1, "check_out", 5)
        notice = dock.list_page.notice
        self.assertIn("Its rows are linked with Visits.", notice.text.text())
        self.assertEqual(notice.action.text(), "Check out Visits too")
        notice.action.click()
        self.assertEqual(self.controller.calls, [("check_out_linked", 1)])
        self.controller.change(1, linked=["Photos", "Visits"])
        self.controller.operationFinished.emit(1, "check_out", 5)
        self.assertIn("linked with Photos and Visits.", notice.text.text())
        self.assertIn("Check out 2 linked datasets",
                      [a.text() for a in dock.list_page.cards[1].menu().actions()])

    def test_choose_several(self):
        page = self.dock().list_page
        cards, bar = page.cards, page.pick_bar
        self.assertFalse(bar.isVisible())
        page.pick_button.click()
        settle()
        self.assertTrue(bar.isVisible())
        self.assertFalse(page.pick_button.isVisible() or page.mine.isVisible())
        # Trees (15) is already on its way.
        self.assertEqual({ds for ds, card in cards.items() if card.tick.isVisible()},
                         {10, 11, 12, 13, 14, 16})
        self.assertFalse(cards[11].main.isVisible() or cards[11].split.isVisible()
                         or cards[11].more.isVisible())
        self.assertEqual((bar.count.text(), bar.start.isEnabled()), ("0 selected", False))

        cards[13].tick.click()
        self.assertFalse(bar.menu().actions()[1].isEnabled(), "a table has no area")
        self.press(cards[11], Qt.Key.Key_Space)
        self.assertEqual((bar.count.text(), bar.start.text(), bar.all.checkState()),
                         ("2 selected", "Check out 2", Qt.CheckState.PartiallyChecked))
        page.search.setText("con")              # Contour lines and Contractors
        bar.all.click()
        self.assertEqual(page.picked, {11, 12, 13})
        self.assertEqual(bar.all.checkState(), Qt.CheckState.Checked)
        bar.all.click()
        self.assertEqual(page.picked, {11}, "only what the search shows")
        page.search.clear()
        bar.all.click()
        self.controller.change(16, busy="Starting")     # in another way, meanwhile
        self.assertEqual(page.picked, {10, 11, 12, 13, 14})
        bar.start.click()
        self.assertEqual(self.controller.calls,
                         [("check_out_several", [10, 11, 12, 13, 14], False)])
        self.assertFalse(bar.isVisible() or cards[11].tick.isVisible())
        self.assertTrue(cards[11].main.isVisible() and page.mine.isVisible())

        page.start_picking()
        self.assertEqual(page.picked, set(), "starts empty again")
        cards[10].tick.click()
        bar.menu().actions()[1].trigger()
        self.assertEqual(self.controller.calls[-1], ("check_out_several", [10], True))
        page.start_picking()
        bar.cancel.click()
        self.assertIsNone(page.picked)

    def test_choosing_several_fits_and_ends(self):
        dock = self.dock()
        page = dock.list_page
        page.start_picking()
        settle()
        self.assertEqual(dock.width(), 300)
        for card in page._can_pick():
            self.assertGreaterEqual(card.text.height(), card.text.needed(card.text.width()))
        self.controller.rows = [row for row in self.controller.rows if row.checked_out]
        self.controller.datasetsChanged.emit()
        self.assertFalse(page.pick_bar.isVisible())
        self.assertFalse(page.pick_button.isVisible(), "nothing to choose from")

    def test_several_have_one_message(self):
        notice = self.dock().list_page.notice
        R = lambda **lists: mock.Mock(**dict(dict(done=[], empty=[], failed=[], stopped=[],
                                                  problem=""), **lists))
        self.controller.severalFinished.emit(R(stopped=[10, 11]))
        self.assertFalse(notice.isVisible(), "the user stopped them all")
        self.controller.severalFinished.emit(R(done=[1, 2, 3, 4, 5]))
        self.assertEqual(notice.title.text(), "5 datasets checked out")
        self.controller.severalFinished.emit(R(
            done=[1], empty=[1], failed=[11, 12], stopped=[10, 13, 14, 16], problem="No network"))
        self.assertEqual(notice.title.text(), "1 dataset checked out")
        self.assertIn("Nothing in this area of the map: Hydrants.", notice.text.text())
        self.assertIn("Not checked out: Bus stops and Contour lines. The reason is shown on each "
                      "one.", notice.text.text())
        self.assertRegex(notice.text.text(), "Not started: Aerial survey plots, Contractors, "
                                             "Property.* and 1 more")
        self.controller.severalFinished.emit(R(failed=[11]))
        self.assertEqual(notice.title.text(), "No dataset was checked out")

    def test_words_for_people_who_cannot_edit(self):
        controller = FakeController(every_state(), permission="COLLECT")
        dock = self.dock(controller)
        self.assertIn("view only in QGIS", dock.list_page.account.text())
        self.assertIn("view only in QGIS", recognise("C:" + FAKE_TOKEN[2:], LINK)[1])
        controller.operationFinished.emit(6, "check_out", 5)
        shown = dock.list_page.notice.text.text()
        self.assertIn("does not include editing", shown)
        self.assertNotIn("check in", shown)

    def test_area_check_out_says_what_it_brought(self):
        dock = self.dock()
        notice = dock.list_page.notice
        self.controller.change(5, area_only=True)
        self.controller.operationFinished.emit(5, "check_out", 12)
        self.assertTrue(notice.text.text().startswith("12 rows in this area of the map. Edit"))
        self.controller.operationFinished.emit(5, "check_out", 0)
        self.assertEqual(notice.title.text(), "There is nothing in this area of the map")
        with mock.patch("gui.widgets.ask", return_value=True):
            notice.action.click()
        self.assertEqual(self.controller.calls, [("remove_checkout", 5)])

    def test_cancel_is_only_offered_when_it_works(self):
        dock = self.dock(FakeController(more_states()))
        cards = dock.list_page.cards
        self.assertFalse(cards[23].cancel.isVisible(), "discarding can't be stopped")
        self.assertTrue(cards[22].cancel.isVisible())
        self.assertFalse(cards[22].cancel.isEnabled(), "already stopping")

    def test_windows_close_when_the_connection_is_dropped(self):
        dock = self.dock()
        dock.run(1, "check_in")
        dock.dialogs[1].send_button.click()
        self.controller.change(1, busy="Checking in")
        with mock.patch("gui.widgets.ask", return_value=False) as ask:
            dock._disconnect()
        self.assertIn("Still working on Hydrants, Pumps, Trees", ask.call_args[0][2])
        self.controller.connection_state, self.controller.project_name = "none", ""
        self.controller.connectionChanged.emit()
        settle()
        self.assertEqual(dock.dialogs, {})

    def test_copy_that_cannot_be_read(self):
        dock = self.dock()
        self.controller.unreadable = True
        with mock.patch("gui.widgets.ask", return_value=True) as ask:
            dock.run(1, "discard")
            ask.assert_not_called()
            self.assertIn("could not be read", dock.list_page.notice.text.text())
            dock.run(1, "remove")
            self.assertIn("will be lost: 3 added, 2 edited, 1 deleted", ask.call_args[0][2])
            dock.run(2, "remove")
            self.assertIn("will be lost: 4 edited and 2 conflicts", ask.call_args[0][2])
            dock.run(5, "remove")
            self.assertIn("If it has changes, they will be lost", ask.call_args[0][2])
        self.assertEqual([c[0] for c in self.controller.calls], ["remove_checkout"] * 3)

    def test_discard_warns_about_columns_that_exist_only_here(self):
        dock = self.dock()
        with mock.patch("gui.widgets.ask", return_value=False) as ask:
            dock.run(1, "discard")
            self.assertNotIn("only in your copy", ask.call_args[0][2])
            self.controller.change(1, kept_columns=["crew"])
            dock.run(1, "discard")
            self.assertIn("only in your copy", ask.call_args[0][2])

    def test_failure_is_said_once(self):
        dock = self.dock()
        notice = dock.list_page.notice
        self.controller.failed.emit(5, "Could not get updates", "No answer.")
        self.controller.change(5, error="No answer.")
        settle()
        self.assertFalse(notice.isVisible())
        self.controller.failed.emit(4, "Could not show the layer", "The file is missing.")
        settle()
        self.assertTrue(notice.isVisible())
        self.assertEqual(notice.text.text(), "The file is missing.")

    def test_unsaved_edits_are_offered_first(self):
        dock = self.dock()
        self.controller.unsaved = {3}
        with mock.patch("gui.widgets.ask", return_value=False) as ask:
            dock.run(3, "get_updates")
            self.assertEqual(ask.call_args[0][3], "Save edits and continue")
            self.assertEqual(self.controller.calls, [])
        with mock.patch("gui.widgets.ask", return_value=True):
            dock.run(3, "get_updates")
        self.assertEqual(self.controller.calls, [("get_updates", 3)])

    def test_destructive_actions_ask(self):
        dock = self.dock()
        with mock.patch("gui.widgets.ask", return_value=False) as ask:
            for action in ("discard", "remove"):
                dock.run(1, action)
                self.assertTrue(ask.call_args[1]["danger"])
                self.assertIn("6 change", " ".join(ask.call_args[0][1:3]))
            dock._disconnect()
            self.assertEqual(self.controller.calls, [])
        with mock.patch("gui.widgets.ask", return_value=True):
            dock.run(1, "discard")
            dock.run(1, "remove")
            dock._disconnect()
        self.assertEqual(self.controller.calls, [
            ("discard", 1, None), ("remove_checkout", 1), ("disconnect_account",)])

    def test_discard_counts_what_was_just_saved(self):
        dock = self.dock()
        self.controller.unsaved = {1}

        def save(ds):
            self.controller.unsaved = set()
            self.controller.changes[1].append(Change(uid(9), "D", [], False, "Hydrant 10"))
            return True, ""
        self.controller.save_edits = save
        with mock.patch("gui.widgets.ask", return_value=True) as ask:
            dock.run(1, "discard")
        self.assertEqual(ask.call_args[0][1], "Discard 7 changes to Hydrants?")
        self.assertIn("3 added, 2 edited, 2 deleted", ask.call_args[0][2])
        self.assertEqual(self.controller.calls, [("discard", 1, None)])

    def test_conflicts_count_as_changes_that_can_be_lost(self):
        dock = self.dock()
        with mock.patch("gui.widgets.ask", return_value=False) as ask:
            dock.run(2, "discard")
            self.assertEqual(ask.call_args[0][1], "Discard 3 changes to Inspection zones?")
            dock.run(2, "remove")
            self.assertIn("3 changes not checked in will be lost: 3 conflicts",
                          ask.call_args[0][2])

    def test_dialogs_open_once_and_lead_to_each_other(self):
        dock = self.dock()
        dock.run(2, "resolve")
        first = dock.dialogs[2]
        dock.run(2, "resolve")
        self.assertIs(dock.dialogs[2], first)
        self.controller.conflicting[2] = []
        self.controller.change(2, pending=Counts(0, 3))
        settle()
        first.check_in_button.click()
        self.assertIsInstance(dock.dialogs[2], CheckinDialog)
        dock.dialogs[2].close()
        settle()
        self.assertEqual(dock.dialogs, {})

    def test_check_in_ends_after_its_window_was_closed(self):
        dock = self.dock()
        dock.run(1, "check_in")
        dock.dialogs[1].send_button.click()
        dock.dialogs[1].close()
        self.controller.operationFinished.emit(1, "check_in", mixed_result())
        notice = dock.list_page.notice
        self.assertEqual(notice.title.text(), "Hydrants: 3 of 7 changes checked in")
        self.assertEqual(notice.text.text(), "1 conflict to resolve.")
        self.assertEqual(notice.action.text(), "Resolve")
        self.controller.operationFinished.emit(1, "check_in", CheckinResult(
            already_there=[uid(1), uid(2)]))
        self.assertEqual(notice.title.text(), "Hydrants: All 2 changes are on AmigoCloud")
        self.controller.operationFinished.emit(1, "check_in", stopped_result())
        self.assertEqual(notice.title.text(), "Hydrants: 2 of 6 changes checked in")
        self.assertEqual(notice.action.text(), "Review")

    def test_updates_message(self):
        diff = SchemaDiff(added=[mock.Mock(label="crew")], removed=[], retyped=[], changed_meta=[])
        title, text, tone = updates_message("Pipes", UpdateResult(
            added=2, changed=1, removed=0, merged=1, conflicts=[uid(1)], schema=diff, orphans=[]))
        self.assertEqual(title, "Pipes: 3 updates received")
        self.assertEqual(text, "Columns added: crew. 1 row with your own edits kept. "
                               "1 conflict to resolve.")
        self.assertEqual(tone, "warning")
        title, text, tone = updates_message("Pipes", UpdateResult(conflicts=[uid(1)]))
        self.assertEqual((title, text, tone), ("Pipes: 1 conflict to resolve", "", "warning"))
        self.assertEqual(updates_message("Pipes", UpdateResult(orphans=2))[1],
                         "2 edits were set aside in your copy, because the columns changed.")

    def test_many_datasets(self):
        rows = [DatasetRow(i, "Dataset %d" % i, feature_count=i) for i in range(500)]
        controller = FakeController(rows)
        started = time.monotonic()
        dock = self.dock(controller)
        self.assertLess(time.monotonic() - started, 8)
        started = time.monotonic()
        controller.datasetsChanged.emit()
        settle()
        self.assertLess(time.monotonic() - started, 1.5)
        started = time.monotonic()
        dock.list_page.search.setText("499")
        settle()
        self.assertLess(time.monotonic() - started, 1)


class ConnectTest(GuiCase):
    def test_log_in(self):
        controller = FakeController(state="none", project="")
        dock = self.dock(controller)
        page = dock.connect_page
        self.assertTrue(page.email.isVisible())
        self.assertFalse(page.token.isVisible())
        self.assertFalse(page.server.isVisible())
        self.assertEqual(page.password.box.echoMode(), QLineEdit.EchoMode.Password)
        self.assertEqual((page.connect_button.text(), page.connect_button.isEnabled()),
                         ("Log in", False))
        page.email.setText(" ana@example.org ")
        self.assertFalse(page.connect_button.isEnabled())
        page.password.box.setText(" spaces count ")
        page.connect_button.click()
        self.assertEqual(controller.calls, [("log_in", "ana@example.org", " spaces count ")])
        controller.connection_state = "connecting"
        controller.connectionChanged.emit()
        self.assertEqual(page.connect_button.text(), "Logging in…")
        self.assertFalse(page.switch.isVisible())
        self.assertFalse(page.password.box.isEnabled())
        controller.connection_state = "error"
        controller.connectionChanged.emit()
        controller.failed.emit(0, "Could not connect", "Not accepted.")
        self.assertTrue(page.problem.isVisible())
        self.assertTrue(page.connect_button.isEnabled())
        page.connect_button.click()
        controller.connection_state = "ready"
        controller.known_projects = [{"id": 7, "name": "Roads"}]
        controller.connectionChanged.emit()
        self.assertEqual(page.steps.currentIndex(), 1)
        self.assertEqual(page.password.box.text(), "")

    def test_both_ways_to_connect(self):
        page = self.dock(FakeController(state="none", project="")).connect_page
        page.switch.click()
        self.assertTrue(page.token.isVisible())
        self.assertFalse(page.email.isVisible())
        self.assertEqual((page.connect_button.text(), page.switch.text()),
                         ("Connect", "Use email and password"))
        page.switch.click()
        self.assertTrue(page.email.isVisible())

    def test_login_that_ended(self):
        controller = FakeController(every_state(), state="error")
        controller.problem, controller.uses_token = "login", False
        controller.login_email, controller.login_host = "ana@example.org", "maps.example.org"
        dock = self.dock(controller)
        controller.failed.emit(0, "Could not connect", "Your AmigoCloud login has ended.")
        notice, page = dock.list_page.offline, dock.connect_page
        self.assertEqual((notice.title.text(), notice.action.text()),
                         ("You are not logged in", "Log in"))
        notice.action.click()
        self.assertEqual(page.email.text(), "ana@example.org")
        self.assertEqual(page.server.text(), "Server maps.example.org.")
        self.assertIn("https://maps.example.org/accounts/password", page.forgot.text())
        self.assertTrue(page.password.box.isVisible())
        words = [a.text() for a in dock.account_menu().actions()]
        self.assertIn("Log out…", words)
        self.assertIn("Log in as someone else…", words)
        page.password.box.setText("secret")
        page.form_back.click()
        self.assertEqual(page.password.box.text(), "")
        controller.problem = "password"
        controller.connectionChanged.emit()
        self.assertEqual(notice.other.text(), "Log in again")

    def test_recognise(self):
        self.assertEqual(recognise("", ""), ("muted", ""))
        for boxes in ((FAKE_TOKEN, LINK), (LINK + "\n" + FAKE_TOKEN, ""),
                      ("", FAKE_TOKEN + " " + LINK)):
            self.assertEqual(recognise(*boxes),
                             ("accent", "Token found, can edit. Project\u00a0123."))
        self.assertEqual(recognise("E:short", LINK)[0], "danger")
        self.assertEqual(recognise("", LINK)[0], "muted")
        self.assertIn("project link too", recognise(FAKE_TOKEN, "")[1])

    def test_connect(self):
        controller = FakeController(state="none", project="")
        dock = self.dock(controller)
        page = dock.connect_page
        page.switch.click()
        self.assertFalse(page.connect_button.isEnabled())
        page.token.setText(FAKE_TOKEN)
        page.link.setText(LINK)
        page.connect_button.click()
        self.assertEqual(controller.calls, [("connect_to", FAKE_TOKEN, LINK)])
        controller.connection_state = "connecting"
        controller.connectionChanged.emit()
        self.assertIs(dock.pages.currentWidget(), page)
        self.assertFalse(page.connect_button.isEnabled())
        for height in (900, 640, 420):
            dock.resize(300, height)
            controller.connectionChanged.emit()
            settle()
            self.assertFalse(page.cancel_button.visibleRegion().isEmpty(), height)
        page.cancel_button.click()
        self.assertEqual(controller.calls[-1], ("cancel_connect",))
        controller.connection_state = "none"
        controller.connectionChanged.emit()
        self.assertFalse(page.cancel_button.isVisible())
        self.assertEqual(page.token.text(), FAKE_TOKEN)
        controller.connection_state = "error"
        controller.connectionChanged.emit()
        controller.failed.emit(0, "Could not connect", "AmigoCloud did not accept this token.")
        self.assertTrue(page.problem.isVisible())
        self.assertIn("did not accept", page.problem.text.text())
        self.assertTrue(page.connect_button.isEnabled())
        self.assertEqual(page.token.text(), FAKE_TOKEN, "nothing has to be typed again")
        self.assertFalse(any(FAKE_TOKEN in text for text in texts(dock)
                             if text != page.token.text()))

    def test_token_is_forgotten_once_connected(self):
        controller = FakeController(state="none", project="")
        dock = self.dock(controller)
        dock.connect_page.token.setText(FAKE_TOKEN)
        dock.connect_page.secret.reveal.click()
        controller.connection_state, controller.project_name = "ready", "Riverside"
        controller.connectionChanged.emit()
        self.assertEqual(dock.connect_page.token.text(), "")
        self.assertEqual(dock.connect_page.token.echoMode(), QLineEdit.EchoMode.Password)

    def test_choose_a_project(self):
        controller = FakeController(state="ready", project="")
        controller.known_projects = [{"id": 7, "name": "Water"}, {"id": 8, "name": "Parks"}]
        dock = self.dock(controller)
        page = dock.connect_page
        self.assertEqual(page.projects.item(0).text(), "Parks")
        page.filter.setText("wat")
        page.choose_button.click()
        self.assertEqual(controller.calls, [("select_project", 7)])


class CheckinTest(GuiCase):
    def test_totals_follow_the_ticks(self):
        dialog = self.dialog(CheckinDialog, 1)
        self.assertEqual(dialog.send_button.text(), "Check in 6 changes")
        self.assertEqual(dialog.summary.text(), "Will send 3 added, 2 edited, 1 deleted.")
        added = dialog.tree.topLevelItem(0)
        added.setCheckState(0, Qt.CheckState.Unchecked)
        settle()
        self.assertEqual(dialog.send_button.text(), "Check in 3 changes")
        self.assertIn("3 changes stay here", dialog.summary.text())
        for item in list(dialog._change_items())[3:5]:
            item.setCheckState(0, Qt.CheckState.Unchecked)
        settle()
        self.assertEqual(dialog.send_button.text(), "Check in 1 change")
        dialog.send_button.click()
        self.assertEqual(self.controller.calls, [("check_in", 1, [uid(6)])])
        self.assertEqual(dialog.pages.currentIndex(), 1)

    def test_group_box_follows_its_rows(self):
        dialog = self.dialog(CheckinDialog, 1)
        group = dialog.tree.topLevelItem(0)
        self.assertEqual(group.checkState(0), Qt.CheckState.Checked)
        group.child(0).setCheckState(0, Qt.CheckState.Unchecked)
        settle()
        self.assertEqual(group.checkState(0), Qt.CheckState.PartiallyChecked)
        group.setCheckState(0, Qt.CheckState.Checked)
        settle()
        self.assertEqual(len(dialog.ticked()), 6)
        for i in range(group.childCount()):
            group.child(i).setCheckState(0, Qt.CheckState.Unchecked)
        settle()
        self.assertEqual(group.checkState(0), Qt.CheckState.Unchecked)

    def test_changes_that_can_never_be_saved(self):
        self.controller.changes[1] = unsavable_changes()
        dialog = self.dialog(CheckinDialog, 1)
        shown = " ".join(texts(dialog.tree))
        self.assertIn("Number (can't be saved)", shown)
        self.assertIn("This change can't be saved on AmigoCloud", shown.replace("\n", " "))
        rows = {item.text(0): item for item in dialog._change_items()}
        self.assertFalse(rows["Hydrant 203"].flags() & Qt.ItemFlag.ItemIsUserCheckable)
        self.assertEqual(dialog.send_button.text(), "Check in 1 change")
        self.assertEqual(dialog.summary.text(), "Will send 1 edited.")
        dialog.send_button.click()
        self.assertEqual(self.controller.calls, [("check_in", 1, [uid(4)])])
        self.controller.changes[1] = unsavable_changes()[1:]
        dialog = self.dialog(CheckinDialog, 1)
        self.assertFalse(dialog.send_button.isEnabled())
        self.assertIn("can't be saved", dialog.summary.text())
        self.assertTrue(dialog.discard_button.isEnabled())

    def test_names_of_linked_datasets_and_rows_are_plain_text(self):
        evil = '<img src="//evil.example/x.png"> A & B'
        self.controller.change(1, linked=[evil], deletes_in=[evil])
        self.controller.changes[1] = [
            Change(uid(1), "U", [FieldChange("tree", "Tree", uid(8), uid(9),
                                             {uid(8): evil, uid(9): evil})], False, "Row", fid=1),
            Change(uid(2), "D", [], False, "Row", fid=None)]
        dialog = self.dialog(CheckinDialog, 1)
        self.assertIn(evil, dialog.summary.text())
        self.assertEqual(dialog.summary.textFormat(), Qt.TextFormat.PlainText)
        item = next(i for i in dialog._change_items() if i.childCount())
        dialog._fill_row(item)
        for child in range(item.childCount()):
            for column in range(3):
                self.assertNotIn("<img", item.child(child).toolTip(column))
        dock = self.dock()
        self.controller.operationFinished.emit(1, "check_out", 5)
        notice = dock.list_page.notice
        self.assertIn(evil, notice.text.text())
        self.assertEqual(notice.text.textFormat(), Qt.TextFormat.PlainText)
        self.assertIn("A && B", notice.action.text())

    def test_deleting_rows_that_others_need(self):
        self.controller.change(1, deletes_in=["Visits"])
        dialog = self.dialog(CheckinDialog, 1)
        words = "AmigoCloud also deletes the rows linked to the deleted ones in Visits."
        self.assertIn(words, dialog.summary.text())
        dialog.unticked = {c.amigo_id for c in dialog.changes if c.op == "D"}
        dialog._show_totals()
        self.assertNotIn(words, dialog.summary.text())

    def test_labels_and_choices_are_shown_like_in_the_form(self):
        dialog = self.dialog(CheckinDialog, 1)
        line = list(dialog._change_items())[3].child(0)
        self.assertEqual([line.text(i) for i in range(3)], ["Condition", "Active", "Needs repair"])
        self.assertEqual(line.toolTip(0), "status")

    def test_copy_that_cannot_be_read(self):
        self.controller.unreadable = True
        dialog = self.dialog(CheckinDialog, 1)
        self.assertEqual(dialog.failure.title.text(), "Your copy could not be read")
        self.assertNotIn("no changes", dialog.summary.text())
        self.assertFalse(dialog.columns.isVisible())
        self.assertFalse(dialog.send_button.isEnabled())
        self.controller.unreadable = False
        dialog.failure.action.click()
        self.assertFalse(dialog.failure.isVisible())
        self.assertEqual(dialog.send_button.text(), "Check in 6 changes")
        self.assertTrue(dialog.send_button.isEnabled())

    def test_every_result_says_why(self):
        for result, title, words in (
                (CheckinResult(already_there=[uid(4), uid(5), uid(6)]),
                 "All 3 changes are on AmigoCloud", "so nothing had to be sent"),
                (CheckinResult(edited=1, already_there=[uid(4)]),
                 "All 2 changes are on AmigoCloud", "Already saved"),
                (stopped_result(), "2 of 6 changes checked in", "You stopped before"),
                (CheckinResult(set_aside=[Orphan(uid(5), "number", 204, "", "")]),
                 "These changes can't be saved on AmigoCloud", "Hydrant 203: number, 204"),
                (CheckinResult(), "There was nothing left to check in", "")):
            dialog = self.dialog(CheckinDialog, 1)
            dialog.show_result(result)
            settle()
            self.assertEqual(dialog.result_title.text(), title)
            self.assertIn(words, " ".join(texts(dialog.result_area)))

    def test_stopped_before_anything_was_sent(self):
        dialog = self.dialog(CheckinDialog, 1)
        dialog.send_button.click()
        self.controller.operationFinished.emit(1, "check_in", None)
        self.assertEqual(dialog.pages.currentIndex(), 0)
        self.assertIn("Nothing was sent", dialog.failure.text.text())

    def test_ticks_survive_new_edits(self):
        dialog = self.dialog(CheckinDialog, 1)
        next(dialog._change_items()).setCheckState(0, Qt.CheckState.Unchecked)
        self.controller.changes[1].append(Change(uid(9), "D", [], False, "Hydrant 10"))
        self.controller.datasetChanged.emit(1)
        settle()
        self.assertEqual(dialog.send_button.text(), "Check in 6 changes")
        self.assertNotIn(uid(1), [c.amigo_id for c in dialog.ticked()])

    def test_conflicting_rows_are_left_out(self):
        self.controller.changes[2] = [Change(uid(20), "U", [], True, "Zone 12"),
                                      Change(uid(30), "U", [], True, "Zone 30")]
        dialog = self.dialog(CheckinDialog, 2)
        self.assertEqual(dialog.send_button.text(), "Check in 1 change")
        self.assertIn("3 conflicting rows are left out", dialog.warning.text.text())

    def test_unsaved_edits_are_reviewed_before_sending(self):
        dialog = self.dialog(CheckinDialog, 1)
        self.controller.unsaved = {1}

        def save(ds):
            self.controller.unsaved = set()
            self.controller.changes[1].append(Change(uid(9), "D", [], False, "Hydrant 10"))
            return True, ""
        self.controller.save_edits = save
        with mock.patch("gui.widgets.ask", return_value=True):
            dialog.send_button.click()
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(dialog.send_button.text(), "Check in 7 changes")
        dialog.send_button.click()
        self.assertEqual(len(self.controller.calls), 1)

    def test_result(self):
        dialog = self.dialog(CheckinDialog, 1)
        dialog.send_button.click()
        self.controller.operationFinished.emit(1, "check_in", mixed_result())
        settle()
        shown = " ".join(texts(dialog.result_area))
        self.assertEqual(dialog.result_title.text(), "3 of 7 changes checked in")
        for words in ("Hydrant 17: value", "Hydrant 203", "Hydrant 9", "nothing will be sent",
                      "Not sent yet"):
            self.assertIn(words, shown)
        self.assertEqual(dialog.resolve_button.text(), "Resolve 1 conflict")
        dialog.back_button.click()
        self.assertEqual(dialog.pages.currentIndex(), 0)

    def test_failure_returns_to_the_list(self):
        dialog = self.dialog(CheckinDialog, 1)
        dialog.send_button.click()
        self.controller.failed.emit(1, "Nothing was sent", "No network.")
        self.assertEqual(dialog.pages.currentIndex(), 0)
        self.assertTrue(dialog.failure.isVisible())
        self.assertTrue(dialog.send_button.isEnabled())

    def test_changed_columns_lead_to_get_updates(self):
        dialog = self.dialog(CheckinDialog, 1)
        asked = []
        dialog.switch.connect(asked.append)
        dialog.send_button.click()
        self.controller.change(1, schema_changed=True)
        self.controller.failed.emit(1, "Could not check in", "Columns changed on AmigoCloud.")
        dialog.failure.action.click()
        self.assertEqual(asked, ["get_updates"])

    def test_local_columns(self):
        self.controller.change(1, local_columns=["crew_notes", "photo_ref"])
        dialog = self.dialog(CheckinDialog, 1)
        self.assertIn("New column “crew_notes” exists only in your copy.", texts(dialog))
        buttons = {b.text(): b for b in dialog.columns.findChildren(QAbstractButton)}
        buttons["Keep only here"].click()
        self.assertEqual(self.controller.calls[-1], ("keep_column_local", 1, "photo_ref"))
        buttons = {b.text(): b for b in dialog.columns.findChildren(QAbstractButton)}
        buttons["Add to AmigoCloud"].click()
        self.assertEqual(self.controller.calls[-1], ("push_column", 1, "photo_ref"))
        self.assertFalse(dialog.send_button.isEnabled(), "one thing at a time")
        self.controller.operationFinished.emit(1, "push_column", None)
        self.assertTrue(dialog.send_button.isEnabled())
        self.controller.permission = "EDIT"
        dialog.reload()
        settle()
        buttons = {b.text(): b for b in dialog.columns.findChildren(QAbstractButton)}
        self.assertFalse(buttons["Add to AmigoCloud"].isEnabled())

    def test_thousands_of_changes(self):
        self.controller.changes[5] = [
            Change(uid(100 + i), "U", [FieldChange("status", "Open", "Closed")], False,
                   "Manhole %d" % i, fid=i) for i in range(5000)]
        started, told = time.monotonic(), []
        with mock.patch.object(CheckinDialog, "_on_ticked", autospec=True,
                               side_effect=CheckinDialog._on_ticked) as ticked:
            dialog = self.dialog(CheckinDialog, 5)
            dialog.tree.itemChanged.connect(lambda *_: told.append(1))
            dialog.tree.topLevelItem(0).setCheckState(0, Qt.CheckState.Unchecked)
            settle()
        self.assertEqual((ticked.call_count, len(told)), (1, 1), "not once per row")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(dialog.ticked(), [])
        row = next(dialog._change_items())
        self.assertEqual(row.childCount(), 0, "field lines are made when a row is unfolded")
        row.setExpanded(True)
        self.assertEqual([row.child(0).text(i) for i in range(3)], ["status", "Open", "Closed"])

    def test_show_and_discard_one_row(self):
        dialog = self.dialog(CheckinDialog, 1)
        self.assertEqual(dialog._current_change().amigo_id, uid(1))
        rows = list(dialog._change_items())
        dialog.tree.setCurrentItem(rows[3].child(0))
        dialog.show_button.click()
        with mock.patch("gui.widgets.ask", return_value=True):
            dialog.discard_button.click()
        self.assertEqual(self.controller.calls, [("zoom_to", 1, uid(4)), ("discard", 1, [uid(4)])])
        dialog.tree.setCurrentItem(rows[5])
        self.assertFalse(dialog.show_button.isEnabled(), "a deleted row is not on the map")


class ConflictTest(GuiCase):
    def test_nothing_is_preselected(self):
        dialog = self.dialog(ConflictDialog, 2)
        self.assertFalse(dialog.keep_button.isEnabled())
        self.assertFalse(any(b.isChecked() for pair in dialog.groups.values()
                             for b in pair.values()))

    def test_choose_per_field(self):
        dialog = self.dialog(ConflictDialog, 2)
        dialog.use_all("theirs")
        dialog.groups["status"]["mine"].click()
        dialog.go(1)
        dialog.go(-1)
        self.assertTrue(dialog.groups["status"]["mine"].isChecked(), "choices are remembered")
        self.assertFalse(dialog.groups["status"]["theirs"].isChecked())
        dialog.keep_button.click()
        self.assertEqual(self.controller.calls, [("resolve", 2, uid(20), {
            "status": "mine", "inspector": "theirs", "description": "theirs",
            "wkb_geometry": "theirs"})])
        self.assertFalse(dialog.keep_button.isEnabled())
        del self.controller.conflicting[2][0]
        self.controller.operationFinished.emit(2, "resolve", None)
        self.assertEqual(dialog.title.text(), "Zone 14")
        dialog.groups[None]["mine"].click()
        dialog.keep_button.click()
        self.assertEqual(self.controller.calls[-1], ("resolve", 2, uid(21), "mine"))

    def test_labels_and_choices_are_shown_like_in_the_form(self):
        dialog = self.dialog(ConflictDialog, 2)
        self.assertEqual({side: b.full for side, b in dialog.groups["status"].items()},
                         {"mine": "Closed", "theirs": "Under review"})
        shown = {w.full: w.toolTip() for w in dialog.area.findChildren(QLabel)
                 if hasattr(w, "full")}
        self.assertEqual(shown["Current status"], "status")

    def test_copy_that_cannot_be_read(self):
        self.controller.unreadable = True
        dialog = self.dialog(ConflictDialog, 2)
        self.assertEqual(dialog.pages.currentIndex(), 0, "not 'all conflicts are resolved'")
        self.assertTrue(dialog.failure.isVisible())
        self.assertFalse(dialog.keep_button.isEnabled())
        self.controller.datasetChanged.emit(2)
        settle()
        self.controller.unreadable = False
        dialog.failure.action.click()
        self.assertEqual(dialog.title.text(), "Zone 12, riverside")
        self.assertFalse(dialog.failure.isVisible())

    def test_last_one_leads_to_check_in(self):
        dialog = self.dialog(ConflictDialog, 2)
        asked = []
        dialog.switch.connect(asked.append)
        self.controller.conflicting[2] = []
        self.controller.operationFinished.emit(2, "resolve", None)
        self.assertEqual(dialog.pages.currentIndex(), 1)
        self.assertEqual(dialog.done_text.text(), "4 changes are ready to check in to AmigoCloud.")
        dialog.check_in_button.click()
        self.assertEqual(asked, ["check_in"])

    def test_long_values_are_not_cut(self):
        dialog = self.dialog(ConflictDialog, 2)
        dialog.resize(560, 420)
        settle()
        for pair in dialog.groups.values():
            for choice in pair.values():
                self.assertGreaterEqual(choice.height(), choice.sizeHint().height())


class LiteralTest(GuiCase):
    """What other people typed is shown as it is. Qt would read it as HTML and load the image."""
    EVIL = '<img src="//evil.example/x.png">\nA & B'

    def assert_literal(self, tips):
        found = [tip for tip in tips if "evil.example" in tip]
        self.assertTrue(found)
        for tip in found:
            document = QTextDocument()
            document.setHtml(tip)
            self.assertNotIn("<img", tip)
            self.assertEqual(document.toPlainText(), self.EVIL)

    def test_plain_text_stays_as_it_is(self):
        self.assertEqual(literal("One line\nand another"), "One line\nand another")

    def test_review(self):
        self.controller.changes[1] = [Change(uid(1), "U", [
            FieldChange(self.EVIL, self.EVIL, self.EVIL, self.EVIL)], False, self.EVIL,
            error=self.EVIL, fid=1)]
        dialog = self.dialog(CheckinDialog, 1)
        item = next(iter(dialog._change_items()))
        dialog._fill_row(item)
        line = item.child(item.childCount() - 1)
        self.assert_literal([item.toolTip(0)] + [line.toolTip(i) for i in range(3)])
        self.assertNotIn("<img", item.child(0).toolTip(0))

    def test_conflicts(self):
        self.controller.conflicting[2] = [Conflict(uid(20), "edited", self.EVIL, [
            ConflictField(self.EVIL, self.EVIL, self.EVIL + "1", self.EVIL + "2")], fid=20)]
        dialog = self.dialog(ConflictDialog, 2)
        tips = [w.toolTip() for w in dialog.findChildren(QWidget)]
        self.assertTrue([tip for tip in tips if "evil.example" in tip])
        self.assertFalse([tip for tip in tips if "<img" in tip])

    def test_projects_shortened_lines_and_questions(self):
        controller = FakeController(state="ready", project="")
        controller.known_projects = [{"id": 7, "name": self.EVIL}]
        page = self.dock(controller).connect_page
        short = ElidedLabel(self.EVIL)
        self.addCleanup(self._drop, short)
        short.resize(30, 20)
        QApplication.sendEvent(short, QHelpEvent(QEvent.Type.ToolTip, QPoint(1, 1), QPoint(1, 1)))
        box = question(None, self.EVIL, self.EVIL, "Yes")
        self.addCleanup(self._drop, box)
        self.assert_literal([page.projects.item(0).toolTip(), short.toolTip(),
                             box.informativeText()])


class RulesTest(GuiCase):
    def test_no_jargon_anywhere(self):
        self.controller.changes[1] = rejected_changes()
        self.controller.change(1, local_columns=["crew_notes"])
        checkin = self.dialog(CheckinDialog, 1)
        checkin.show_result(mixed_result())
        conflict = self.dialog(ConflictDialog, 2)
        words = []
        for _ in range(3):
            words += texts(conflict)
            conflict.go(1) if conflict.index < 2 else None
        dock = self.dock()
        words += texts(dock) + texts(checkin)
        for card in dock.list_page.cards.values():
            for menu in (card.menu(), card.area_menu()):
                words += [a.text() for a in menu.actions()] + [a.toolTip() for a in menu.actions()]
        words += texts(self.dock(FakeController(state="none", project="")))
        for problem in ("token", "password"):
            controller = FakeController(more_states(), state="error")
            controller.problem = problem
            words += texts(self.dock(controller))
        self.controller.changes[1] = unsavable_changes()
        checkin = self.dialog(CheckinDialog, 1)
        words += texts(checkin)
        for result in (stopped_result(), CheckinResult(already_there=[uid(1)]),
                       CheckinResult(set_aside=[Orphan(uid(5), "number", 204, "", "")])):
            checkin.show_result(result)
            words += texts(checkin)
        self.assertGreater(len(words), 200)
        self.assertEqual([w for w in words if JARGON.search(w)], [])

    def test_text_is_readable_in_light_and_dark(self):
        original = QApplication.palette()
        self.addCleanup(QApplication.setPalette, original)
        for palette in (light_palette(), dark_palette()):
            QApplication.setPalette(palette)
            c = theme.colors()
            for color in (c.text, c.muted, c.accent, c.warning, c.danger):
                for ground in (c.surface, c.bar, c.hover):
                    self.assertGreaterEqual(theme.contrast(color, ground), 4.5)
            self.assertGreaterEqual(theme.contrast(c.on_fill, c.fill), 4.5)

    def test_theme_change_while_open(self):
        original = QApplication.palette()
        self.addCleanup(QApplication.setPalette, original)
        QApplication.setPalette(light_palette())
        dock = self.dock()
        before = dock.styleSheet()
        QApplication.setPalette(dark_palette())
        settle()
        self.assertNotEqual(dock.styleSheet(), before)

    def test_theme_change_in_a_window_with_its_own_style(self):
        """As in QGIS, where Qt tells the window and its panels nothing."""
        original = QApplication.palette()
        self.addCleanup(QApplication.setPalette, original)
        QApplication.setPalette(light_palette())
        window = QMainWindow()
        self.addCleanup(self._drop, window)
        dock = self.dock()
        window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        window.show()
        settle()
        for palette in (dark_palette(), light_palette(), dark_palette()):
            QApplication.setPalette(palette)
            settle()
            self.assertEqual(dock.styleSheet(), theme.stylesheet())

    def test_works_on_qt5_and_qt6(self):
        for path in (ROOT / "gui").glob("*.py"):
            code = path.read_text()
            self.assertNotRegex(code, r"PyQt[56]|exec_\(", path.name)
            self.assertNotRegex(
                code, r"\bQt\.(?!AlignmentFlag|AspectRatioMode|CheckState|DockWidgetArea|"
                r"FocusPolicy|FocusReason|GlobalColor|ItemDataRole|ItemFlag|Key\b|MouseButton|ScrollBarPolicy|"
                r"TextElideMode|TextFlag|TextFormat|TextInteractionFlag|TransformationMode|"
                r"WidgetAttribute)",
                path.name)

    def test_icons_exist(self):
        code = "".join(path.read_text() for path in (ROOT / "gui").glob("*.py"))
        for icon in (ROOT / "gui" / "icons").glob("*.svg"):
            self.assertIn('"%s"' % icon.stem, code, "unused icon")
            self.assertFalse(theme.pixmap(icon.stem, QColor("black")).isNull())

    def test_same_fields_as_the_real_controller(self):
        try:
            from bridge import controller
        except ImportError as error:
            self.skipTest("bridge.controller: %s" % error)
        self.assertEqual({f.name for f in fields(controller.DatasetRow)},
                         {f.name for f in fields(DatasetRow)})
        for name in ("connectionChanged", "datasetsChanged", "datasetChanged", "progress",
                     "operationFinished", "failed", "severalFinished", "check_out_several",
                     "connect_to", "disconnect_account",
                     "projects", "select_project", "refresh", "check_out", "open_layer",
                     "get_updates", "pending", "check_in", "conflicts", "resolve", "discard",
                     "remove_checkout", "push_column", "keep_column_local", "zoom_to",
                     "check_out_linked", "needs_save", "save_edits", "cancel", "cancel_connect", "project_link",
                     "token_unprotected", "forget_old_token"):
            self.assertTrue(hasattr(controller.Controller, name), name)


def mixed_result():
    return CheckinResult(
        added=2, edited=0, deleted=1, conflicts=[uid(5)],
        rejected=[(uid(4), 'value "Needs repair" is not allowed in "status"')],
        unknown=[uid(6)], not_sent=[uid(3)])


def stopped_result():
    return CheckinResult(edited=2, not_sent=[uid(n) for n in (1, 2, 3, 6)], stopped=True)


# --- palettes and screenshots ---


def light_palette():
    return _palette("#f0f0f0", "#ffffff", "#1c1c1c", "#308cc6")


def dark_palette():
    return _palette("#323232", "#242424", "#e6e6e6", "#2a82da")


def _palette(window, base, text, highlight):
    P = QPalette.ColorRole
    palette = QPalette()
    for role, color in ((P.Window, window), (P.Base, base), (P.AlternateBase, window),
                        (P.Button, window), (P.ToolTipBase, base), (P.Highlight, highlight),
                        (P.WindowText, text), (P.Text, text), (P.ButtonText, text),
                        (P.ToolTipText, text), (P.HighlightedText, "#ffffff")):
        palette.setColor(role, QColor(color))
    grey = QColor(text)
    grey.setAlpha(110)
    for role in (P.Text, P.ButtonText, P.WindowText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, grey)
    palette.setColor(P.PlaceholderText, grey)
    return palette


def render(folder, qgis_theme=None):
    """Save every view. Returns the paths."""
    app()
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    saved = []

    def shoot(widget, name):
        widget.show()
        settle()
        if isinstance(widget, AmigoDock) and isinstance(widget.focusWidget(), QToolButton):
            widget.focusWidget().clearFocus()
        settle()
        path = folder / (name + ".png")
        widget.grab().save(str(path))
        saved.append(str(path))
        widget.hide()

    if qgis_theme:
        from qgis.core import QgsApplication
        QgsApplication.setUITheme(qgis_theme)
        looks = ((qgis_theme.lower().replace(" ", "-"), None),)
    else:
        QApplication.setStyle("Fusion")
        looks = (("light", light_palette()), ("dark", dark_palette()))
    for look, palette in looks:
        if palette:
            QApplication.setPalette(palette)
        for width in (300, 420):
            _render_dock(shoot, "%s-%d" % (look, width), width)
        _render_dialogs(shoot, look)
    return saved


def _render_dock(shoot, name, width):
    def dock(controller, height=640):
        result = AmigoDock(controller)
        controller.datasetsChanged.emit()
        result.resize(width, height)
        return result

    full = dock(FakeController(every_state()), 1180)
    full.controller.checked_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    full.list_page.show_time()
    full.list_page.focus_card(full.list_page.cards[3])
    shoot(full, name + "-states")

    fresh = FakeController([r for r in every_state() if not r.checked_out])
    shoot(dock(fresh), name + "-nothing-checked-out")
    many = dock(FakeController([DatasetRow(i, "Survey sheet %03d" % i, feature_count=i * 37)
                                for i in range(120)]))
    shoot(many, name + "-many")
    search = dock(FakeController(every_state()))
    search.list_page.search.setText("bridges")
    shoot(search, name + "-no-match")

    several = dock(FakeController(every_state()))
    several.list_page.start_picking()
    for ds in (10, 12, 14):
        several.list_page.cards[ds].tick.click()
    shoot(several, name + "-several")

    offline = dock(FakeController(every_state()[:5], state="error"))
    offline.controller.failed.emit(0, "Offline", "The server did not answer.")
    shoot(offline, name + "-offline")
    shoot(dock(FakeController(more_states())), name + "-more-states")
    for problem, message in (
            ("token", "AmigoCloud did not accept this token. It may have been deleted or have "
                      "expired."),
            ("password", "QGIS keeps your AmigoCloud token behind your master password. Enter the "
                         "master password to connect, or paste the token again.")):
        refused = FakeController(every_state()[:4], state="error")
        refused.problem = problem
        refused = dock(refused)
        refused.controller.failed.emit(0, "Could not connect", message)
        shoot(refused, name + "-" + problem)
        if problem == "token":
            refused.change_connection()
            shoot(refused, name + "-new-token")
    old = FakeController(every_state()[:4])
    old.token_unprotected = True
    shoot(dock(old), name + "-unprotected")
    area = dock(FakeController([replace(every_state()[4], area_only=True)]))
    area.controller.operationFinished.emit(5, "check_out", 0)
    shoot(area, name + "-empty-area")
    notice = dock(FakeController(every_state()[:5]))
    notice.controller.operationFinished.emit(3, "get_updates", UpdateResult(
        added=2, changed=1, removed=0, merged=1, conflicts=[uid(1)], schema=None, orphans=[]))
    shoot(notice, name + "-notice")
    shoot(dock(FakeController(state="connecting")), name + "-loading")
    shoot(dock(FakeController()), name + "-empty")
    shoot(dock(FakeController(state="connecting", project="")), name + "-connecting")

    ended = FakeController(every_state()[:4], state="error")
    ended.problem, ended.uses_token, ended.login_email = "login", False, "ana@example.org"
    ended = dock(ended)
    ended.controller.failed.emit(0, "", "Your AmigoCloud login has ended. Log in again.")
    shoot(ended, name + "-login-ended")
    ended.change_connection()
    shoot(ended, name + "-login-again")
    login = dock(FakeController(state="none", project=""))
    shoot(login, name + "-login")
    login.connect_page.email.setText("ana@example.org")
    login.connect_page.password.box.setText("not a real one")
    login.controller.connection_state = "error"
    login.controller.failed.emit(0, "", "AmigoCloud did not accept this email and password.")
    shoot(login, name + "-login-refused")
    connect = dock(FakeController(state="none", project=""))
    connect.connect_page.use_token()
    shoot(connect, name + "-connect")
    connect.connect_page.token.setText(FAKE_TOKEN)
    connect.connect_page.link.setText(LINK)
    trying = dock(FakeController(state="none", project=""))
    trying.connect_page.use_token()
    trying.connect_page.token.setText(FAKE_TOKEN)
    trying.connect_page.link.setText(LINK)
    trying.connect_page.submit()
    trying.controller.connection_state = "connecting"
    trying.show()
    settle()
    trying.controller.connectionChanged.emit()
    shoot(trying, name + "-connect-trying")
    connect.controller.connection_state = "error"
    shoot(connect, name + "-connect-filled")
    connect.controller.failed.emit(0, "", "AmigoCloud did not accept this token. It may have "
                                          "been deleted or have expired.")
    shoot(connect, name + "-connect-error")
    projects = FakeController(state="ready", project="")
    projects.known_projects = [{"id": i, "name": n} for i, n in enumerate((
        "Water network", "Parks and gardens",
        "Emergency response plan for the coastal municipalities, second phase", "Roads"))]
    shoot(dock(projects), name + "-projects")

    menus = dock(FakeController(every_state()))
    card = menus.list_page.cards[2]
    shoot(card.menu(), name + "-menu")
    shoot(menus.list_page.cards[11].area_menu(), name + "-area-menu")


def _render_dialogs(shoot, look):
    controller = FakeController(every_state())
    controller.changes[1] = sample_changes()
    controller.conflicting[2] = sample_conflicts()
    controller.change(1, local_columns=["crew_notes"])
    review = CheckinDialog(controller, 1)
    review.tree.setCurrentItem(list(review._change_items())[3])
    shoot(review, look + "-checkin")
    controller.changes[1] = rejected_changes()
    controller.change(1, local_columns=[])
    rejected = CheckinDialog(controller, 1)
    rejected.resize(480, 520)
    shoot(rejected, look + "-checkin-rejected-narrow")
    controller.changes[5] = [Change(uid(100 + i), "U", [FieldChange("status", "Open", "Closed")],
                                    False, "Manhole %d" % i, fid=i) for i in range(300)]
    shoot(CheckinDialog(controller, 5), look + "-checkin-many")
    rejected.send()
    controller.progress.emit(1, 40, "Sending 2 of 5")
    shoot(rejected, look + "-checkin-sending")
    review.show_result(mixed_result())
    shoot(review, look + "-checkin-result")
    review.show_result(CheckinResult(added=3, edited=2, deleted=1, conflicts=[], rejected=[],
                                     unknown=[]))
    shoot(review, look + "-checkin-result-good")
    controller.changes[1] = unsavable_changes()
    shoot(CheckinDialog(controller, 1), look + "-checkin-unsavable")
    review.show_result(replace(stopped_result(), already_there=[uid(4)], set_aside=[
        Orphan(uid(5), "number", 204, "", "")]))
    shoot(review, look + "-checkin-result-stopped")
    controller.unreadable = True
    shoot(CheckinDialog(controller, 1), look + "-checkin-unread")
    controller.unreadable = False

    conflict = ConflictDialog(controller, 2)
    conflict.use_all("mine")
    conflict.groups["inspector"]["theirs"].click()
    shoot(conflict, look + "-conflict")
    conflict.go(1)
    shoot(conflict, look + "-conflict-deleted-here")
    conflict.go(1)
    conflict.groups[None]["mine"].click()
    shoot(conflict, look + "-conflict-deleted-there")
    fresh = ConflictDialog(controller, 2)
    fresh.resize(560, 420)
    shoot(fresh, look + "-conflict-narrow")
    controller.conflicting[2] = []
    conflict.reload()
    shoot(conflict, look + "-conflict-done")
    shoot(question(None, "Discard 6 changes to Hydrants?",
                   "3 added, 2 edited, 1 deleted. Your copy goes back to what AmigoCloud has. "
                   "This can't be undone.", "Discard changes", "Keep my changes", danger=True),
          look + "-question")


if __name__ == "__main__":
    print("\n".join(render(*sys.argv[1:3])))
