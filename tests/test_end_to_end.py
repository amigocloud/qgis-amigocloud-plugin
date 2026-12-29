"""The whole plugin as its user meets it.

The real plugin object, loaded as a package like QGIS does, against the test
server. The tests click the real widgets, edit through QgsVectorLayer and look
at the result in PostgreSQL. They never call the controller to do something.
"""
import importlib.util
import os
import sys
import tempfile
import traceback
import unittest
import zipfile

from tests import test_bridge as base
from tests.test_bridge import ROOT, FakeIface, QgisCase, new_field, pump, wait
from tests.server import TestServer

from qgis.core import (
    QgsApplication, QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsSettings,
    QgsVectorLayerUtils)
from qgis.PyQt.QtCore import QEvent, QEventLoop, Qt, QTimer, QVariant, qInstallMessageHandler
from qgis.PyQt.QtTest import QTest
from qgis.PyQt.QtWidgets import QApplication, QDockWidget, QLabel, QMessageBox, QPushButton, QToolBar


TREES = [
    {"name": "nombre", "type": "string", "nullable": False, "max_length": 60},
    {"name": "estado", "type": "string", "choices": [
        {"code": "B", "value": "Bueno"}, {"code": "M", "value": "Muy malo, ¡reemplazar!"}]},
    {"name": "altura", "type": "float"},
    {"name": "ramas", "type": "integer"},
    {"name": "serie", "type": "bigint"},
    {"name": "sano", "type": "boolean"},
    {"name": "visto", "type": "datetime"},
    {"name": "plantado", "type": "date"},
    {"name": "numero", "type": "integer", "default": "SEQUENCE", "auto_populate": True,
     "editable": False},
    {"name": "geom", "type": "geometry", "geometry_type": "POINT"},
]
PARCELS = [
    {"name": "code", "type": "string"},
    {"name": "geom", "type": "geometry", "geometry_type": "MULTIPOLYGON"},
]


def setUpModule():
    base.setUpModule()
    # The offscreen screen repeats what it can not do for every window.
    unittest.addModuleCleanup(qInstallMessageHandler, qInstallMessageHandler(show_message))


def tearDownModule():
    # Qt 6 crashes if windows are left for after the application has ended.
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    pump(0.05)


def show_message(kind, where, text):
    if not text.startswith("This plugin does not support"):
        print(text, file=sys.stderr)


def load_plugin():
    """classFactory, from a package named like the installed plugin."""
    spec = importlib.util.spec_from_file_location(
        "amigocloud", str(ROOT / "__init__.py"), submodule_search_locations=[str(ROOT)])
    package = importlib.util.module_from_spec(spec)
    sys.modules["amigocloud"] = package
    spec.loader.exec_module(package)
    return package.classFactory


def tree_id(number):
    return "%032x" % number


class EndToEnd(QgisCase):
    @classmethod
    def setUpClass(cls):
        cls.server = TestServer(state_delay=0.05, project_name="Riverside")
        cls.server.start()
        cls.addClassCleanup(cls.server.stop)
        cls.class_factory = staticmethod(load_plugin())

    def setUp(self):
        super().setUp()
        self.server.clear_faults()
        self.server.hang_seconds = 2
        self.secrets += [token[2:] for token in self.server.tokens]
        QgsApplication.authManager().setMasterPassword("test", True)
        self.ds = self.server.create_dataset("Árboles", TREES, [
            {"amigo_id": tree_id(n), "nombre": "Árbol %d" % n, "estado": "B", "altura": n + 0.5,
             "ramas": n, "serie": 10 ** 12 + n, "sano": True, "visto": "2026-03-04 05:06:07",
             "plantado": "2020-01-0%d" % n, "geom": "POINT(%d 1)" % n} for n in range(1, 8)])
        self.table = "dataset_%d" % self.ds
        self.addCleanup(self.server.delete_dataset, self.ds)
        self.addCleanup(self.close)
        self.iface = self.plugin = None
        self.start()

    def start(self):
        """QGIS starts with the plugin."""
        self.iface = FakeIface()
        self.iface.window.resize(1100, 800)
        self.iface.window.show()
        self.plugin = self.class_factory(self.iface)
        self.plugin.initGui()

    def stop(self):
        """QGIS closes, or the user turns the plugin off."""
        controller = self.plugin.controller
        self.plugin.unload()
        wait(lambda: not controller._jobs, what="the tasks to end")
        pump(0.05)
        self.iface.window.close()

    def close(self):
        if self.plugin.controller is None:
            self.start()
        settings = self.plugin.controller._settings
        self.stop()
        settings.clear()
        QgsProject.instance().clear()

    # -- hands

    @staticmethod
    def press(widget, *where):
        """A click that arrives like a real one, while an event loop is running.

        Without one, the loop of a message box deletes the menu that opened it
        too early, and that crashes.
        """
        loop = QEventLoop()

        def go():
            QTest.mouseClick(widget, Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier, *where)
            loop.quit()
        QTimer.singleShot(0, go)
        loop.exec()

    def click(self, widget):
        self.assertTrue(widget.isVisible(), "%r is not visible" % widget.text())
        self.assertTrue(widget.isEnabled(), "%r is disabled" % widget.text())
        self.press(widget)

    def button(self, parent, text):
        def found():
            return [b for b in parent.findChildren(QPushButton)
                    if b.text() == text and b.isVisible()]
        wait(lambda: len(found()) == 1, 5, "one button %r" % text)
        return found()[0]

    def answer(self, *buttons):
        """Click these buttons in the message boxes that come next."""
        left = list(buttons)

        def look():
            box = QApplication.activeModalWidget()
            if isinstance(box, QMessageBox) and box.isVisible():
                text = left.pop(0)
                self.boxes.append("%s %s" % (box.text(), box.informativeText()))
                next(b for b in box.buttons() if b.text() == text).click()
            if left:
                QTimer.singleShot(20, look)
        self.boxes = []
        self.unanswered = left
        QTimer.singleShot(20, look)

    def choose(self, opener, text):
        """Pick an entry of the menu that a button opens."""
        self.click(opener)
        wait(lambda: QApplication.activePopupWidget(), 3, "the menu")
        menu = QApplication.activePopupWidget()
        action = next(a for a in menu.actions() if a.text().rstrip("…") == text)
        self.assertTrue(action.isEnabled(), text)
        self.press(menu, menu.actionGeometry(action).center())
        pump(0.02)

    def tick(self, tree, item):
        tree.setCurrentItem(item)
        QTest.keyClick(tree, Qt.Key.Key_Space)

    # -- eyes

    @property
    def panel(self):
        return self.plugin.dock.list_page

    def card(self, ds=None):
        return self.panel.cards[ds or self.ds]

    def status(self, ds=None):
        return self.card(ds).text.text().replace("\u00a0", " ").replace("\u2060", "")

    def wait_status(self, words, ds=None):
        try:
            wait(lambda: self.status(ds).startswith(words) and not self.card(ds).row.busy)
        except AssertionError:
            self.fail("The card says %r, not %r. Panel message: %r" % (
                self.status(ds), words, self.notice()))

    def notice(self):
        notice = self.panel.notice
        return "%s %s" % (notice.title.text(), notice.text.text()) if notice.isVisible() else ""

    def dialog(self, ds=None):
        dialogs = self.plugin.dock.dialogs
        wait(lambda: (ds or self.ds) in dialogs, 5, "the window")
        pump(0.05)
        return dialogs[ds or self.ds]

    def layer(self, ds=None):
        return next(one for one in QgsProject.instance().mapLayers().values()
                    if one.customProperty("amigocloud/dataset_id") == (ds or self.ds))

    def feature(self, number, layer=None):
        layer = layer or self.layer()
        return next(layer.getFeatures("\"amigo_id\" = '%s'" % tree_id(number)), None)

    def server_row(self, number, columns="*"):
        rows = self.server.sql("SELECT %s FROM %s WHERE amigo_id = '%s'"
                               % (columns, self.table, tree_id(number)))
        return rows[0] if rows else None

    def count(self):
        return self.server.sql("SELECT count(*) AS n, count(DISTINCT amigo_id) AS ids FROM "
                               + self.table)[0]

    # -- things done in most tests

    def connect(self):
        self.plugin.action.trigger()
        page = self.plugin.dock.connect_page
        wait(lambda: page.isVisible() and page.connect_button.isVisible())
        self.click(page.switch)
        self.assertFalse(page.connect_button.isEnabled())
        for box, text in ((page.link, self.server.link), (page.token, self.server.token)):
            QApplication.clipboard().setText(text)
            box.setFocus()
            box.paste()
        self.assertIn("administrator", page.state.text())
        self.click(page.connect_button)
        wait(lambda: self.panel.isVisible() and self.ds in self.panel.cards
             and self.plugin.controller.connection_state == "ready")
        wait(lambda: self.status() == "7 points")

    def check_out(self):
        self.connect()
        self.click(self.card().main)
        self.wait_status("Up to date")
        return self.layer()

    def set(self, number, layer=None, **values):
        layer = layer or self.layer()
        feature = self.feature(number, layer)
        for name, value in values.items():
            if name == "geom":
                self.assertTrue(layer.changeGeometry(feature.id(), QgsGeometry.fromWkt(value)))
            else:
                self.assertTrue(layer.changeAttributeValue(
                    feature.id(), layer.fields().indexOf(name), value), name)

    def edit(self, number, **values):
        """One edit, saved."""
        layer = self.layer()
        self.assertTrue(layer.startEditing())
        self.set(number, **values)
        self.assertTrue(layer.commitChanges(), layer.commitErrors())

    def others(self, number, assignments):
        """Somebody else changes a row on AmigoCloud."""
        self.server.sql("UPDATE %s SET %s WHERE amigo_id = '%s'"
                        % (self.table, assignments, tree_id(number)))
        self.server.settle()

    def check_in(self, title):
        """From the card to the result page."""
        self.assertEqual(self.card().main.text(), "Check in")
        self.click(self.card().main)
        dialog = self.dialog()
        self.click(dialog.send_button)
        wait(lambda: dialog.pages.currentIndex() == 2)
        self.assertEqual(dialog.result_title.text(), title)
        return dialog

    def finish(self, dialog):
        self.click(dialog.done_button)
        pump(0.05)
        self.assertNotIn(self.ds, self.plugin.dock.dialogs)

    # -- the tests

    def test_edit_review_and_check_in(self):
        layer = self.check_out()
        self.assertEqual(self.card().main.text(), "Show")
        self.assertIn("is checked out", self.notice())
        self.assertEqual(self.plugin.dock.connect_page.token.text(), "")
        self.assertEqual(layer.featureCount(), 7)
        self.assertEqual(layer.name(), "Árboles")

        self.edit(7, ramas=5)
        self.wait_status("1 edited")
        self.assertTrue(layer.startEditing())
        self.set(1, nombre="Ñandú d'Or \\ \"olé\" 🌳", altura=0.1, serie=9007199254740993,
                 sano=False, estado="M")
        self.set(2, geom="POINT(-68.123456789 -16.5)")
        self.set(3, ramas=99)
        layer.undoStack().undo()                            # one edit less
        self.assertTrue(layer.deleteFeature(self.feature(4).id()))
        self.assertTrue(layer.deleteFeature(self.feature(5).id()))
        layer.undoStack().undo()                            # row 5 is back
        new = QgsVectorLayerUtils.createFeature(
            layer, QgsGeometry.fromPointXY(QgsPointXY(3, 4)),
            {layer.fields().indexOf("nombre"): "Peñón l'Àngel",
             layer.fields().indexOf("visto"): "2026-07-08T09:10:11Z"})
        self.assertTrue(layer.addFeature(new))
        self.assertEqual(self.status(), "1 edited")         # the rest is not saved yet

        # The panel asks to save first, and only then shows the review.
        self.answer("Save edits and continue")
        self.click(self.card().main)
        dialog = self.dialog()
        self.assertEqual(self.unanswered, [])
        self.assertFalse(layer.isModified())
        self.assertTrue(layer.isEditable())
        self.wait_status("1 added, 3 edited, 1 deleted")
        wait(lambda: dialog.send_button.text() == "Check in 5 changes")
        self.assertEqual(dialog.summary.text(), "Will send 1 added, 3 edited, 1 deleted.")
        shown = [(i.text(0), [(i.child(n).text(0), i.child(n).text(1), i.child(n).text(2))
                              for n in range(i.childCount())]) for i in dialog._change_items()]
        self.assertIn(("Árbol 2", [("Shape", "", "Shape changed")]), shown)
        self.assertIn(("altura", "1.5", "0.1"), dict(shown)["Ñandú d'Or \\ \"olé\" 🌳"])

        # One change stays here for now.
        moved = next(i for i in dialog._change_items() if i.text(0) == "Árbol 2")
        self.tick(dialog.tree, moved)
        wait(lambda: dialog.send_button.text() == "Check in 4 changes")
        self.click(dialog.send_button)
        wait(lambda: dialog.pages.currentIndex() == 2)
        self.assertEqual(dialog.result_title.text(), "All 4 changes are on AmigoCloud")
        self.finish(dialog)
        self.wait_status("1 edited")
        self.assertTrue(layer.isEditable())                 # as the user left it
        self.finish(self.check_in("Your change is on AmigoCloud"))
        self.wait_status("Up to date")

        row = self.server_row(1)
        self.assertEqual((row["nombre"], row["altura"], row["serie"], row["sano"], row["estado"]),
                         ("Ñandú d'Or \\ \"olé\" 🌳", 0.1, 9007199254740993, False, "M"))
        self.assertEqual((row["ramas"], row["plantado"]), (1, "2020-01-01"))    # untouched
        self.assertEqual(self.server_row(2, "ST_AsText(geom) AS g, ST_SRID(geom) AS s"),
                         {"g": "POINT(-68.123456789 -16.5)", "s": 4326})
        self.assertEqual(self.server_row(3)["ramas"], 3)
        self.assertIsNone(self.server_row(4))
        self.assertEqual(self.server_row(5)["nombre"], "Árbol 5")
        added = self.server.sql("SELECT *, ST_AsText(geom) AS g FROM %s WHERE nombre LIKE 'Pe%%'"
                                % self.table)
        self.assertEqual([(r["nombre"], r["g"], r["visto"]) for r in added],
                         [("Peñón l'Àngel", "POINT(3 4)", "2026-07-08 09:10:11+00:00")])
        self.assertEqual(self.count(), {"n": 7, "ids": 7})
        # What the server filled in is in the local copy now.
        here = next(layer.getFeatures("nombre LIKE 'Pe%'"))
        self.assertEqual((here["amigo_id"], here["numero"]),
                         (added[0]["amigo_id"], added[0]["numero"]))

    def test_shapes_of_parcels(self):
        ds = self.server.create_dataset("Parcels", PARCELS, [
            {"amigo_id": tree_id(1), "code": "P-1", "geom": "POLYGON((0 0,1 0,1 1,0 1,0 0))"}])
        self.addCleanup(self.server.delete_dataset, ds)
        self.connect()
        self.click(self.card(ds).main)
        self.wait_status("Up to date", ds)
        layer = self.layer(ds)
        self.assertTrue(layer.startEditing())
        self.set(1, layer, geom="Polygon((0 0,2 0,2 2,0 2,0 0),(0.5 0.5,0.5 1,1 1,0.5 0.5))")
        new = QgsFeature(layer.fields())
        new["code"] = "P-2"
        new.setGeometry(QgsGeometry.fromWkt(
            "MultiPolygon(((5 5,6 5,6 6,5 5)),((7 7,8 7,8 8,7 7)))"))
        self.assertTrue(layer.addFeature(new))
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.wait_status("1 added, 1 edited", ds)
        self.click(self.card(ds).main)
        dialog = self.dialog(ds)
        self.click(dialog.send_button)
        wait(lambda: dialog.pages.currentIndex() == 2)
        self.assertEqual(dialog.result_title.text(), "All 2 changes are on AmigoCloud")
        self.assertEqual(
            self.server.sql("SELECT code, ST_AsText(geom) AS g FROM dataset_%d ORDER BY 1" % ds),
            [{"code": "P-1", "g": "MULTIPOLYGON(((0 0,2 0,2 2,0 2,0 0),"
                                  "(0.5 0.5,0.5 1,1 1,0.5 0.5)))"},
             {"code": "P-2", "g": "MULTIPOLYGON(((5 5,6 5,6 6,5 5)),((7 7,8 7,8 8,7 7)))"}])

    def test_updates_from_others_are_shown_then_applied(self):
        layer = self.check_out()
        self.edit(1, ramas=11)
        self.wait_status("1 edited")
        self.others(1, "nombre = 'Suyo d''acá'")            # same row, another column
        self.others(2, "altura = 77.25")
        self.server.sql("DELETE FROM %s WHERE amigo_id = '%s'" % (self.table, tree_id(3)))
        self.server.sql("INSERT INTO %s (amigo_id, nombre, geom) VALUES ('%s', 'Nuevo', "
                        "'SRID=4326;POINT(9 9)')" % (self.table, tree_id(9)))
        self.server.settle()
        self.click(self.panel.refresh)
        flag = self.card().flags["download"]
        wait(lambda: flag.isVisible(), what="the sign that there are updates")
        self.assertEqual(flag.toolTip(), "4 updates from others")
        self.assertEqual(self.feature(2)["altura"], 2.5)    # shown, not applied

        self.choose(self.card().more, "Get updates")
        wait(lambda: "updates received" in self.notice())
        self.assertIn("with your own edits kept", self.notice())
        self.wait_status("1 edited")
        self.assertFalse(flag.isVisible())
        self.assertEqual((self.feature(1)["nombre"], self.feature(1)["ramas"]),
                         ("Suyo d'acá", 11))
        self.assertEqual(self.feature(2)["altura"], 77.25)
        self.assertIsNone(self.feature(3))
        self.assertEqual(self.feature(9)["nombre"], "Nuevo")
        self.assertEqual(layer.featureCount(), 7)
        self.finish(self.check_in("Your change is on AmigoCloud"))
        self.assertEqual(self.server_row(1, "nombre, ramas"), {"nombre": "Suyo d'acá", "ramas": 11})

        self.others(2, "altura = 5")
        self.click(self.panel.refresh)
        self.wait_status("1 update from others")
        self.assertEqual(self.card().main.text(), "Get updates")
        self.click(self.card().main)
        self.wait_status("Up to date")

    def test_conflicts_are_resolved_both_ways(self):
        layer = self.check_out()
        self.assertTrue(layer.startEditing())
        for number in (1, 2, 3):
            self.set(number, nombre="Mío %d" % number, ramas=50)
        self.set(3, geom="POINT(30 30)")
        self.set(4, nombre="Mío 4")
        self.assertTrue(layer.deleteFeature(self.feature(5).id()))
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.wait_status("4 edited, 1 deleted")
        for number in (1, 2):
            self.others(number, "nombre = 'Suyo %d', altura = 0.25" % number)
        self.others(3, "nombre = 'Suyo 3', geom = 'SRID=4326;POINT(40 40)'")
        self.others(5, "nombre = 'Suyo 5'")
        self.server.sql("DELETE FROM %s WHERE amigo_id = '%s'" % (self.table, tree_id(4)))
        self.server.settle()

        dialog = self.check_in("Nothing was checked in")
        self.assertEqual(self.server_row(1, "nombre, ramas"), {"nombre": "Suyo 1", "ramas": 1})
        self.assertEqual(dialog.resolve_button.text(), "Resolve 5 conflicts")
        self.click(dialog.resolve_button)
        dialog = self.dialog()
        self.assertEqual(dialog.windowTitle(), "Resolve conflicts: Árboles")
        picks = {
            "Mío 1": {"nombre": "mine"}, "Mío 2": {"nombre": "theirs"},
            "Mío 3": {"nombre": "theirs", "geom": "mine"}, "Mío 4": {None: "mine"},
            "Árbol 5": {None: "theirs"}}
        for left in range(5, 0, -1):
            wait(lambda: len(dialog.conflicts) == left and not dialog._running)
            pick = picks.pop(dialog.title.text())
            self.assertEqual(set(dialog.groups), set(pick))
            self.assertFalse(dialog.keep_button.isEnabled())
            for column, side in pick.items():
                self.click(dialog.groups[column][side])
            self.click(dialog.keep_button)
        wait(lambda: dialog.pages.currentIndex() == 1)
        self.assertEqual(self.feature(5)["nombre"], "Suyo 5")       # the row is back
        self.click(dialog.check_in_button)
        dialog = self.dialog()
        self.click(dialog.send_button)
        wait(lambda: dialog.pages.currentIndex() == 2)
        self.assertEqual(dialog.result_title.text(), "All 4 changes are on AmigoCloud")
        self.finish(dialog)
        self.wait_status("Up to date")

        rows = {r["amigo_id"]: r for r in self.server.sql(
            "SELECT amigo_id, nombre, ramas, altura, ST_AsText(geom) AS g FROM " + self.table)}
        self.assertEqual(
            {n: (rows[tree_id(n)]["nombre"], rows[tree_id(n)]["ramas"], rows[tree_id(n)]["altura"])
             for n in range(1, 6)},
            {1: ("Mío 1", 50, 0.25), 2: ("Suyo 2", 50, 0.25), 3: ("Suyo 3", 50, 3.5),
             4: ("Mío 4", 4, 4.5), 5: ("Suyo 5", 5, 5.5)})
        self.assertEqual(rows[tree_id(3)]["g"], "POINT(30 30)")

    def test_columns_change_on_the_server_while_edits_wait(self):
        layer = self.check_out()
        layer.setFieldAlias(layer.fields().indexOf("nombre"), "Mi alias")
        self.assertTrue(layer.startEditing())
        self.set(1, nombre="Mío", ramas=70, altura=9.75)
        self.set(2, ramas=71)
        self.assertTrue(layer.commitChanges())
        self.wait_status("2 edited")
        self.server.add_column(self.ds, {"name": "cuadrilla", "type": "string", "default": "Ñ"})
        self.server.drop_column(self.ds, "ramas")
        self.server.alter_column(self.ds, "altura", type="string")
        self.server.settle()

        # Checking in is refused, nothing is lost, and the way on is offered.
        self.click(self.card().main)
        dialog = self.dialog()
        self.click(dialog.send_button)
        wait(lambda: dialog.failure.isVisible())
        self.assertIn("columns", dialog.failure.text.text())
        self.assertEqual(self.server_row(1)["nombre"], "Árbol 1")
        self.click(dialog.failure.action)
        wait(lambda: "Columns added: cuadrilla" in self.notice(), what="the updated columns")
        self.assertIn("Columns removed: ramas", self.notice())
        self.assertIn("3 edits were set aside in your copy", self.notice())
        self.wait_status("1 edited")

        self.assertIs(self.layer(), layer)
        names = layer.fields().names()
        self.assertIn("cuadrilla", names)
        self.assertNotIn("ramas", names)
        self.assertEqual(layer.fields()[names.index("altura")].type(), QVariant.String)
        self.assertEqual(layer.attributeAlias(names.index("nombre")), "Mi alias")
        self.assertEqual((self.feature(1)["cuadrilla"], self.feature(1)["altura"]), ("Ñ", "1.5"))
        self.edit(6, cuadrilla="Año")
        self.wait_status("2 edited")
        self.finish(self.check_in("All 2 changes are on AmigoCloud"))
        self.assertEqual(self.server_row(1, "nombre, altura"), {"nombre": "Mío", "altura": "1.5"})
        self.assertEqual(self.server_row(6)["cuadrilla"], "Año")

    def test_new_local_column_goes_to_the_server(self):
        layer = self.check_out()
        self.assertTrue(layer.startEditing())
        self.assertTrue(layer.addAttribute(new_field("Notas", QVariant.String, "TEXT")))
        self.assertTrue(layer.addAttribute(new_field("privado", QVariant.Int, "INTEGER")))
        self.set(1, Notas="¡qué árbol!", privado=5)
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.wait_status("2 new columns only in your copy")
        self.assertEqual(self.card().main.text(), "Review")
        self.click(self.card().main)
        dialog = self.dialog()
        line = next(w for w in dialog.columns.children()
                    if w.isWidgetType() and "“privado”" in w.layout().itemAt(1).widget().text())
        self.click(self.button(line, "Keep only here"))
        pump(0.05)
        self.click(self.button(dialog.columns, "Add to AmigoCloud"))
        wait(lambda: dialog.send_button.text() == "Check in 1 change", 40)
        self.click(dialog.send_button)
        wait(lambda: dialog.pages.currentIndex() == 2)
        self.assertEqual(dialog.result_title.text(), "Your change is on AmigoCloud")
        self.finish(dialog)
        self.wait_status("Up to date")
        self.assertEqual(self.server_row(1)["notas"], "¡qué árbol!")
        self.assertNotIn("privado", self.server_row(1))
        self.assertEqual((self.feature(1)["notas"], self.feature(1)["privado"]),
                         ("¡qué árbol!", 5))

    def test_rejected_row_can_be_fixed(self):
        # A rule of the database that the plugin can not know.
        self.server.sql("ALTER TABLE %s ADD CONSTRAINT tall CHECK (altura < 100)" % self.table)
        self.check_out()
        layer = self.layer()
        self.assertTrue(layer.startEditing())
        self.set(1, altura=500.0)
        self.set(2, altura=50.0)
        self.assertTrue(layer.commitChanges())
        self.wait_status("2 edited")
        dialog = self.check_in("1 of 2 changes checked in")
        self.click(dialog.done_button)
        self.assertEqual((self.server_row(1)["altura"], self.server_row(2)["altura"]), (1.5, 50))
        self.wait_status("1 edited. 1 rejected")
        self.click(self.card().main)
        dialog = self.dialog()
        item = next(dialog._change_items())
        self.assertIn("tall", item.child(0).toolTip(0))
        self.click(dialog.cancel_button)
        self.edit(1, altura=99.0)
        self.wait_status("1 edited")
        self.finish(self.check_in("Your change is on AmigoCloud"))
        self.assertEqual(self.server_row(1)["altura"], 99)
        self.wait_status("Up to date")

    def test_connection_breaks_while_checking_in(self):
        """The rows are saved but the answer never comes, and then nothing works."""
        layer = self.check_out()
        self.assertTrue(layer.startEditing())
        new = QgsFeature(layer.fields())
        new["nombre"] = "Añadido"
        new.setGeometry(QgsGeometry.fromWkt("POINT(8 8)"))
        self.assertTrue(layer.addFeature(new))
        self.set(1, nombre="Mío")
        self.assertTrue(layer.deleteFeature(self.feature(2).id()))
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.wait_status("1 added, 1 edited, 1 deleted")

        for kind in ("drop_connection", "500_after_commit", "500_before"):
            self.server.fail_next(kind, match=r"^POST .*/sql")
        dialog = self.check_in("All 3 changes are on AmigoCloud")   # it looked, and knew
        self.finish(dialog)
        self.wait_status("Up to date")
        self.assertEqual(self.count(), {"n": 7, "ids": 7})

        self.edit(3, nombre="Otra vez")
        self.wait_status("1 edited")
        self.server.fail_next("drop_connection", match=r"^POST .*/sql")
        self.server.fail_next("500_before", n=50, match="amigo_id IN")
        dialog = self.check_in("Nothing was checked in")
        texts = [w.text() for w in dialog.result_area.widget().findChildren(QLabel)]
        self.assertIn("Not confirmed", texts)
        self.click(dialog.done_button)
        self.wait_status("1 edited")
        self.assertEqual(self.server_row(3)["nombre"], "Otra vez")  # it did arrive

        # Now AmigoCloud can not be reached at all.
        self.server.fail_next("drop_connection", n=1000)
        self.click(self.panel.refresh)
        wait(lambda: self.panel.offline.isVisible())
        self.assertIn("Can't reach AmigoCloud", self.panel.offline.title.text())
        self.edit(4, nombre="Sin conexión")
        self.wait_status("2 edited")
        self.click(self.card().main)
        dialog = self.dialog()
        self.click(dialog.send_button)
        wait(lambda: dialog.failure.isVisible())
        self.assertEqual(dialog.failure.title.text(), "Could not check in")
        self.click(dialog.cancel_button)

        self.server.clear_faults()
        self.click(self.panel.offline.action)
        wait(lambda: not self.panel.offline.isVisible())
        self.click(self.card().main)
        dialog = self.dialog()
        self.click(dialog.send_button)
        wait(lambda: dialog.pages.currentIndex() == 2)
        self.finish(dialog)
        self.wait_status("Up to date")
        self.assertEqual(self.server_row(4)["nombre"], "Sin conexión")
        self.assertEqual(self.count(), {"n": 7, "ids": 7})

    def test_project_is_closed_and_opened_again(self):
        layer = self.check_out()
        self.edit(1, nombre="Mío")
        self.wait_status("1 edited")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        saved = [os.path.join(folder.name, name) for name in ("work.qgs", "work.qgz")]
        for name in saved:
            self.assertTrue(QgsProject.instance().write(name))
        source = layer.source()
        self.stop()
        QgsProject.instance().clear()

        self.start()
        self.assertTrue(QgsProject.instance().read(saved[1]))
        self.assertTrue(self.layer().isValid())
        self.edit(2, nombre="Antes de abrir el panel")
        self.server.requests.clear()
        pump(0.3)
        self.assertEqual(self.server.requests, [])          # nothing before the panel is shown
        self.plugin.action.trigger()
        wait(lambda: self.panel.isVisible() and self.ds in self.panel.cards
             and self.plugin.controller.connection_state == "ready")
        self.wait_status("2 edited")
        self.finish(self.check_in("All 2 changes are on AmigoCloud"))
        self.assertEqual(self.server_row(2)["nombre"], "Antes de abrir el panel")
        self.assertEqual(len(QgsProject.instance().mapLayers()), 1)

        self.assert_no_token(saved, source)

    def assert_no_token(self, projects, source):
        """In no file, setting or layer. (The QGIS log is checked after every test.)"""
        QgsSettings().sync()
        texts = {"source": source, "settings": repr([QgsSettings().value(k)
                                                     for k in QgsSettings().allKeys()])}
        with open(projects[0], encoding="utf-8") as file:
            texts["qgs"] = file.read()
        with zipfile.ZipFile(projects[1]) as archive:
            for name in archive.namelist():
                texts[name] = archive.read(name).decode("utf-8", "replace")
        read = 0
        for path in base.HOME.rglob("*"):
            if path.is_file():
                texts[str(path)] = path.read_bytes().decode("latin-1")
                read += path.suffix == ".gpkg"
        self.assertGreater(read, 0)
        for where, text in texts.items():
            for token in self.server.tokens:
                self.assertFalse(token[2:] in text, "a token is in " + where)

    def test_log_in_choose_a_project_and_check_in(self):
        QgsSettings().setValue("amigocloud/host", self.server.url.split("//")[1])
        self.secrets.append("1+1")
        self.plugin.action.trigger()
        page = self.plugin.dock.connect_page
        wait(lambda: page.connect_button.isVisible())
        QTest.keyClicks(page.email, "tester@example.com")
        page.password.box.setText("wrong")
        self.click(page.connect_button)
        wait(lambda: page.problem.isVisible())
        self.assertIn("did not accept this email and password", page.problem.text.text())
        page.password.box.setText("pässword & 1+1")
        self.click(page.connect_button)
        wait(lambda: page.steps.currentIndex() == 1)
        self.assertEqual(page.password.box.text(), "")
        page.filter.setText("riverside")
        self.click(page.choose_button)
        wait(lambda: self.panel.isVisible() and self.ds in self.panel.cards)
        wait(lambda: self.status() == "7 points")
        self.assertIn("Test User", self.panel.account.text())
        self.click(self.card().main)
        self.wait_status("Up to date")
        self.edit(1, ramas=77)
        self.wait_status("1 edited")
        self.finish(self.check_in("Your change is on AmigoCloud"))
        self.assertEqual(self.server_row(1)["ramas"], 77)
        self.secrets += [t for pair in self.server.logins.items() for t in pair]

        self.stop()                                 # QGIS is started again
        self.start()
        self.plugin.action.trigger()
        wait(lambda: self.panel.isVisible()
             and self.plugin.controller.connection_state == "ready")
        self.answer("Log out")
        self.choose(self.panel.menu_button, "Log out")
        wait(lambda: not self.server.logins, what="the login to end")
        wait(lambda: self.plugin.dock.connect_page.isVisible())

    def test_errors_do_not_show_the_token(self):
        from amigocloud.core import api, links
        from amigocloud.bridge.tasks import Job
        from amigocloud.bridge.transport import QgisTransport
        self.connect()
        network, link = self.plugin.controller._network, self.server.link
        self.server.fail_next("500_before", n=20)
        ended = []

        def work(job):
            client = api.Client(links.parse_connection(self.server.token, link),
                                QgisTransport(network, job.feedback), sleep=lambda s: None)
            try:
                client.datasets()
            except Exception as error:
                return "".join(traceback.format_exception(
                    type(error), error, error.__traceback__)) + repr(error) + repr(client)
        job = Job("test", work, ended.append)
        QgsApplication.taskManager().addTask(job)
        wait(lambda: ended)
        self.assertIn("ServerError", ended[0].result)
        self.assertNotIn(self.server.token[2:], ended[0].result)

    def test_unload_leaves_nothing_behind(self):
        layer = self.check_out()
        self.edit(1, nombre="Mío")
        self.wait_status("1 edited")
        window, controller = self.iface.window, self.plugin.controller
        node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
        self.assertEqual(len(self.iface.tree.indicators(node)), 1)
        self.click(self.card().main)            # a window is open
        self.dialog()
        self.click(self.panel.refresh)          # and a request is on its way
        self.plugin.unload()
        self.plugin.unload()                    # a second time does no harm
        wait(lambda: not controller._jobs)
        pump(0.1)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(window.findChildren(QDockWidget), [])
        self.assertEqual([bar for bar in window.findChildren(QToolBar)
                          if bar.objectName() == "AmigoCloudToolbar"], [])
        self.assertEqual(self.iface.menu, [])
        self.assertEqual(self.iface.tree.indicators(node), [])
        self.assertEqual([w for w in QApplication.topLevelWidgets()
                          if w.isVisible() and w is not window], [])
        # The layer stays and still records what is edited.
        self.edit(2, nombre="Sin el plugin")
        self.start()
        self.plugin.action.trigger()
        wait(lambda: self.ds in self.panel.cards)
        self.wait_status("2 edited")

    def test_discard_and_remove(self):
        self.check_out()
        self.edit(1, nombre="Mío")
        self.wait_status("1 edited")
        self.answer("Discard changes")
        self.choose(self.card().more, "Discard my changes")
        self.wait_status("Up to date")
        self.assertIn("1 edited", self.boxes[0])
        self.assertEqual(self.feature(1)["nombre"], "Árbol 1")
        self.answer("Remove")
        self.choose(self.card().more, "Remove from this computer")
        self.wait_status("7 points")
        self.assertEqual(QgsProject.instance().mapLayers(), {})
        self.assertEqual(self.count(), {"n": 7, "ids": 7})


if __name__ == "__main__":
    unittest.main()
