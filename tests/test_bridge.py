"""The QGIS side: network, settings, layers, controller and the packaged plugin.

Uses a real QgsApplication (offscreen) in a throwaway profile, so the settings,
the token store and the plugins of whoever runs the tests are never touched.
"""
from dataclasses import replace
import http.server
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_HOME = tempfile.TemporaryDirectory(prefix="ac-bridge-", ignore_cleanup_errors=True)
HOME = Path(_HOME.name)
for _name, _folder in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                       ("XDG_CACHE_HOME", "cache"), ("QGIS_CUSTOM_CONFIG_PATH", "profile"),
                       ("QGIS_AUTH_DB_DIR_PATH", "auth")):
    (HOME / _folder).mkdir(exist_ok=True)
    os.environ[_name] = str(HOME / _folder)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)    # no desktop password wallet

try:
    from qgis.core import (
        Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsEditorWidgetSetup, QgsFeature,
        QgsField, QgsGeometry, QgsLayerTree, QgsLayerTreeModel, QgsMarkerSymbol,
        QgsNetworkAccessManager, QgsPalLayerSettings, QgsProject, QgsRectangle, QgsSettings,
        QgsVectorLayer, QgsVectorLayerSimpleLabeling, QgsVectorLayerUtils)
    from qgis.gui import (
        QgsAttributeEditorContext, QgsAttributeForm, QgsGui, QgsLayerTreeView, QgsMapCanvas,
        QgsMessageBar, QgsRelationEditorWidget, QgsRelationReferenceWidget)
    from qgis.PyQt.QtCore import QDate, QDateTime, QEvent, QSettings, QTime, QVariant
    from qgis.PyQt.QtGui import QColor, QImage
    from qgis.PyQt.QtWidgets import (
        QApplication, QComboBox, QDateTimeEdit, QFileDialog, QLabel, QLineEdit, QMainWindow,
        QPushButton, QToolBar, QToolButton, QWidget)
except ImportError:
    raise unittest.SkipTest("QGIS is not installed")

TOKEN = "A:" + "x" * 30 + "Y0Y0Y0Y0"     # the right shape, not a real one
APP = None


def setUpModule():
    global APP
    APP = QApplication.instance()
    if APP is None:
        APP = QgsApplication([], True)
        APP.initQgis()
    if not QgsApplication.qgisSettingsDirPath().startswith(str(HOME)) \
            or not QSettings("AmigoCloud", "QGIS.Plugin").fileName().startswith(str(HOME)):
        raise unittest.SkipTest("QGIS was already started with another profile")
    QgsGui.editorWidgetRegistry().initEditors()
    QgsApplication.authManager().setPasswordHelperEnabled(False)


def pump(seconds=0.0):
    end = time.monotonic() + seconds
    while True:
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if time.monotonic() >= end:
            return
        time.sleep(0.005)


def wait(condition, timeout=20.0, what="the condition"):
    end = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("Timed out waiting for " + what)
        pump(0.01)


class FakeIface:
    """The few parts of QgisInterface the plugin uses."""

    def __init__(self):
        self.window = QMainWindow()
        self.canvas = QgsMapCanvas(self.window)
        self.canvas.resize(400, 400)
        self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self.canvas.setExtent(QgsRectangle(-10, -10, 10, 10))
        self.window.setCentralWidget(self.canvas)
        self.tree = QgsLayerTreeView(self.window)
        self.model = QgsLayerTreeModel(QgsProject.instance().layerTreeRoot(), self.window)
        self.tree.setModel(self.model)
        self.bar = QgsMessageBar(self.window)
        self.active = None
        self.menu = []
        self.docks = []

    def mainWindow(self):
        return self.window

    def mapCanvas(self):
        return self.canvas

    def layerTreeView(self):
        return self.tree

    def messageBar(self):
        return self.bar

    def setActiveLayer(self, layer):
        self.active = layer

    def addToolBar(self, name):
        return self.window.addToolBar(name)

    def addDockWidget(self, area, dock):
        self.window.addDockWidget(area, dock)
        dock.show()
        self.docks.append(dock)

    def removeDockWidget(self, dock):
        self.window.removeDockWidget(dock)
        self.docks.remove(dock)

    def addPluginToWebMenu(self, name, action):
        self.menu.append(action)

    def removePluginWebMenu(self, name, action):
        self.menu.remove(action)


class QgisCase(unittest.TestCase):
    """Fails on exceptions in slots, which Qt would otherwise swallow, and
    checks that the token never reaches the QGIS log."""

    def setUp(self):
        self.crashes, self.logged = [], []
        hook = mock.patch.object(sys, "excepthook", lambda *exc: self.crashes.append(exc))
        hook.start()
        self.addCleanup(hook.stop)
        log = QgsApplication.messageLog().messageReceived[str, str, Qgis.MessageLevel]
        slot = lambda text, tag, level: self.logged.append((tag, text))
        log.connect(slot)
        self.addCleanup(lambda: log.disconnect(slot))
        self.secrets = [TOKEN[2:]]

    def tearDown(self):
        pump(0.05)
        for secret in self.secrets:
            self.assertNotIn(secret, repr(self.logged))
        if self.crashes:
            raise self.crashes[0][1]


# -- network ------------------------------------------------------------------

class _Handler(http.server.BaseHTTPRequestHandler):
    def _answer(self):
        size = int(self.headers.get("Content-Length") or 0)
        self.server.seen.append((self.command, self.path, self.rfile.read(size), self.headers))
        kind = self.path.split("?")[0].strip("/")
        if kind == "drop":
            self.close_connection = True
            return
        if kind == "slow":
            time.sleep(1.5)
        body = json.dumps({"error": "ñandú"}).encode()
        try:
            self.send_response(int(kind) if kind.isdigit() else 200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "session=1")
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    do_GET = do_POST = _answer

    def log_message(self, *args):
        pass


class TransportTest(QgisCase):
    def setUp(self):
        super().setUp()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.seen = []
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:%d" % self.server.server_port
        from bridge.transport import Network
        self.network = Network()

    def job(self, method, path, body=None, timeout=10, base=None):
        from bridge.tasks import Job
        from bridge.transport import QgisTransport
        network = self.network
        url = "%s%s?token=%s" % (base or self.base, path, TOKEN.replace(":", "%3A"))
        job = Job("test", lambda job: QgisTransport(network, job.feedback).request(
            method, url, body, {"Content-Type": "application/json"}, timeout),
            lambda job: setattr(self, "ended", True))
        self.ended = False
        QgsApplication.taskManager().addTask(job)
        return job

    def fetch(self, *args, **more):
        job = self.job(*args, **more)
        wait(lambda: self.ended)
        return job

    def test_answers_keep_status_and_body(self):
        for status in (200, 302, 400, 401, 403, 404, 429, 500, 503):
            for method, body in (("GET", None), ("POST", b'{"a": 1}')):
                with self.subTest(status=status, method=method):
                    job = self.fetch(method, "/%d" % status, body)
                    self.assertIsNone(job.error)
                    self.assertEqual(job.result.status, status)
                    self.assertEqual(json.loads(job.result.body), {"error": "ñandú"})
                    self.assertEqual(job.result.headers["location"], "/elsewhere")
                    self.assertEqual(self.server.seen[-1][2], body or b"")
        self.assertEqual(len(self.server.seen), 18)     # no redirect was followed
        self.assertTrue(all("Cookie" not in seen[3] for seen in self.server.seen))
        self.assertIn("token=A%3Ax", self.server.seen[0][1])

    def test_no_answer_is_a_network_error(self):
        from core.errors import NetworkError
        for path, more in (("/drop", {}), ("/slow", {"timeout": 0.3}),
                           ("/x", {"base": "http://127.0.0.1:1"})):
            for method, body in (("GET", None), ("POST", b"{}")):
                with self.subTest(path=path, method=method):
                    job = self.fetch(method, path, body, **more)
                    self.assertIsInstance(job.error, NetworkError)
                    self.assertNotIn(TOKEN[2:], str(job.error))

    def test_the_timeout_of_qgis_does_not_log_the_token(self):
        from core.errors import NetworkError
        before = QgsNetworkAccessManager.timeout()
        self.addCleanup(QgsNetworkAccessManager.setTimeout, before)
        QgsNetworkAccessManager.setTimeout(200)
        for method, body in (("GET", None), ("POST", b"{}")):
            with self.subTest(method=method):
                self.assertEqual(self.fetch(method, "/slow", body).result.status, 200)
                late = self.fetch(method, "/slow", body, timeout=0.4)
                self.assertIsInstance(late.error, NetworkError)
        self.assertNotIn("token=", repr(self.logged))

    def test_many_requests_in_several_threads(self):
        from bridge.tasks import Job
        from bridge.transport import QgisTransport
        url = self.base + "/%d?token=" + TOKEN

        def work(job):
            transport = QgisTransport(self.network, job.feedback)
            for turn in range(150):
                for method, body in (("GET", None), ("POST", b"{}")):
                    status = (200, 404, 500)[turn % 3]
                    answer = transport.request(method, url % status, body,
                                               {"Content-Type": "text/plain"}, 10)
                    if answer.status != status or not answer.body:
                        raise AssertionError("mixed-up answer")

        ended = []
        jobs = [Job("test", work, ended.append) for _ in range(6)]
        for job in jobs:
            QgsApplication.taskManager().addTask(job)
        wait(lambda: len(ended) == len(jobs), timeout=60)
        self.assertEqual([job.error for job in jobs], [None] * len(jobs))

    def test_cancel_stops_a_download_but_not_a_write(self):
        from core.errors import Cancelled
        for method, stops in (("GET", True), ("POST", False)):
            with self.subTest(method=method):
                self.server.seen.clear()
                job = self.job(method, "/slow", b"{}" if method == "POST" else None)
                wait(lambda: self.server.seen)
                begun = time.monotonic()
                job.cancel()
                wait(lambda: self.ended)
                if stops:
                    self.assertLess(time.monotonic() - begun, 1.0)
                    self.assertIsInstance(job.error, Cancelled)
                else:
                    self.assertEqual(job.result.status, 200)

    def test_a_cancelled_write_is_not_waited_for_very_long(self):
        from core.errors import NetworkError
        with mock.patch("bridge.transport.LAST_SECONDS", 0.2):
            job = self.job("POST", "/slow", b"{}")
            wait(lambda: self.server.seen)
            begun = time.monotonic()
            job.cancel()
            wait(lambda: self.ended)
        self.assertLess(time.monotonic() - begun, 1.0)
        self.assertIsInstance(job.error, NetworkError)      # outcome unknown
        wait(lambda: not self.network._replies)

    def test_closing_lets_the_workers_go_but_not_the_write(self):
        from core.errors import NetworkError
        job = self.job("POST", "/slow", b"{}")
        wait(lambda: self.server.seen)
        begun = time.monotonic()
        self.network.close()
        wait(lambda: self.ended)
        self.assertLess(time.monotonic() - begun, 1.0)
        self.assertIsInstance(job.error, NetworkError)      # outcome unknown
        late = self.fetch("GET", "/200")
        self.assertIsInstance(late.error, NetworkError)
        self.assertEqual(len(self.server.seen), 1)
        wait(lambda: not self.network._replies)


# -- settings -----------------------------------------------------------------

class SettingsTest(QgisCase):
    def setUp(self):
        super().setUp()
        from bridge.settings import ConnectionSettings
        from core.links import Connection
        self.settings = ConnectionSettings()
        self.connection = Connection("app.amigocloud.com", TOKEN, 7)
        self.auth = QgsApplication.authManager()
        self.addCleanup(self.settings.clear)

    def without_password(self):
        self.auth.clearMasterPassword()

    def with_password(self):
        self.auth.setMasterPassword("test", True)
        self.assertTrue(self.auth.masterPasswordIsSet())

    def files_with_token(self):
        QgsSettings().sync()
        old = QSettings("AmigoCloud", "QGIS.Plugin")
        old.sync()
        return [str(f) for f in HOME.rglob("*")
                if f.is_file() and TOKEN[2:].encode() in f.read_bytes()]

    def test_without_master_password_the_token_is_not_written(self):
        self.without_password()
        self.assertFalse(self.settings.save(self.connection, "Trees"))
        self.assertIsNone(QApplication.activeModalWidget())
        self.assertEqual(self.settings.saved(), ("app.amigocloud.com", 7))
        self.assertEqual(self.files_with_token(), [])
        self.assertIsNone(self.settings.load())

    def test_token_goes_to_the_encrypted_store(self):
        self.with_password()
        self.assertTrue(self.settings.save(self.connection, "Trees"))
        self.assertEqual(self.files_with_token(), [])
        self.assertEqual(self.settings.load(), self.connection)
        self.assertEqual(self.settings.project_name(), "Trees")
        before = self.auth.configIds()
        self.assertTrue(self.settings.save(self.connection))
        self.assertEqual(self.auth.configIds(), before)     # updated, not added
        self.without_password()
        from core.errors import AuthError
        with self.assertRaises(AuthError):
            self.settings.load()
        # A new token that can't be stored must not leave the old one in its place.
        self.assertFalse(self.settings.save(self.connection))
        self.assertIsNone(self.settings.load())
        self.with_password()
        self.assertTrue(self.settings.save(self.connection))
        self.settings.clear()
        self.assertEqual(self.auth.configIds(), [])
        self.assertIsNone(self.settings.load())

    def test_login_is_encrypted_and_renewed(self):
        from core.login import Login
        login = Login("ana@example.com", "AccessSecret1", "RefreshSecret1", 1900000000)
        connection = replace(self.connection, token="", login=login)
        self.with_password()
        self.assertTrue(self.settings.save(connection, "Trees"))

        def loaded():
            got = self.settings.load()
            return (got.token, got.login.email, got.login.access, got.login.refresh,
                    got.login.renew_at)
        self.assertEqual(loaded(), ("", "ana@example.com", "AccessSecret1", "RefreshSecret1",
                                    1900000000))
        login.access = "AccessSecret2"
        self.settings.save_renewed(connection)
        self.assertEqual(loaded()[2], "AccessSecret2")
        self.assertEqual(len(self.auth.configIds()), 1)
        QgsSettings().sync()
        for path in HOME.rglob("*"):
            if path.is_file():
                self.assertNotRegex(path.read_bytes(), b"AccessSecret|RefreshSecret", str(path))
        self.without_password()
        from core.errors import AuthError
        with self.assertRaisesRegex(AuthError, "log in again"):
            self.settings.load()
        self.with_password()
        self.assertTrue(self.settings.save(self.connection))        # a token instead
        self.assertEqual((self.settings.load(), self.settings.email()), (self.connection, ""))
        self.settings.clear()
        self.settings.save_renewed(connection)      # logged out meanwhile: nothing comes back
        self.assertEqual(self.auth.configIds(), [])

    def old_settings(self):
        old = QSettings("AmigoCloud", "QGIS.Plugin")
        old.setValue("tokenValue", TOKEN)
        old.setValue("urlValue", "https://app.amigocloud.com/api/v1")
        old.setValue("projectIdValue", "7")
        old.setValue("nameValue", "Trees")
        old.sync()

    def test_token_of_the_old_plugin_is_moved(self):
        self.with_password()
        self.old_settings()
        self.assertTrue(self.files_with_token())
        self.assertEqual(self.settings.load(), self.connection)
        self.assertEqual(self.files_with_token(), [])
        self.assertEqual(self.settings.load(), self.connection)

    def test_old_token_stays_until_it_can_be_moved(self):
        self.without_password()
        self.old_settings()
        self.assertEqual(self.settings.load(), self.connection)
        self.assertTrue(self.files_with_token())
        self.assertTrue(self.settings.unprotected)
        self.with_password()
        self.assertEqual(self.settings.load(), self.connection)
        self.assertEqual(self.files_with_token(), [])
        self.assertFalse(self.settings.unprotected)

    def test_old_token_can_be_removed(self):
        self.without_password()
        self.old_settings()
        self.settings.load()
        self.settings.forget_old()
        self.assertEqual((self.files_with_token(), self.settings.unprotected), ([], False))


# -- layers -------------------------------------------------------------------

COLUMNS = [
    {"name": "amigo_id", "type": "string", "nullable": False, "default": "GENERATE_UUID",
     "auto_populate": True, "editable": False, "max_length": 32},
    {"name": "name", "type": "string", "alias": "Tree name", "nullable": False, "max_length": 10},
    {"name": "state", "type": "string", "choices": [
        {"code": "B", "value": "Good"}, {"code": "M", "value": "Bad"}]},
    {"name": "level", "type": "float", "choices": [
        {"code": 1.0, "value": "One"}, {"code": 0.5, "value": "Half"}]},
    {"name": "height", "type": "float"},
    {"name": "lanes", "type": "integer", "default": 2, "nullable": False},
    {"name": "safe", "type": "boolean"},
    {"name": "seen", "type": "datetime"},
    {"name": "day", "type": "date"},
    {"name": "at", "type": "time"},
    {"name": "number", "type": "integer", "default": "SEQUENCE", "auto_populate": True,
     "editable": False},
    {"name": "geom", "type": "geometry", "geometry_type": "POINT"},
]
STYLE = [{"type": "point", "color": "#e8590c", "opacity": 0.5, "outline-color": "#ffffff",
          "outline-size": 1, "outline-opacity": 1}]


def ids(count):
    return ["%032x" % (n + 1) for n in range(count)]


def make_rows(count):
    from struct import pack
    return [{"amigo_id": amigo_id, "_v": "1", "name": "Tree %d" % n, "state": "B", "level": 0.5,
             "height": n + 0.25, "lanes": n, "safe": True, "seen": "2026-12-24 01:02:03+00:00",
             "day": "2026-12-24", "at": "10:20:30", "number": n,
             "geom": pack("<BIIdd", 1, 0x20000001, 4326, n * 0.1, 1.0).hex().upper()}
            for n, amigo_id in enumerate(ids(count))]


def make_checkout(path, count=3, columns=COLUMNS, **meta):
    from core.api import DatasetInfo
    from core.schema import Schema
    from core.store import Checkout
    info = DatasetInfo(id=5, name="Trees", geo_type="point", wkt_geo_type="POINT",
                       geometry_column="geom", display_field="name")
    schema = Schema.from_api(columns, "geom")
    with Checkout.create(str(path), info, schema, host="app.amigocloud.com", project_id=7,
                         project_name="Park", permission="ADMIN") as checkout:
        rows = make_rows(count)
        checkout.apply_remote(rows)
        checkout.finish_fill()
        checkout.finish_sync(master_state="m1")
        if meta:
            checkout.set_meta(**meta)
    return schema


class LayersTest(QgisCase):
    def setUp(self):
        super().setUp()
        self.folder = tempfile.TemporaryDirectory(dir=str(HOME))
        self.path = str(Path(self.folder.name) / "d5.gpkg")
        self.schema = make_checkout(self.path)
        self.addCleanup(self.folder.cleanup)
        self.addCleanup(QgsProject.instance().clear)

    def load(self, can_edit=True, style=STYLE):
        from bridge import layers
        return layers.load(self.path, "Trees", "app.amigocloud.com", 7, 5, "Park", self.schema,
                           can_edit, style, "name")

    def index(self, layer, name):
        return layer.fields().indexOf(name)

    def test_fields_follow_the_columns(self):
        layer = self.load()
        self.assertTrue(layer.isValid())
        kinds = {f.name(): layer.editorWidgetSetup(i).type()
                 for i, f in enumerate(layer.fields())}
        self.assertEqual(kinds, {
            "_fid": "Hidden", "amigo_id": "TextEdit", "name": "TextEdit", "state": "ValueMap",
            "level": "ValueMap", "height": "TextEdit", "lanes": "Range", "safe": "ValueMap",
            "seen": "DateTime", "day": "DateTime", "at": "TextEdit", "number": "Range"})
        self.assertEqual(layer.attributeAlias(self.index(layer, "name")), "Tree name")
        form = layer.editFormConfig()
        locked = [f.name() for i, f in enumerate(layer.fields()) if form.readOnly(i)]
        self.assertEqual(locked, ["amigo_id", "number"])
        self.assertEqual(layer.displayExpression(), '"name"')
        # Choices are shown by their label, also when the code is a number.
        feature = next(layer.getFeatures())
        shown = {}
        for name in ("state", "level", "safe", "at"):
            i = self.index(layer, name)
            setup = layer.editorWidgetSetup(i)
            shown[name] = QgsApplication.fieldFormatterRegistry().fieldFormatter(setup.type()) \
                .representValue(layer, i, setup.config(), None, feature[name])
        self.assertEqual(shown, {"state": "Good", "level": "Half", "safe": "Yes",
                                 "at": "10:20:30"})

    def test_rules_are_checked_before_saving(self):
        layer = self.load()
        name = self.index(layer, "name")
        feature = QgsVectorLayerUtils.createFeature(layer)
        self.assertEqual(feature["lanes"], 2)       # the server's default
        for value, good in (("Oak", True), ("x" * 10, True), ("x" * 11, False),
                            (None, False)):
            feature.setAttribute(name, value)
            self.assertEqual(
                QgsVectorLayerUtils.validateAttribute(layer, feature, name)[0], good, value)
        self.assertTrue(QgsVectorLayerUtils.validateAttribute(
            layer, feature, self.index(layer, "state"))[0])
        at = self.index(layer, "at")
        for value, good in (("14:30", True), ("9:05:01.25", True), ("25:00", False),
                            ("noon", False), (None, True)):
            feature.setAttribute(at, value)
            self.assertEqual(
                QgsVectorLayerUtils.validateAttribute(layer, feature, at)[0], good, value)
        # The file itself must accept a new row that only has what the user typed.
        for i in range(len(layer.fields())):
            good, problems = QgsVectorLayerUtils.validateAttribute(layer, feature, i)
            self.assertTrue(good or i == name, (layer.fields()[i].name(), problems))

    def test_the_form_changes_only_what_the_user_edits(self):
        from bridge import layers
        from core.store import Checkout
        with Checkout.open(self.path) as checkout:
            row = dict(make_rows(1)[0], _v="2", safe=None, at="10:11:12.5", seen=None, lanes=0,
                       state=None, level=None, height=None, day=None)
            checkout.apply_remote([row])
        layer = self.load()
        # A layer from before the form was changed is set up again, once.
        layer.setEditorWidgetSetup(self.index(layer, "safe"), QgsEditorWidgetSetup("CheckBox", {}))
        layer.removeCustomProperty(layers.FORM)
        layers.follow_columns(layer, self.schema)
        for value, saved in ((None, None), ("true", 1), ("false", 0)):
            self.assertTrue(layer.startEditing())
            form = QgsAttributeForm(layer, layer.getFeature(1))
            form.show()
            form.changeAttribute("name", "Oak")
            if value:
                form.changeAttribute("safe", value)
            self.assertTrue(form.save())
            form.close()
            self.assertTrue(layer.commitChanges(), layer.commitErrors())
            with Checkout.open(self.path) as checkout:
                fields = {f.column: f.after for f in checkout.pending()[0].fields}
            self.assertEqual(fields, {"name": "Oak"} if value is None
                             else {"name": "Oak", "safe": saved})
        self.assertTrue(layer.startEditing())
        fresh = QgsVectorLayerUtils.createFeature(layer, QgsGeometry.fromWkt("POINT(1 1)"))
        form = QgsAttributeForm(layer, fresh)
        form.setMode(QgsAttributeEditorContext.Mode.AddFeatureMode)
        form.show()
        form.changeAttribute("name", "New")
        self.assertTrue(form.save())
        form.close()
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        with Checkout.open(self.path) as checkout:
            added = next(c for c in checkout.pending() if c.op == "I")
        self.assertEqual({f.column: f.after for f in added.fields}, {"name": "New", "lanes": 2})

    def test_a_typed_time_is_saved_as_it_is_shown(self):
        """Also into an empty field, where QGIS uses the computer's time zone."""
        from bridge import layers
        from core.schema import _datetime_local
        from core.store import Checkout
        zone = mock.patch.dict(os.environ, TZ="America/Lima")
        zone.start()
        time.tzset()
        self.addCleanup(time.tzset)
        self.addCleanup(zone.stop)
        path = str(Path(self.folder.name) / "times.gpkg")
        schema = make_checkout(path)
        layer = layers.load(path, "Times", "app.amigocloud.com", 7, 5, "Park", schema, True)
        index = layer.fields().indexOf("seen")
        self.assertTrue(layer.startEditing())
        layer.changeAttributeValue(2, index, None)
        self.assertTrue(layer.commitChanges())
        for fid, shown, saved in ((1, "2026-05-05 10:00:00 UTC", "2026-05-05T10:00:00"),
                                  (2, "2026-05-05 10:00:00 -05", "2026-05-05T15:00:00")):
            self.assertTrue(layer.startEditing())
            form = QgsAttributeForm(layer, layer.getFeature(fid))
            form.show()
            box = next(w for w in form.findChildren(QDateTimeEdit)
                       if w.displayFormat().startswith("yyyy-MM-dd HH"))
            if fid == 2:        # the calendar fills an empty field
                box.setDateTime(QDateTime.currentDateTime())
            zone = box.text()[19:]
            box.setDate(QDate(2026, 5, 5))
            box.setTime(QTime(10, 0))       # like typing: leaves the time zone alone
            self.assertEqual(box.text()[19:], zone)
            self.assertEqual(box.text(), shown)
            self.assertTrue(form.save())
            form.close()
            self.assertTrue(layer.commitChanges(), layer.commitErrors())
            with Checkout.open(path) as checkout:
                change = next(c for c in checkout.pending() if c.fid == fid)
            # QGIS 4 writes "-05:00" where QGIS 3 writes "Z"; AmigoCloud gets UTC.
            after = _datetime_local(change.fields[0].after)
            self.assertTrue(after.startswith(saved), change)

    def test_style_group_and_rights(self):
        from bridge import layers
        layer = self.load(can_edit=False)
        self.assertTrue(layer.readOnly())
        self.assertFalse(layer.startEditing())
        symbol = layer.renderer().symbol()
        self.assertEqual(symbol.color().name(), "#e8590c")
        self.assertAlmostEqual(symbol.color().alphaF(), 0.5, 2)
        second = self.load()
        groups = QgsProject.instance().layerTreeRoot().findGroups()
        self.assertEqual([(g.name(), len(g.findLayers())) for g in groups], [("Park", 2)])
        with mock.patch.object(layers, "checkout_path", lambda *key: self.path):
            self.assertEqual({one.id() for one in layers.find("app.amigocloud.com", 7, 5)},
                             {layer.id(), second.id()})
            self.assertEqual(layers.find("app.amigocloud.com", 8), [])
            # A layer that got our properties with a pasted style is not ours.
            other = QgsVectorLayer("Point", "other", "memory")
            for key in layer.customPropertyKeys():
                other.setCustomProperty(key, layer.customProperty(key))
            QgsProject.instance().addMapLayer(other)
            self.assertEqual(len(layers.find("app.amigocloud.com", 7, 5)), 2)
            layer.setSubsetString("lanes > 0")
            self.assertEqual(len(layers.find("app.amigocloud.com", 7, 5)), 2)
        for odd in (None, [], [{}], [{"type": "point"}], [{"type": "point", "color": 5}],
                    [{"type": "point", "color": "#zz", "opacity": "x"}], ["x"],
                    [{"type": "point", "color": "#123456", "opacity": None,
                      "outline-size": "wide", "size": []}]):
            layers.apply_style(layer, odd)

    def test_points_go_above_lines_above_polygons(self):
        from bridge import layers
        from core.api import DatasetInfo
        from core.schema import Schema
        from core.store import Checkout
        group = lambda: QgsProject.instance().layerTreeRoot().findGroups()[0]
        kinds = ("POLYGON", "POINT", None, "LINESTRING", "POLYGON", "POINT")
        for number, kind in enumerate(kinds):
            path = str(Path(self.folder.name) / ("n%d.gpkg" % number))
            columns = [c for c in COLUMNS if c["name"] in ("amigo_id", "name")]
            if kind:
                columns.append({"name": "geom", "type": "geometry", "geometry_type": kind})
            schema = Schema.from_api(columns, "geom" if kind else None)
            with Checkout.create(path, DatasetInfo(id=number, name=str(kind)), schema) as checkout:
                checkout.finish_fill()
            layer = layers.load(path, "%s %d" % (kind, number), "h", 1, number, "Park", schema, True)
            self.assertTrue(layer.isValid())
        self.assertEqual([node.name() for node in group().children()],
                         ["POINT 5", "POINT 1", "LINESTRING 3", "POLYGON 4", "POLYGON 0", "None 2"])

    def test_new_columns_keep_what_the_user_set_up(self):
        from bridge import layers
        from core.schema import Schema
        from core.store import Checkout
        layer = self.load()
        layer.renderer().setSymbol(QgsMarkerSymbol.createSimple({"color": "#00ff00", "size": "7"}))
        labels = QgsPalLayerSettings()
        labels.fieldName = "name"
        layer.setLabeling(QgsVectorLayerSimpleLabeling(labels))
        layer.setLabelsEnabled(True)
        layer.setFieldAlias(self.index(layer, "height"), "My height")
        layer.setName("My trees")
        layer_id = layer.id()
        self.assertFalse(layers.follow_columns(layer, self.schema))

        columns = [dict(c) for c in COLUMNS if c["name"] != "safe"]
        columns[2]["choices"] = [{"code": "B", "value": "Fine"}]
        columns.insert(4, {"name": "notes", "type": "string", "alias": "Notes"})
        schema = Schema.from_api(columns, "geom")
        with Checkout.open(self.path) as checkout:
            checkout.migrate(schema, "h2")
        self.assertTrue(layers.follow_columns(layer, schema))
        self.assertFalse(layers.follow_columns(layer, schema))

        names = [f.name() for f in layer.fields()]
        self.assertIn("notes", names)
        self.assertNotIn("safe", names)
        self.assertEqual((layer.id(), layer.name()), (layer_id, "My trees"))
        self.assertEqual(layer.renderer().symbol().color().name(), "#00ff00")
        self.assertEqual(layer.renderer().symbol().size(), 7)
        self.assertTrue(layer.labelsEnabled())
        self.assertEqual(layer.labeling().settings().fieldName, "name")
        self.assertEqual(layer.attributeAlias(self.index(layer, "height")), "My height")
        self.assertEqual(layer.attributeAlias(self.index(layer, "notes")), "Notes")
        state = layer.editorWidgetSetup(self.index(layer, "state")).config()["map"]
        self.assertIn({"Fine": "B"}, state)
        self.assertEqual(layer.featureCount(), 3)
        self.assertEqual(len(list(layer.getFeatures())), 3)
        self.assertTrue(layer.startEditing())
        self.assertTrue(layer.rollBack())

    def test_badge_counts(self):
        from bridge import layers
        iface = FakeIface()
        layer = self.load()
        badges = layers.Badges(iface.tree)
        node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
        for count, shown in ((0, 0), (1, 1), (1, 1), (12, 1), (500, 1), (0, 0), (3, 1)):
            badges.show(layer, count)
            self.assertEqual(len(iface.tree.indicators(node)), shown, count)
        self.assertIn("3 changes", iface.tree.indicators(node)[0].toolTip())
        badges.clear()
        self.assertEqual(iface.tree.indicators(node), [])


# -- controller, against the test server ----------------------------------------

def new_field(name, kind, declared):
    with warnings.catch_warnings():     # the new form does not exist in QGIS 3.28
        warnings.simplefilter("ignore", DeprecationWarning)
        return QgsField(name, kind, declared)


class ControllerTest(QgisCase):
    @classmethod
    def setUpClass(cls):
        from tests.server import TestServer
        cls.server = TestServer(state_delay=0.1)
        cls.server.start()
        cls.addClassCleanup(cls.server.stop)

    def setUp(self):
        super().setUp()
        from bridge import layers
        self.server.clear_faults()
        self.server.hang_seconds = 3
        self.secrets += [token[2:] for token in self.server.tokens]
        QgsApplication.authManager().setMasterPassword("test", True)
        self.iface = FakeIface()
        self.events = []
        self.controllers = []
        self.columns = [dict(c) for c in COLUMNS]
        self.ds = self.server.create_dataset("Trees", self.columns, self.rows(5),
                                             display_field="name")
        self.table = "dataset_%d" % self.ds
        self.path = layers.checkout_path(self.host, self.server.project_id, self.ds)
        self.addCleanup(self.clean)

    def clean(self):
        for controller in self.controllers:
            if controller._alive:
                controller.unload()
        wait(lambda: not any(c._jobs for c in self.controllers), what="tasks to end")
        QgsProject.instance().clear()
        self.controllers[-1]._settings.clear()
        self.server.delete_dataset(self.ds)
        pump(0.05)

    @property
    def host(self):
        return self.server.url.split("//")[1]

    @staticmethod
    def rows(count):
        rows = make_rows(count)
        for n, row in enumerate(rows):
            del row["_v"], row["number"]
            row["geom"] = "POINT(%d 1)" % n
        return rows

    def controller(self, connect=True, token=None, link=None):
        from bridge.controller import Controller
        controller = Controller(self.iface)
        self.controllers.append(controller)
        for name in ("connectionChanged", "datasetsChanged", "datasetChanged",
                     "operationFinished", "failed", "layersMissing"):
            getattr(controller, name).connect(
                lambda *args, name=name: self.events.append((name,) + args))
        if connect:
            controller.connect_to(token or self.server.token, link or self.server.link)
            self.assertEqual(controller.connection_state, "connecting")
            wait(lambda: controller.connection_state != "connecting")
            self.assertEqual(controller.connection_state, "ready", self.events)
            self.idle(controller)
        return controller

    def idle(self, controller):
        wait(lambda: not controller._jobs and not controller._edit_timer.isActive(),
             what="the tasks to finish")
        pump(0.02)

    def row(self, controller, ds=None):
        return next(r for r in controller.datasets() if r.id == (ds or self.ds))

    def finished(self, kind):
        return [e[3] for e in self.events if e[:3] == ("operationFinished", self.ds, kind)]

    def failures(self):
        return [e[1:] for e in self.events if e[0] == "failed"]

    def checked_out(self, **more):
        controller = self.controller(**more)
        controller.check_out(self.ds)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertTrue(self.row(controller).checked_out)
        return controller, self.iface.active

    def edit(self, layer, amigo_id, commit=True, **values):
        self.assertTrue(layer.isEditable() or layer.startEditing())
        feature = next(layer.getFeatures("amigo_id = '%s'" % amigo_id))
        for name, value in values.items():
            self.assertTrue(layer.changeAttributeValue(
                feature.id(), layer.fields().indexOf(name), value))
        if commit:
            self.assertTrue(layer.commitChanges(), layer.commitErrors())

    def on_server(self, amigo_id, column="name"):
        rows = self.server.sql("SELECT %s FROM %s WHERE amigo_id='%s'"
                               % (column, self.table, amigo_id))
        return rows[0][column] if rows else None

    # -- datasets that are linked

    def linked(self, required=False, columns=()):
        """Visits: each row belongs to one of the trees. Tree 5 has none."""
        self.visits = self.server.create_dataset("Visits", [
            {"name": "note", "type": "string"},
            {"name": "tree", "type": "string", "alias": "Tree", "max_length": 32,
             "nullable": not required, "related_to": self.ds}] + list(columns), [
            {"amigo_id": "%032x" % (900 + n), "note": "Visit %d" % n, "tree": ids(5)[n % 2]}
            for n in range(4)])
        self.addCleanup(lambda: self.visits in self.server._datasets
                        and self.server.delete_dataset(self.visits))

    def both(self, **more):
        """Trees and its visits, checked out."""
        self.linked(**more)
        controller, trees = self.checked_out()
        self.assertEqual(self.row(controller).linked, ["Visits"])
        controller.check_out_linked(self.ds)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertEqual(self.row(controller).linked, [])
        return controller, trees, self.layer_of(self.visits)

    def layer_of(self, ds):
        from bridge import layers
        layer, = layers.find(self.host, self.server.project_id, ds)
        return layer

    @staticmethod
    def relations():
        return list(QgsProject.instance().relationManager().relations().values())

    def form(self, layer, feature):
        form = QgsAttributeForm(layer, feature, QgsAttributeEditorContext())

        def close():
            form.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.addCleanup(close)
        form.show()
        return form

    def picked(self, form, name=None):
        """Wait until the box that picks a tree shows this name, or anything."""
        def shown():
            words = [box.currentText() for widget in
                     form.findChildren(QgsRelationReferenceWidget)
                     for box in widget.findChildren(QComboBox)]
            return name in words if name else any(words)
        wait(shown, 5, "the name of the linked row")
        pump(0.2)

    def widget(self, layer, name="tree"):
        return layer.editorWidgetSetup(layer.fields().indexOf(name)).type()

    def visit(self, number=0):
        return self.server.sql("SELECT tree, note FROM dataset_%d WHERE amigo_id = '%032x'"
                               % (self.visits, 900 + number))

    def test_linked_rows_are_shown_and_chosen(self):
        controller, trees, visits = self.both()
        relation, = self.relations()
        self.assertTrue(relation.isValid())
        self.assertEqual(relation.name(), "Visits")
        self.assertEqual((relation.referencedLayer(), relation.referencingLayer()),
                         (trees, visits))
        first = next(trees.getFeatures("amigo_id = '%s'" % ids(1)[0]))
        self.assertEqual(sorted(f["note"] for f in relation.getRelatedFeatures(first)),
                         ["Visit 0", "Visit 2"])
        self.assertTrue(self.form(trees, first).findChildren(QgsRelationEditorWidget))

        visits.startEditing()
        visit = next(visits.getFeatures("note = 'Visit 0'"))
        form = self.form(visits, visit)
        self.picked(form, "Tree 0")
        form.changeAttribute("note", "Edited")
        self.assertTrue(form.save())
        self.assertEqual(visits.getFeature(visit.id())["tree"], ids(1)[0])
        box, = [box for widget in form.findChildren(QgsRelationReferenceWidget)
                for box in widget.findChildren(QComboBox) if box.currentText()]
        wait(lambda: box.count() == 6, 5, "the list of trees")
        self.assertEqual([box.itemText(i) for i in range(box.count())],
                         ["NULL"] + ["Tree %d" % n for n in range(5)])
        box.setCurrentIndex(4)
        self.assertTrue(form.save())
        self.assertTrue(visits.commitChanges(), visits.commitErrors())
        self.idle(controller)

        change, = controller.pending(self.visits)
        shown = {f.column: f.names for f in change.fields}["tree"]
        self.assertEqual((shown[ids(1)[0]], shown[ids(5)[3]]), ("Tree 0", "Tree 3"))
        controller.check_in(self.visits)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertEqual(self.visit(), [{"tree": ids(5)[3], "note": "Edited"}])

    def test_new_row_with_new_linked_rows(self):
        """All added before anything is saved, and checked in in the wrong order first."""
        controller, trees, visits = self.both()
        trees.startEditing()
        visits.startEditing()
        tree = QgsVectorLayerUtils.createFeature(
            trees, QgsGeometry.fromWkt("POINT(9 1)"), {trees.fields().indexOf("name"): "New tree"})
        self.assertRegex(tree["amigo_id"], "^[0-9a-f]{32}$")
        self.assertTrue(trees.addFeature(tree))
        visit = QgsVectorLayerUtils.createFeature(
            visits, QgsGeometry(), {visits.fields().indexOf("note"): "First visit",
                                    visits.fields().indexOf("tree"): tree["amigo_id"]})
        self.assertTrue(visits.addFeature(visit))
        for layer in (visits, trees):
            self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.idle(controller)

        controller.check_in(self.visits)
        self.idle(controller)
        change, = controller.pending(self.visits)
        self.assertEqual(change.error, "“Tree” links to a row that is not on AmigoCloud. If you "
                                       "added that row in QGIS, check in “Trees” first.")
        for ds in (self.ds, self.visits):
            controller.check_in(ds)
            self.idle(controller)
        self.assertEqual(controller.pending(self.visits), [])
        self.assertEqual(self.server.sql(
            "SELECT t.name FROM dataset_%d v JOIN %s t ON t.amigo_id = v.tree WHERE note = "
            "'First visit'" % (self.visits, self.table)), [{"name": "New tree"}])

    def test_links_survive_without_the_other_layer(self):
        """The widget of QGIS that picks a row empties the link if its relation is gone."""
        controller, trees, visits = self.both()
        self.assertEqual(self.widget(visits), "RelationReference")
        visits.startEditing()
        opened = self.form(visits, next(visits.getFeatures("note = 'Visit 0'")))
        self.picked(opened)
        QgsProject.instance().removeMapLayer(trees.id())
        self.idle(controller)
        self.assertEqual((self.relations(), self.widget(visits)), ([], "TextEdit"))
        later = self.form(visits, next(visits.getFeatures("note = 'Visit 1'")))
        for form in (opened, later):
            form.changeAttribute("note", "Edited")
            self.assertTrue(form.save())
        self.assertEqual(sorted(f["tree"] for f in visits.getFeatures("note = 'Edited'")),
                         ids(5)[:2])
        self.assertTrue(visits.commitChanges(), visits.commitErrors())

        controller.open_layer(self.ds)
        self.assertEqual((len(self.relations()), self.widget(visits)), (1, "RelationReference"))

    def test_relations_in_a_project_file(self):
        controller, trees, visits = self.both()
        project, saved = QgsProject.instance(), str(HOME / "linked.qgs")
        self.assertTrue(project.write(saved))
        for _ in range(3):
            project.clear()
            self.assertTrue(project.read(saved))
            self.idle(controller)
            relation, = self.relations()
            self.assertTrue(relation.isValid())
            self.assertEqual(self.widget(self.layer_of(self.visits)), "RelationReference")
        self.assertFalse(project.isDirty())

        project.clear()
        os.rename(self.path, self.path + ".away")       # the copy of the trees is gone
        self.assertTrue(project.read(saved))
        self.assertEqual(self.widget(self.layer_of(self.visits)), "TextEdit")
        self.idle(controller)
        self.assertEqual((self.relations(), self.widget(self.layer_of(self.visits))),
                         ([], "TextEdit"))
        os.rename(self.path + ".away", self.path)

    def test_links_that_come_and_go_on_the_server(self):
        controller, trees, visits = self.both()
        self.server.alter_column(self.visits, "tree", related_to=None)
        self.server.add_column(self.visits, {"name": "other", "type": "string",
                                             "related_to": self.ds})
        self.server.add_column(self.visits, {"name": "third", "type": "string",
                                             "related_to": self.ds})
        self.server.settle()
        controller.get_updates(self.visits)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertEqual({r.name() for r in self.relations()},
                         {"Visits (other)", "Visits (third)"})
        self.assertEqual([self.widget(visits, name) for name in ("tree", "other", "third")],
                         ["TextEdit", "RelationReference", "RelationReference"])

    def test_deleting_a_row_that_others_need(self):
        controller, trees, visits = self.both(required=True)
        self.assertEqual(self.row(controller).deletes_in, ["Visits"])
        self.assertEqual(self.row(controller, self.visits).deletes_in, [])
        trees.startEditing()
        trees.deleteFeature(next(trees.getFeatures("amigo_id = '%s'" % ids(1)[0])).id())
        self.assertTrue(trees.commitChanges())
        self.assertEqual(visits.featureCount(), 4, "QGIS leaves this to AmigoCloud")
        self.idle(controller)
        controller.check_in(self.ds)
        self.idle(controller)
        controller.get_updates(self.visits)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertEqual(sorted(f["note"] for f in visits.getFeatures()), ["Visit 1", "Visit 3"])

    def test_link_to_a_row_outside_the_area(self):
        self.linked()
        controller = self.controller()
        self.iface.canvas.setExtent(QgsRectangle(0.5, 0, 10, 2))    # without Tree 0
        controller.check_out(self.ds, extent_only=True)
        controller.check_out(self.visits)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        visits = self.layer_of(self.visits)
        visits.startEditing()
        visit = next(visits.getFeatures("note = 'Visit 0'"))
        form = self.form(visits, visit)
        self.picked(form)
        form.changeAttribute("note", "Edited")
        self.assertTrue(form.save())
        self.assertEqual(visits.getFeature(visit.id())["tree"], ids(1)[0])
        self.assertTrue(visits.commitChanges(), visits.commitErrors())

    def test_dataset_linked_with_itself(self):
        self.server.add_column(self.ds, {"name": "mother", "type": "string",
                                         "related_to": self.ds})
        controller, trees = self.checked_out()
        self.assertEqual(self.row(controller).linked, [])
        relation, = self.relations()
        self.assertTrue(relation.isValid())
        self.edit(trees, ids(2)[1], mother=ids(1)[0])
        trees.startEditing()
        form = self.form(trees, next(trees.getFeatures("amigo_id = '%s'" % ids(2)[1])))
        self.picked(form, "Tree 0")
        trees.rollBack()
        self.idle(controller)
        controller.check_in(self.ds)
        self.idle(controller)
        self.assertEqual(self.on_server(ids(2)[1], "mother"), ids(1)[0])

    def test_names_of_linked_rows_in_a_conflict(self):
        controller, trees, visits = self.both()
        visit = "%032x" % 900
        self.edit(visits, visit, tree=ids(5)[2])
        self.server.sql("UPDATE dataset_%d SET tree='%s' WHERE amigo_id='%s'"
                        % (self.visits, ids(5)[3], visit))
        self.server.settle()
        self.idle(controller)
        controller.get_updates(self.visits)
        self.idle(controller)
        field, = controller.conflicts(self.visits)[0].fields
        self.assertEqual([field.names[value] for value in (field.base, field.mine, field.theirs)],
                         ["Tree 0", "Tree 2", "Tree 3"])

    def test_other_dataset_removed_from_the_computer(self):
        controller, trees, visits = self.both()
        controller.remove_checkout(self.ds)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertEqual((self.relations(), self.widget(visits)), ([], "TextEdit"))
        self.assertEqual(self.row(controller, self.visits).linked, ["Trees"])
        self.edit(visits, "%032x" % 900, tree=ids(5)[2])
        self.idle(controller)
        change, = controller.pending(self.visits)
        self.assertEqual(change.fields[0].names, {ids(5)[0]: "Row 00000000",
                                                  ids(5)[2]: "Row 00000000"})

    def test_delete_that_the_server_refuses(self):
        controller, trees, visits = self.both()
        self.server.sql("CREATE TABLE keeper (v varchar REFERENCES dataset_%d (amigo_id))"
                        % self.visits)
        self.addCleanup(self.server.sql, "DROP TABLE keeper")
        self.server.sql("INSERT INTO keeper VALUES ('%032x')" % 900)
        visits.startEditing()
        visits.deleteFeature(next(visits.getFeatures("note = 'Visit 0'")).id())
        self.assertTrue(visits.commitChanges())
        self.idle(controller)
        controller.check_in(self.visits)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        change, = controller.pending(self.visits)
        self.assertIn("violates foreign key constraint", change.error)

    def test_warning_before_the_links_are_known(self):
        """Copies made by 2.0.1 have no list of links until they get updates."""
        from core.store import Checkout
        controller, trees, visits = self.both(required=True)
        with Checkout.open(self.path) as checkout:
            checkout.set_meta(links=None)
        controller.refresh()
        self.idle(controller)
        self.assertEqual(self.row(controller).deletes_in, ["Visits"])

    def test_picker_that_the_user_changed(self):
        controller, trees, visits = self.both()
        index = visits.fields().indexOf("tree")
        visits.setEditorWidgetSetup(index, QgsEditorWidgetSetup("UniqueValues", {}))
        controller.refresh()
        self.idle(controller)
        QgsProject.instance().removeMapLayer(trees.id())
        self.idle(controller)
        self.assertEqual(self.widget(visits), "UniqueValues")

    # -- connection

    # -- photos

    def with_photos(self, *names, **more):
        """Trees checked out, with these photos of the first tree on the server."""
        self.gallery = self.server.create_gallery(self.ds, "Fotos ñ")
        self.addCleanup(lambda: self.server.gallery(self.gallery)
                        and self.server.delete_gallery(self.gallery))
        self.photos = [self.server.add_photo(self.gallery, ids(1)[0], b"big " * 9, name)[0]
                       for name in names]
        controller, trees = self.checked_out(**more)
        return controller, trees, self.photo_layer()

    def photo_layer(self):
        from bridge import layers
        found = [one for one in layers.find(self.host, self.server.project_id, self.ds)
                 if layers.gallery(one) is not None]
        self.assertLessEqual(len(found), 1)
        return found[0] if found else None

    def loads(self):
        """What was asked for, for each picture that was downloaded."""
        return [r.params for r in self.server.requests
                if "/related_tables/%d/files/" % self.gallery in r.path]

    @staticmethod
    def shown(form):
        """Sizes of the pictures a form shows."""
        return [label.pixmap().width() for label in form.findChildren(QLabel)
                if label.isVisible() and label.pixmap() and label.pixmap().width() > 40]

    @staticmethod
    def picker(form):
        return next(w for w in form.findChildren(QWidget)
                    if w.metaObject().className() == "QgsExternalStorageFileWidget")

    def picture(self, name="mi foto á.jpg"):
        file = str(HOME / name)
        image = QImage(80, 60, QImage.Format.Format_RGB32)
        image.fill(QColor("red"))
        self.assertTrue(image.save(file))
        return file

    def pick(self, form, file):
        """Choose a file with the button of the widget."""
        from qgis.PyQt.QtCore import QTimer

        def choose(tries=100):
            dialog = next((w for w in APP.topLevelWidgets()
                           if isinstance(w, QFileDialog) and w.isVisible()), None)
            if dialog is None:
                return tries and QTimer.singleShot(50, lambda: choose(tries - 1))
            dialog.findChild(QLineEdit, "fileNameEdit").setText(file)
            return next(b for b in dialog.findChildren(QPushButton)
                        if b.text().replace("&", "") in ("Open", "Choose")).click()

        QTimer.singleShot(50, choose)
        [b for b in self.picker(form).findChildren(QToolButton) if b.isVisible()][-1].click()

    def test_photos_in_the_form_of_their_row(self):
        controller, trees, layer = self.with_photos("azul.jpg", "azul.jpg")
        self.assertEqual((layer.name(), layer.featureCount()), ("Fotos ñ (Trees)", 2))
        self.assertIs(self.iface.active, trees)
        relation, = self.relations()
        self.assertTrue(relation.isValid())
        self.assertEqual((relation.referencedLayer(), relation.referencingLayer()),
                         (trees, layer))
        first = next(trees.getFeatures("amigo_id = '%s'" % ids(1)[0]))
        self.assertEqual(len(list(relation.getRelatedFeatures(first))), 2)

        form = self.form(trees, first)
        wait(lambda: self.shown(form), 10, "the picture in the form of the tree")
        self.assertEqual(self.loads(), [{"medium": ""}])
        for photo in layer.getFeatures():       # both have the same name
            opened = self.form(layer, photo)
            wait(lambda: self.shown(opened), 10, "the picture")
        self.assertEqual(len(self.loads()), 2)
        again = self.form(layer, photo)
        wait(lambda: self.shown(again), 10, "the picture that is here already")
        self.assertEqual(len(self.loads()), 2)
        self.assertEqual(self.failures(), [])

    def test_photo_with_a_path_as_its_name(self):
        """Such a file is not even looked at: neither here nor on another computer."""
        controller, trees, layer = self.with_photos("a.jpg")
        from bridge import layers, pictures
        photo = next(layer.getFeatures())
        good = layers.photo_file(layer, photo)
        self.assertTrue(layers.is_photo_file(good))
        other = self.picture("other.jpg")
        id_ = photo["amigo_id"]
        paths = [other, "//host/share/%s/a.jpg" % id_, os.path.join(good, "..", "..", "a.jpg"),
                 os.path.join(os.path.dirname(good), "..", "..", "x", id_, "a.jpg")]
        for path in paths:
            self.assertFalse(layers.is_photo_file(path), path)
        photo["filename"] = other
        self.assertIsNone(layers.photo_file(layer, photo))
        content = pictures._Shown(other, lambda *_: self.fail("asked for it"))
        problems = []
        content.errorOccurred.connect(problems.append)
        content.fetch()
        wait(lambda: problems, 5, "the refusal")
        self.assertEqual(content.filePath(), other)

    def test_photo_that_cannot_be_shown(self):
        controller, trees, layer = self.with_photos("a.jpg", "b.jpg")
        first, second = layer.getFeatures()
        from bridge import layers
        answers = []
        controller._get_picture(os.path.join(str(HOME), "x", "y", "z", "a.jpg"),
                                lambda *news: answers.append(news))
        wait(lambda: answers, 5, "an answer")
        self.assertIn("another AmigoCloud project", answers.pop()[1])
        self.server.fail_next("500_before", 3, "/files/")
        controller._get_picture(layers.photo_file(layer, first),
                                lambda *news: answers.append(news))
        wait(lambda: answers, 20, "an answer")
        self.assertEqual(answers.pop()[0], "")
        # Closed while the picture is on its way, then the connection goes too.
        self.server.fail_next("timeout", 1, "/files/")
        form = self.form(layer, first)
        pump(0.1)
        form.hide()
        pump(0.1)
        controller.disconnect_account()
        self.idle(controller)
        form = self.form(layer, second)
        pump(0.3)
        self.assertEqual(self.shown(form), [])

    def test_add_and_delete_photos(self):
        controller, trees, layer = self.with_photos("old.jpg")
        self.assertTrue(layer.startEditing())
        old = next(layer.getFeatures())
        photo = QgsVectorLayerUtils.createFeature(
            layer, QgsGeometry(), {layer.fields().indexOf("source_amigo_id"): ids(2)[1]})
        self.assertRegex(photo["amigo_id"], "^[0-9a-f]{32}$")
        form = QgsAttributeForm(layer, photo, QgsAttributeEditorContext())
        self.addCleanup(form.deleteLater)
        form.setMode(QgsAttributeEditorContext.Mode.AddFeatureMode)
        form.show()
        pump(0.2)
        file = self.picture()
        self.pick(form, file)
        wait(lambda: self.shown(form), 5, "the new picture")
        os.remove(file)         # the original can go
        self.assertTrue(form.save())
        self.assertTrue(controller.needs_save(self.ds))
        self.assertTrue(layer.deleteFeature(old.id()))
        self.assertEqual(controller.save_edits(self.ds), (True, ""))
        self.idle(controller)

        counts = self.row(controller).pending
        self.assertEqual((counts.added, counts.deleted), (1, 1))
        self.assertEqual(sorted((c.op, c.label, c.row) for c in controller.pending(self.ds)), [
            ("D", "old.jpg (Tree 0)", ids(1)[0]), ("I", "mi foto á.jpg (Tree 1)", ids(2)[1])])
        controller.check_in(self.ds)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        result, = self.finished("check_in")
        self.assertEqual((result.added, result.deleted, result.rejected), (1, 1, []))
        there = self.server.photos(self.gallery)
        self.assertEqual([(i, r["source_amigo_id"], r["filename"]) for i, r in there.items()],
                         [(photo["amigo_id"], ids(2)[1], "mi foto á.jpg")])
        self.assertEqual(self.row(controller).pending.total, 0)
        self.assertEqual([f["mime_type"] for f in layer.getFeatures()], ["image/jpeg"])

    def test_photos_of_others(self):
        controller, trees, layer = self.with_photos()
        self.assertEqual(self.row(controller).remote, (0, 0, 0))
        self.server.add_photo(self.gallery, ids(1)[0])
        controller.refresh()
        self.idle(controller)
        self.assertEqual(self.row(controller).remote, (1, 0, 0))
        controller.get_updates(self.ds)
        self.idle(controller)
        self.assertEqual(self.finished("get_updates")[0].added, 1)
        self.assertEqual((self.row(controller).remote, layer.featureCount()), ((0, 0, 0), 1))

        # The user takes the layer away: it comes back only when asked for.
        QgsProject.instance().removeMapLayer(layer.id())
        controller.get_updates(self.ds)
        self.idle(controller)
        self.assertIsNone(self.photo_layer())
        controller.open_layer(self.ds)
        self.assertIsNotNone(self.photo_layer())

        self.server.delete_gallery(self.gallery)
        controller.get_updates(self.ds)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertIsNone(self.photo_layer())
        self.assertEqual(list(Path(self.path).parent.glob("d%d_*" % self.ds)), [])

    def test_gallery_made_after_the_check_out(self):
        controller, trees = self.checked_out()
        self.gallery = self.server.create_gallery(self.ds)
        self.server.add_photo(self.gallery, ids(1)[0])
        controller.refresh()
        self.idle(controller)
        self.assertEqual(self.row(controller).remote, (1, 0, 0))
        controller.get_updates(self.ds)
        self.idle(controller)
        self.assertEqual(self.photo_layer().featureCount(), 1)
        controller.remove_checkout(self.ds)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertEqual(QgsProject.instance().mapLayers(), {})
        self.assertEqual(list(Path(self.path).parent.glob("d%d*" % self.ds)), [])
        self.server.delete_gallery(self.gallery)

    def test_check_out_without_the_list_of_photos(self):
        self.gallery = self.server.create_gallery(self.ds)
        self.addCleanup(self.server.delete_gallery, self.gallery)
        self.server.add_photo(self.gallery, ids(1)[0])
        self.server.fail_next("500_before", 3, "related_tables")
        controller, trees = self.checked_out()
        self.assertIsNone(self.photo_layer())
        self.server.clear_faults()
        controller.refresh()
        self.idle(controller)
        self.assertEqual(self.row(controller).remote, (1, 0, 0))

    def test_photos_with_rights_to_read_only(self):
        controller, trees, layer = self.with_photos(
            "a.jpg", token=self.server.token_for("READ"))
        self.assertTrue(layer.readOnly())
        self.assertFalse(layer.startEditing())
        form = self.form(layer, next(layer.getFeatures()))
        wait(lambda: self.shown(form), 10, "the picture")

    def test_photo_in_full_size(self):
        from bridge import layers, pictures
        controller, trees, layer = self.with_photos("a.jpg")
        opened = []
        action, = [a for a in QgsGui.mapLayerActionRegistry().mapLayerActions(layer)
                   if isinstance(a, pictures.OpenPhoto)]
        self.assertEqual([a for a in QgsGui.mapLayerActionRegistry().mapLayerActions(trees)
                          if isinstance(a, pictures.OpenPhoto)], [])
        with mock.patch.object(pictures, "open_file", opened.append):
            for _ in range(2):
                action.triggeredForFeature.emit(layer, next(layer.getFeatures()))
                wait(lambda: opened, 10, "the photo")
                self.assertEqual(Path(opened.pop()).read_bytes(), b"big " * 9)
        self.assertEqual(len(self.loads()), 1)
        with mock.patch.object(pictures.QDesktopServices, "openUrl") as go:
            for name, there in (("a.jpg", "/x/a.jpg"), ("a.pdf", "/x/a.pdf"), ("a.exe", "/x"),
                                ("a.jpg.desktop", "/x"), ("a.svg", "/x"), ("a", "/x")):
                pictures.open_file("/x/" + name)
                self.assertEqual(go.call_args[0][0].toLocalFile(), there)

    def test_photos_in_a_project_file(self):
        controller, trees, layer = self.with_photos("a.jpg")
        project, saved = QgsProject.instance(), str(HOME / "photos.qgs")
        self.assertTrue(project.write(saved))
        for _ in range(2):
            project.clear()
            self.assertTrue(project.read(saved))
            self.idle(controller)
            self.assertEqual(len(self.relations()), 1)
            layer = self.photo_layer()
            self.assertEqual(self.widget(layer, "filename"), "ExternalResource")
            self.assertFalse(project.isDirty())
        form = self.form(layer, next(layer.getFeatures()))
        wait(lambda: self.shown(form), 10, "the picture")

    def test_replace_a_photo_in_the_form(self):
        controller, trees, layer = self.with_photos("a.jpg")
        layer.startEditing()
        form = self.form(layer, next(layer.getFeatures()))
        wait(lambda: self.shown(form), 10, "the picture")
        self.pick(form, self.picture("a.jpg"))
        wait(lambda: self.picker(form).filePath() == "a_2.jpg", 5, "the new picture")
        self.assertTrue(form.save())
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.idle(controller)
        self.assertEqual([c.label for c in controller.pending(self.ds)], ["a_2.jpg (Tree 0)"])
        controller.check_in(self.ds)
        self.idle(controller)
        self.assertEqual((self.failures(), self.finished("check_in")[0].edited), ([], 1))
        (name, data), = self.server.gallery(self.gallery).files.values()
        self.assertEqual((name, data[:2]), ("a_2.jpg", b"\xff\xd8"))

    def test_photo_moved_to_another_row(self):
        controller, trees, layer = self.with_photos("a.jpg")
        self.edit(layer, self.photos[0], source_amigo_id=ids(2)[1])
        self.idle(controller)
        change, = controller.pending(self.ds)
        self.assertEqual((change.can_be_saved, change.fields[0].names[ids(2)[1]]),
                         (False, "Tree 1"))
        controller.discard(self.ds, [change.amigo_id])
        self.idle(controller)
        self.assertEqual([f["source_amigo_id"] for f in layer.getFeatures()], [ids(1)[0]])

    def test_when_and_where_a_picture_was_taken(self):
        from qgis.core import QgsExifTools, QgsPointXY
        from bridge import pictures
        self.controller(connect=False)
        file = self.picture("taken.jpg")
        self.assertEqual(pictures.describe(file), {})
        self.assertEqual(pictures.describe(__file__), {})
        details = QgsExifTools.GeoTagDetails()
        self.assertTrue(QgsExifTools.geoTagImage(file, QgsPointXY(-117.25, 32.75), details))
        self.assertTrue(QgsExifTools.tagImage(file, "Exif.Photo.DateTimeOriginal",
                                              QDateTime(2026, 12, 2, 3, 4, 5)))
        facts = pictures.describe(file)
        self.assertRegex(facts["location"],
                         r"^SRID=4326;POINT\(-117\.25\d+ 32\.7(5|49)\d+\)$")
        self.assertRegex(facts["datetime"], r"^2026-12-0[123]T\d\d:\d\d:05$")

    def test_connects_and_lists(self):
        controller = self.controller()
        self.assertEqual((controller.project_name, controller.identity_label,
                          controller.permission), ("Test project", "Project token", "ADMIN"))
        row = self.row(controller)
        self.assertEqual((row.name, row.geo, row.feature_count, row.checked_out, row.can_edit),
                         ("Trees", "point", 5, False, True))
        self.assertEqual(self.failures(), [])

        again = self.controller(connect=False)      # the next QGIS session
        self.server.requests.clear()
        self.idle(again)
        self.assertEqual((again.connection_state, self.server.requests), ("none", []))
        again.set_panel_visible(True)
        wait(lambda: again.connection_state == "ready")
        self.assertEqual(again.project_name, "Test project")
        self.idle(again)
        again.disconnect_account()
        self.assertEqual((again.connection_state, again.project_name, again.datasets()),
                         ("none", "", []))
        self.assertEqual(QgsApplication.authManager().configIds(), [])

    def test_wrong_input_and_token(self):
        controller = self.controller(connect=False)
        controller.connect_to("nonsense", "")
        self.assertEqual((controller.connection_state, len(self.failures())), ("none", 1))
        controller.connect_to("A:" + "z" * 38, self.server.link)
        wait(lambda: controller.connection_state == "error")
        self.assertEqual(self.failures()[-1][:2], (0, "Could not connect"))
        self.assertEqual((controller.project_name, controller._settings.saved()),
                         ("", ("", None)))

    def test_refused_token_can_be_replaced(self):
        controller = self.controller()
        token = self.server.token
        rights = self.server.tokens.pop(token)
        self.addCleanup(self.server.tokens.__setitem__, token, rights)
        controller._poll()
        self.idle(controller)
        self.assertEqual((controller.connection_state, controller.problem), ("error", "token"))
        self.assertEqual(controller.project_link(), "http://%s/projects/%d" % (
            self.host, self.server.project_id))
        controller.connect_to(self.server.token_for("EDIT"), controller.project_link())
        wait(lambda: controller.connection_state == "ready")
        self.idle(controller)
        self.assertEqual((controller.permission, controller.problem), ("EDIT", ""))
        QgsApplication.authManager().clearMasterPassword()
        locked = self.controller(connect=False)
        locked.set_panel_visible(True)
        wait(lambda: locked.connection_state == "error")
        self.assertEqual(locked.problem, "password")

    def test_wrong_project_is_named(self):
        for token, number in ((self.server.token, self.server.project_id + 5),
                              (self.server.user_token, 999999)):
            controller = self.controller(connect=False)
            controller.connect_to(token, "%s/projects/%d" % (self.server.url, number))
            wait(lambda: controller.connection_state == "error")
            self.assertIn("project %d. Check the project link" % number, self.failures()[-1][2])

    def test_connecting_can_be_cancelled(self):
        controller = self.controller(connect=False)
        self.server.hang_seconds = 3
        self.server.fail_next("timeout", n=9, match="/me")
        controller.connect_to(self.server.token, self.server.link)
        pump(0.3)
        self.assertEqual(controller.connection_state, "connecting")
        controller.cancel_connect()
        self.assertEqual(controller.connection_state, "none")
        self.server.clear_faults()
        self.idle(controller)
        self.assertEqual((controller.connection_state, self.failures()), ("none", []))
        controller.connect_to(self.server.token, self.server.link)
        wait(lambda: controller.connection_state == "ready")
        self.idle(controller)
        # With a saved connection, giving up a new one goes back to that.
        controller.connect_to("A:" + "z" * 38, self.server.link)
        controller.cancel_connect()
        wait(lambda: controller.connection_state == "ready")
        self.idle(controller)
        self.assertEqual((controller.project_name, controller.permission), ("Test project", "ADMIN"))

    def test_the_first_answer_must_come_soon(self):
        limits = []

        def request(this, method, url, body, headers, timeout):
            limits.append(timeout)
            raise __import__("core.errors").errors.NetworkError()

        with mock.patch("bridge.transport.QgisTransport.request", request), \
                mock.patch("core.api.BACKOFF", (0, 0)):
            controller = self.controller(connect=False)
            controller.connect_to(self.server.token, self.server.link)
            wait(lambda: controller.connection_state == "error")
        self.assertEqual(limits, [15] * 3)

    def test_session_only_without_master_password(self):
        QgsApplication.authManager().clearMasterPassword()
        controller = self.controller()
        pump(0.1)
        self.assertEqual([f[1] for f in self.failures()], ["Connected for this session only"])
        self.assertIsNone(QApplication.activeModalWidget())
        self.assertEqual(controller.connection_state, "ready")

    def test_user_token_chooses_a_project(self):
        controller = self.controller(token=self.server.user_token, link=self.server.url)
        self.assertEqual((controller.project_name, controller.identity_label),
                         ("", "Test User"))
        projects = controller.projects()
        self.assertEqual([p.name for p in projects], ["Test project", "Second project"])
        controller.select_project(self.server.project_id)
        self.assertEqual(controller.project_name, "Test project")
        wait(lambda: controller.connection_state == "ready")
        self.idle(controller)
        self.assertEqual(self.row(controller).name, "Trees")
        self.assertEqual(controller.projects(), projects)

    def logged_in(self, email="tester@example.com", password="pässword & 1+1"):
        self.server.logins.clear()
        QgsSettings().setValue("amigocloud/host", self.host)
        controller = self.controller(connect=False)
        controller.log_in(email, password)
        wait(lambda: controller.connection_state != "connecting")
        self.idle(controller)
        self.secrets += [t for pair in self.server.logins.items() for t in pair]
        return controller

    def test_log_in_and_come_back(self):
        controller = self.logged_in(" Tester@example.com ")
        self.assertEqual((controller.connection_state, controller.project_name,
                          controller.uses_token), ("ready", "", False))
        controller.select_project(self.server.project_id)
        wait(lambda: controller.connection_state == "ready")
        self.idle(controller)
        self.assertEqual((controller.identity_label, controller.permission,
                          self.row(controller).name), ("Test User", "ADMIN", "Trees"))
        refresh, = self.server.logins
        self.server.logins[refresh] = "another"     # ended early: renewed without asking
        controller._poll()
        self.idle(controller)
        self.assertEqual((controller.connection_state, self.failures()), ("ready", []))
        self.assertNotEqual(self.server.logins[refresh], "another")
        controller.unload()

        again = self.controller(connect=False)      # the next QGIS session
        self.server.requests.clear()
        again.set_panel_visible(True)
        wait(lambda: again.connection_state == "ready")
        self.idle(again)
        self.assertEqual((again.login_email, again.project_name),
                         ("Tester@example.com", "Test project"))
        self.assertFalse([r for r in self.server.requests if "oauth2" in r.path],
                         "the renewed login was stored")

        self.server.logins.clear()                  # ended on AmigoCloud
        again._poll()
        self.idle(again)
        self.assertEqual((again.connection_state, again.problem), ("error", "login"))
        again.log_in("tester@example.com", "pässword & 1+1")
        wait(lambda: again.connection_state == "ready")
        self.idle(again)
        self.assertEqual(again.project_name, "Test project", "stays in the same project")
        again.disconnect_account()
        self.idle(again)
        self.assertEqual((self.server.logins, QgsApplication.authManager().configIds(),
                          again.login_email), ({}, [], ""))

    def test_log_in_refused(self):
        self.addCleanup(setattr, self.server, "logins_allowed", True)
        controller = self.logged_in(password="wrong")
        self.assertEqual((controller.connection_state, controller.problem), ("error", "login"))
        self.assertIn("email and password", self.failures()[-1][2])
        self.assertEqual(QgsApplication.authManager().configIds(), [])
        self.server.logins_allowed = False
        self.assertEqual(self.logged_in().connection_state, "error")
        self.assertIn("Use a token instead", self.failures()[-1][2])

    def test_log_in_without_access_to_the_project_that_was_open(self):
        QgsSettings().setValue("amigocloud/project_id", "999999")
        controller = self.logged_in()
        self.assertEqual((controller.connection_state, controller.project_name), ("ready", ""))
        self.assertEqual(len(controller.projects()), 2)

    def test_check_in_with_a_login_that_must_be_renewed(self):
        controller = self.logged_in()
        controller.select_project(self.server.project_id)
        wait(lambda: controller.connection_state == "ready")
        self.idle(controller)
        controller.check_out(self.ds)
        self.idle(controller)
        self.edit(self.iface.active, ids(1)[0], name="Ceiba")
        self.idle(controller)
        for refresh in self.server.logins:
            self.server.logins[refresh] = "ended"
        controller.check_in(self.ds, None)
        self.idle(controller)
        self.assertEqual((self.finished("check_in")[0].edited, self.on_server(ids(1)[0])),
                         (1, "Ceiba"))

    def test_read_only_rights(self):
        controller, layer = self.checked_out(token=self.server.token_for("READ"))
        row = self.row(controller)
        self.assertFalse(row.can_edit)
        self.assertIn("not edit", row.read_only_reason)
        self.assertTrue(layer.readOnly())
        self.assertIn("this plugin needs edit access", self.row(
            self.controller(token=self.server.token_for("COLLECT"))).read_only_reason)
        for flag in ("read_only", "record_owner_updates_only"):
            self.server.set_info(self.ds, **{flag: True})
            other = self.controller()
            self.assertFalse(self.row(other).can_edit)
            self.server.set_info(self.ds, **{flag: False})

    # -- the whole round trip

    def test_check_out_edit_and_check_in(self):
        controller, layer = self.checked_out()
        self.assertEqual(self.finished("check_out"), [5])
        self.assertEqual((layer.name(), layer.featureCount(), layer.readOnly()),
                         ("Trees", 5, False))
        self.assertTrue(self.iface.canvas.extent().intersects(layer.extent()))
        one, two, three = ids(3)

        self.edit(layer, one, name="Ñandú")
        wait(lambda: self.row(controller).pending.edited == 1)
        layer.startEditing()
        feature = QgsFeature(layer.fields())
        feature.setAttribute("name", "New")
        feature.setAttribute("lanes", 1)
        feature.setGeometry(QgsGeometry.fromWkt("POINT(3 4)"))
        self.assertTrue(layer.addFeature(feature))
        layer.deleteFeature(next(layer.getFeatures("amigo_id = '%s'" % two)).id())
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.idle(controller)
        pending = self.row(controller).pending
        self.assertEqual((pending.added, pending.edited, pending.deleted), (1, 1, 1))
        node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
        self.assertIn("3 changes", self.iface.tree.indicators(node)[0].toolTip())
        changes = {c.op: c for c in controller.pending(self.ds)}
        self.assertEqual([(f.column, f.before, f.after, f.label) for f in changes["U"].fields],
                         [("name", "Tree 0", "Ñandú", "Tree name")])
        controller.zoom_to(self.ds, changes["I"].amigo_id)
        self.assertTrue(self.iface.canvas.extent().contains(3, 4))

        layer.startEditing()        # edit mode without changes comes back afterwards
        controller.check_in(self.ds, None)
        self.assertTrue(self.row(controller).busy)
        self.assertTrue(layer.readOnly())
        self.assertFalse(layer.isEditable())
        self.idle(controller)
        self.assertEqual(self.failures(), [], self.logged)
        result = self.finished("check_in")[0]
        self.assertEqual((result.added, result.edited, result.deleted), (1, 1, 1))
        self.assertTrue(layer.isEditable())
        layer.rollBack()
        self.assertEqual(self.row(controller).pending.total, 0)
        self.assertEqual(self.iface.tree.indicators(node), [])
        self.assertEqual((self.on_server(one), self.on_server(two), self.on_server(three)),
                         ("Ñandú", None, "Tree 2"))
        self.assertEqual(self.server.sql("SELECT count(*) AS n FROM " + self.table)[0]["n"], 5)
        self.assertEqual(self.failures(), [])

    def test_edits_that_bypass_the_edit_session_are_counted(self):
        controller, layer = self.checked_out()
        feature = next(layer.getFeatures())
        layer.dataProvider().changeAttributeValues(
            {feature.id(): {layer.fields().indexOf("name"): "Script"}})
        controller._poll()
        self.idle(controller)
        self.assertEqual(self.row(controller).pending.edited, 1)
        layer.startEditing()
        self.assertTrue(layer.addAttribute(new_field("mine", QVariant.String, "TEXT")))
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.idle(controller)
        self.assertEqual(self.row(controller).local_columns, ["mine"])
        controller.keep_column_local(self.ds, "mine")
        self.assertEqual(self.row(controller).local_columns, [])
        controller.discard(self.ds, None)
        self.idle(controller)
        self.assertEqual(self.row(controller).pending.total, 0)
        self.assertEqual({f["name"] for f in layer.getFeatures()},
                         {"Tree %d" % n for n in range(5)})

    def test_unsaved_edits_are_never_touched(self):
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], commit=False, name="Unsaved")
        self.assertTrue(controller.needs_save(self.ds))
        for action in (controller.check_in, controller.discard):
            action(self.ds, None)
        controller.get_updates(self.ds)
        self.assertEqual(len(self.failures()), 3)
        self.assertIn("unsaved edits", self.failures()[0][2])
        self.assertTrue(layer.isEditable() and layer.isModified())
        self.assertEqual(controller.save_edits(self.ds), (True, ""))
        self.assertTrue(layer.isEditable())
        self.assertFalse(controller.needs_save(self.ds))
        self.idle(controller)
        self.assertEqual(self.row(controller).pending.edited, 1)

    def test_updates_are_flagged_then_applied_on_request(self):
        controller, layer = self.checked_out()
        one, two = ids(2)
        self.server.sql("UPDATE %s SET name='Theirs' WHERE amigo_id='%s'" % (self.table, one))
        self.server.sql("DELETE FROM %s WHERE amigo_id='%s'" % (self.table, two))
        self.server.settle()
        controller._poll()
        self.idle(controller)
        self.assertEqual(self.row(controller).remote, (0, 1, 1))
        self.assertEqual(next(layer.getFeatures("amigo_id='%s'" % one))["name"], "Tree 0")
        self.server.requests.clear()
        controller._poll()
        self.idle(controller)
        self.assertEqual(len(self.server.requests), 1)      # nothing moved: only the list
        controller.get_updates(self.ds)
        self.idle(controller)
        self.assertEqual(next(layer.getFeatures("amigo_id='%s'" % one))["name"], "Theirs")
        self.assertEqual(layer.featureCount(), 4)
        self.assertEqual(self.row(controller).remote, (0, 0, 0))

    def test_conflict_is_resolved(self):
        controller, layer = self.checked_out()
        one = ids(1)[0]
        self.edit(layer, one, name="Mine", state="M", safe=False)
        self.idle(controller)
        names = {f.column: f.names for f in controller.pending(self.ds)[0].fields}
        self.assertEqual(names, {"name": {}, "state": {"B": "Good", "M": "Bad"},
                                 "safe": {1: "Yes", 0: "No"}})
        self.server.sql("UPDATE %s SET name='Theirs', state=NULL WHERE amigo_id='%s'"
                        % (self.table, one))
        controller.check_in(self.ds, None)
        self.idle(controller)
        self.assertEqual(self.finished("check_in")[0].conflicts, [one])
        self.assertEqual(self.row(controller).pending.conflicts, 1)
        conflict = controller.conflicts(self.ds)[0]
        self.assertEqual([(f.label or f.column, f.base, f.mine, f.theirs, f.names)
                          for f in conflict.fields],
                         [("Tree name", "Tree 0", "Mine", "Theirs", {}),
                          ("state", "B", "M", None, {"B": "Good", "M": "Bad"})])
        controller.resolve(self.ds, one, {"name": "mine", "state": "mine"})
        self.idle(controller)
        self.assertEqual(self.row(controller).pending.conflicts, 0)
        controller.check_in(self.ds, [one])
        self.idle(controller)
        self.assertEqual(self.on_server(one), "Mine")

    def test_columns_changed_on_the_server(self):
        controller, layer = self.checked_out()
        one = ids(1)[0]
        layer.renderer().setSymbol(QgsMarkerSymbol.createSimple({"color": "#00ff00"}))
        self.edit(layer, one, name="Mine", height=99.5)
        self.idle(controller)
        self.server.add_column(self.ds, "notes", type="string", alias="Notes")
        self.server.drop_column(self.ds, "height")
        self.server.sql("UPDATE %s SET notes='hello'" % self.table)
        self.server.settle()
        controller._poll()
        self.idle(controller)
        self.assertTrue(self.row(controller).schema_changed)
        controller.check_in(self.ds, None)
        self.idle(controller)
        self.assertIn("columns", self.failures()[0][2])
        self.assertTrue(self.row(controller).schema_changed)
        self.assertEqual(self.on_server(one), "Tree 0")

        layer.startEditing()
        controller.get_updates(self.ds)
        self.idle(controller)
        self.assertEqual(len(self.failures()), 1)
        names = [f.name() for f in layer.fields()]
        self.assertIn("notes", names)
        self.assertNotIn("height", names)
        self.assertTrue(layer.isEditable())
        self.assertEqual({f["notes"] for f in layer.getFeatures()}, {"hello"})
        self.assertEqual(layer.attributeAlias(names.index("notes")), "Notes")
        self.assertEqual(layer.renderer().symbol().color().name(), "#00ff00")
        self.assertFalse(self.row(controller).schema_changed)
        self.assertEqual((self.row(controller).pending.edited,
                          self.row(controller).pending.orphans), (1, 1))
        self.edit(layer, one, notes="mine too")
        self.idle(controller)
        controller.check_in(self.ds, None)
        self.idle(controller)
        self.assertEqual((self.on_server(one), self.on_server(one, "notes")),
                         ("Mine", "mine too"))

    def test_local_column_is_added_to_the_server(self):
        controller, layer = self.checked_out()
        layer.startEditing()
        self.assertTrue(layer.addAttribute(new_field("Remark", QVariant.String, "TEXT")))
        self.assertTrue(layer.commitChanges(), layer.commitErrors())
        self.edit(layer, ids(1)[0], Remark="tall")
        self.idle(controller)
        controller.push_column(self.ds, "Remark")
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertEqual(self.row(controller).local_columns, [])
        self.assertEqual(self.row(controller).pending.edited, 1)
        self.assertIn("remark", [f.name() for f in layer.fields()])
        controller.check_in(self.ds, None)
        self.idle(controller)
        self.assertEqual(self.on_server(ids(1)[0], "remark"), "tall")

    def test_only_the_area_in_the_map(self):
        controller = self.controller()
        self.iface.canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        self.iface.canvas.setExtent(QgsRectangle(-1000, 50000, 170000, 170000))   # x 0 to 1.5
        shown = self.iface.canvas.extent()
        controller.check_out(self.ds, extent_only=True)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertTrue(self.row(controller).area_only)
        inside = {"Tree %d" % n for n in range(5)
                  if shown.xMinimum() <= n * 111319.49 <= shown.xMaximum()}
        self.assertTrue(0 < len(inside) < 5)
        self.assertEqual({f["name"] for f in self.iface.active.getFeatures()}, inside)

    def several(self, count):
        more = [self.server.create_dataset("Survey %d" % n, [{"name": "name", "type": "string"}],
                                           [{"amigo_id": ids(1)[0], "name": "One"}])
                for n in range(count)]
        for ds in more:
            self.addCleanup(self.server.delete_dataset, ds)
        return more

    def test_several_at_once(self):
        more = self.several(6)
        controller = self.controller()
        results, together = [], []
        controller.severalFinished.connect(results.append)
        controller.datasetChanged.connect(lambda ds: together.append(len(controller._operations)))
        controller.check_out_several([self.ds] + more + [self.ds, 987654])
        self.assertEqual(self.row(controller, more[-1]).busy, "Waiting")
        controller.cancel(more[-1])
        self.assertIsNone(self.row(controller, more[-1]).busy)
        controller.check_out_several(more[-2:])     # one is waiting already, one comes again
        wait(lambda: results, what="all of them")
        self.idle(controller)
        result, = results
        self.assertEqual((sorted(result.done), result.stopped, result.failed),
                         (sorted([self.ds] + more), [more[-1]], []))
        self.assertEqual(max(together), 3)
        self.assertEqual(len(QgsProject.instance().mapLayers()), 7)
        self.assertEqual(self.iface.active.name(), "Trees", "the first one")
        self.assertEqual([e for e in self.events if e[0] in ("operationFinished", "failed")], [])
        self.assertIsNone(controller._several)

    def test_several_with_trouble(self):
        from core import errors, sync
        more = self.several(5)
        controller = self.controller()
        results = []
        controller.severalFinished.connect(results.append)
        real = sync.check_out

        def check_out(client, info, path, **options):
            if info.id == more[1]:
                raise errors.ServerError("Odd dataset")
            if info.id == more[3]:
                time.sleep(0.5)
                raise errors.NetworkError()
            if info.id == more[2]:
                time.sleep(1)
            return real(client, info, path, **options)
        with mock.patch("bridge.controller.TOGETHER", 2), \
                mock.patch.object(sync, "check_out", check_out):
            controller.check_out_several(more)
            wait(lambda: results, what="all of them")
        self.idle(controller)
        result, = results
        self.assertEqual((sorted(result.done), result.failed), ([more[0], more[2]],
                                                                [more[1], more[3]]))
        self.assertEqual(result.stopped, [more[4]])
        self.assertIn("Could not reach", result.problem)
        self.assertEqual(self.row(controller, more[1]).error, "Odd dataset")
        self.assertEqual(self.failures(), [])

    def test_several_in_the_area_of_the_map(self):
        table, = self.several(1)
        controller = self.controller()
        results = []
        controller.severalFinished.connect(results.append)
        self.iface.canvas.setExtent(QgsRectangle(50, 50, 51, 51))
        controller.check_out_several([self.ds, table], extent_only=True)
        wait(lambda: results)
        self.idle(controller)
        self.assertEqual((sorted(results[0].done), results[0].empty),
                         (sorted([self.ds, table]), [self.ds]))
        self.assertFalse(self.row(controller, table).area_only)

    # -- trouble

    def test_offline(self):
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], name="Mine")
        self.idle(controller)
        controller.unload()
        with mock.patch("bridge.transport.QgisTransport.request",
                        side_effect=__import__("core.errors").errors.NetworkError()), \
                mock.patch("core.api.BACKOFF", (0, 0)):
            offline = self.controller(connect=False)
            self.events.clear()
            offline.set_panel_visible(True)
            wait(lambda: offline.connection_state == "error")
            self.idle(offline)
            row = self.row(offline)
            self.assertEqual((offline.project_name, row.name, row.checked_out,
                              row.pending.edited, row.can_edit),
                             ("Test project", "Trees", True, 1, True))
            offline.check_in(self.ds, None)
            self.idle(offline)
            self.assertEqual(self.row(offline).pending.edited, 1)
            self.assertIn("Could not reach", self.row(offline).error)
        self.assertEqual((offline.permission, offline.problem), ("", "offline"))
        offline._poll()         # the automatic check, not "Try again"
        self.idle(offline)
        row = self.row(offline)
        self.assertEqual((offline.connection_state, offline.permission, offline.identity_label),
                         ("ready", "ADMIN", "Project token"))
        # The old error went away, so the card shows the changes again.
        self.assertEqual((row.error, row.pending.edited), ("", 1))

    def test_lost_connection_shows_once_and_recovers(self):
        controller = self.controller()
        with mock.patch("core.api.Client.datasets",
                        side_effect=__import__("core.errors").errors.NetworkError()):
            for _ in range(3):
                controller._poll()
                self.idle(controller)
        self.assertEqual(controller.connection_state, "error")
        self.assertEqual(len(self.failures()), 1)
        self.assertEqual(self.row(controller).name, "Trees")
        controller._poll()
        self.idle(controller)
        self.assertEqual(controller.connection_state, "ready")

    def test_cancelled_check_out_continues_later(self):
        controller = self.controller()
        self.server.fail_next("timeout", match="SELECT .*amigo_id")
        controller.check_out(self.ds)
        pump(0.3)
        begun = time.monotonic()
        controller.cancel(self.ds)
        self.idle(controller)
        self.assertLess(time.monotonic() - begun, 2)
        self.assertEqual(self.finished("check_out"), [None])
        self.assertFalse(self.row(controller).checked_out)
        self.assertEqual((self.failures(), self.row(controller).busy), ([], None))
        controller.check_out(self.ds)
        self.idle(controller)
        self.assertTrue(self.row(controller).checked_out)

    def test_cancelled_check_in_says_that_it_is_stopping(self):
        controller, layer = self.checked_out()
        for amigo_id in ids(3):
            self.edit(layer, amigo_id, name="Mine")
        self.idle(controller)
        self.server.hang_seconds = 1
        self.server.fail_next("timeout", match="UPDATE")
        self.server.requests.clear()
        told = []
        controller.progress.connect(lambda ds, percent, text: told.append(text))
        with mock.patch("core.sync.BATCH_ROWS", 1):
            controller.check_in(self.ds, None)
            self.assertTrue(self.row(controller).can_cancel)
            wait(lambda: any("UPDATE" in r.text for r in self.server.requests), what="the write")
            controller.cancel(self.ds)
            row = self.row(controller)
            self.assertTrue(row.stopping)
            self.assertIn("Stopping. Waiting for AmigoCloud", row.busy)
            self.assertEqual(told[-1], row.busy)
            self.idle(controller)
        self.assertEqual(self.finished("check_in"), [mock.ANY])
        result = self.finished("check_in")[0]
        self.assertTrue(result.stopped)
        self.assertEqual((len(result.unknown), len(result.not_sent)), (1, 2))
        controller.check_in(self.ds, None)
        self.idle(controller)
        result = self.finished("check_in")[1]
        self.assertEqual((result.edited, len(result.already_there)), (2, 1))

    def test_operations_that_cannot_be_stopped(self):
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], name="Mine")
        self.idle(controller)
        controller.discard(self.ds, None)
        self.assertFalse(self.row(controller).can_cancel)
        controller.cancel(self.ds)
        self.assertFalse(self.row(controller).stopping)
        self.idle(controller)
        self.assertEqual(self.row(controller).pending.total, 0)

    def test_file_that_cannot_be_read_is_not_a_file_without_changes(self):
        from core.errors import AmigoError
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], name="Mine")
        self.idle(controller)
        other = sqlite3.connect(self.path)
        self.addCleanup(other.close)
        other.execute("BEGIN EXCLUSIVE")
        begun = time.monotonic()
        for question in (controller.pending, controller.conflicts):
            with self.assertRaises(AmigoError):
                question(self.ds)
        self.assertLess(time.monotonic() - begun, 1.5)
        other.rollback()
        self.assertEqual(len(controller.pending(self.ds)), 1)

    def test_copy_removed_by_another_window(self):
        controller, layer = self.checked_out()
        layer.startEditing()
        fid = next(layer.getFeatures()).id()
        for name in Path(self.path).parent.glob(Path(self.path).name + "*"):
            name.unlink()
        layer.changeAttributeValue(fid, layer.fields().indexOf("name"), "Mine")
        layer.commitChanges()
        self.idle(controller)
        self.assertIn("could not be kept", self.row(controller).error)
        controller._poll()
        self.idle(controller)
        self.assertIn("could not be kept", self.row(controller).error)
        self.assertTrue(layer.readOnly())
        controller.refresh()
        self.idle(controller)
        self.assertFalse(self.row(controller).checked_out)

    def test_time_of_the_last_real_comparison(self):
        """A dataset without history is compared less often. The time says when."""
        controller, layer = self.checked_out()
        first = self.row(controller).checked_at
        self.assertIsNotNone(first)
        controller._poll()
        self.idle(controller)
        second = self.row(controller).checked_at
        self.assertGreater(second, first)
        controller._poll()          # nothing moved, and the history says so
        self.idle(controller)
        self.assertGreater(self.row(controller).checked_at, second)
        self.server.no_states(self.ds)
        controller._poll()
        self.idle(controller)
        compared, asked = self.row(controller).checked_at, controller.checked_at
        controller._poll()
        self.idle(controller)
        self.assertEqual(self.row(controller).checked_at, compared)
        self.assertGreater(controller.checked_at, asked)

    def test_one_operation_at_a_time(self):
        controller, layer = self.checked_out()
        controller.get_updates(self.ds)
        controller.discard(self.ds, None)
        self.assertEqual(len(self.failures()), 1)
        self.idle(controller)
        self.assertEqual(len(self.finished("get_updates")), 1)

    def test_unload_while_tasks_run(self):
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], name="Mine")
        self.idle(controller)
        self.server.fail_next("timeout", match="UPDATE")
        self.server.requests.clear()
        controller.check_in(self.ds, None)
        wait(lambda: any("UPDATE" in r.text for r in self.server.requests), what="the write")
        controller._poll()
        controller.refresh()
        controller.unload()
        self.events.clear()
        self.assertFalse(layer.readOnly())
        wait(lambda: not controller._jobs, what="tasks to end")
        pump(0.2)
        self.assertEqual(self.events, [])
        # The write arrived although nobody heard the answer: no loss, no repeat.
        again = self.controller()
        self.assertEqual(self.row(again).pending.total, 1)
        again.get_updates(self.ds)
        self.idle(again)
        self.assertEqual(self.row(again).pending.total, 0, self.events)
        self.assertEqual(self.on_server(ids(1)[0]), "Mine")

    def test_unload_before_anything_was_sent(self):
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], name="Mine")
        self.idle(controller)
        controller.check_in(self.ds, None)
        controller.unload()
        wait(lambda: not controller._jobs, what="tasks to end")
        again = self.controller()
        again.check_in(self.ds, None)
        self.idle(again)
        self.assertEqual(self.on_server(ids(1)[0]), "Mine")
        self.assertEqual(self.row(again).pending.total, 0)

    def test_pictures_and_threads(self):
        from qgis.PyQt.QtCore import QBuffer, QByteArray, QThread
        from qgis.PyQt.QtGui import QImage
        data = QByteArray()
        buffer = QBuffer(data)
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(0)
        image.save(buffer, "PNG")
        places = []
        with mock.patch("core.api.Client.image", lambda client, url: bytes(data)):
            controller = self.controller(connect=False)
            for name in ("progress", "datasetChanged", "datasetsChanged", "operationFinished"):
                getattr(controller, name).connect(
                    lambda *args: places.append(QThread.currentThread() is APP.thread()))
            controller.connect_to(self.server.token, self.server.link)
            wait(lambda: controller.connection_state == "ready")
            self.idle(controller)
        self.assertEqual(self.row(controller).thumbnail.width(), 8)
        told = []
        controller.progress.connect(lambda ds, percent, text: told.append((percent, text)))
        controller.check_out(self.ds)
        self.idle(controller)
        self.assertTrue(any(text for _, text in told))
        self.assertTrue(places and all(places))

    def test_disconnecting_during_an_operation_frees_the_layer(self):
        controller, layer = self.checked_out()
        self.server.fail_next("timeout", match="datasets/%d" % self.ds)
        for begun in (True, False):
            if not begun:
                controller = self.controller()
            self.server.requests.clear()
            controller.get_updates(self.ds)
            self.assertTrue(layer.readOnly())
            if begun:
                wait(lambda: self.server.requests, what="the job to begin")
            controller.disconnect_account()
            self.assertEqual(layer.readOnly(), bool(controller._writing))
            wait(lambda: not controller._writing)
            pump(0.05)
            self.assertFalse(layer.readOnly())
            self.assertEqual(self.finished("get_updates"), [])

    def test_reconnecting_during_a_check_in_keeps_the_layer_locked(self):
        controller, layer = self.checked_out()
        one = ids(1)[0]
        self.edit(layer, one, name="Mine")
        self.idle(controller)
        self.server.fail_next("timeout", match="UPDATE")
        self.server.requests.clear()
        controller.check_in(self.ds, None)
        wait(lambda: any("UPDATE" in r.text for r in self.server.requests), what="the write")
        controller.disconnect_account()
        controller.connect_to(self.server.token, self.server.link)
        wait(lambda: controller.connection_state == "ready" and self.ds in controller._local)
        self.assertTrue(controller._writing)
        self.assertTrue(layer.readOnly())
        self.idle(controller)
        self.assertFalse(layer.readOnly())
        controller.get_updates(self.ds)
        self.idle(controller)
        self.assertEqual((self.row(controller).pending.total, self.on_server(one)), (0, "Mine"))

    def test_background_reads_keep_away_while_qgis_changes_edit_mode(self):
        """Otherwise a save can be lost; see the description of store.Checkout."""
        from core import store
        controller, layer = self.checked_out()
        reading, go_on, events = threading.Event(), threading.Event(), []

        def read():
            with store.Checkout.open(self.path):
                reading.set()
                go_on.wait(5)
                events.append("read")

        for change in (layer.startEditing, lambda: layer.commitChanges(False), layer.commitChanges,
                       lambda: layer.startEditing() and layer.rollBack()):
            events.clear(), reading.clear(), go_on.clear()
            first = threading.Thread(target=read)
            first.start()
            reading.wait(5)
            threading.Timer(0.2, go_on.set).start()
            self.assertTrue(change())               # waits for the read to end
            events.append("changed")
            second = threading.Thread(target=read)
            second.start()
            time.sleep(0.05)
            self.assertEqual(events, ["read", "changed"])   # the next one waits for QGIS
            pump(0.05)
            second.join(5)
            self.assertEqual(events, ["read", "changed", "read"])
            first.join(5)
        self.assertEqual((store._reserved, store._open_files), ({}, {}))

    # -- QGIS projects

    def test_project_file_finds_its_copies_again(self):
        from bridge import layers
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], name="Mine")
        self.idle(controller)
        layer.renderer().setSymbol(QgsMarkerSymbol.createSimple({"color": "#00ff00"}))
        project = QgsProject.instance()
        saved = str(HOME / "test.qgs")
        self.assertTrue(project.write(saved))
        project.clear()
        self.assertEqual(controller._watched, {})

        self.assertTrue(project.read(saved))        # still there: the badge comes back
        self.idle(controller)
        layer = layers.find(self.host, self.server.project_id, self.ds)[0]
        node = project.layerTreeRoot().findLayer(layer.id())
        self.assertEqual(len(self.iface.tree.indicators(node)), 1)
        self.assertEqual(layer.renderer().symbol().color().name(), "#00ff00")

        project.clear()
        moved = self.path + ".away"
        os.rename(self.path, moved)
        self.assertTrue(project.read(saved))
        self.idle(controller)
        self.assertIn(("layersMissing", ["Trees"]), self.events)
        controller.refresh()
        self.idle(controller)
        broken = layers.find(self.host, self.server.project_id, self.ds)[0]
        self.assertFalse(broken.isValid())
        self.assertFalse(self.row(controller).checked_out)
        controller.check_out(self.ds)               # repairs the layer in place
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertTrue(broken.isValid())
        self.assertEqual(layers.find(self.host, self.server.project_id, self.ds), [broken])
        self.assertEqual(broken.renderer().symbol().color().name(), "#00ff00")
        self.assertEqual(broken.featureCount(), 5)
        self.assertFalse(broken.readOnly())

    def test_project_file_from_another_profile(self):
        """QGIS 4 starts with a copy of the QGIS 3 profile. Project files still name the
        file of QGIS 3, and what is edited there would never be seen here."""
        controller, layer = self.checked_out()
        layer.renderer().setSymbol(QgsMarkerSymbol.createSimple({"color": "#00ff00"}))
        old = HOME / "QGIS3" / Path(*Path(self.path).parts[-4:])
        old.parent.mkdir(parents=True)
        shutil.copy(self.path, old)
        layer.setDataSource(str(old) + "|layername=data", layer.name(), "ogr")
        self.assertTrue(layer.isValid())
        project, saved = QgsProject.instance(), str(HOME / "from3.qgs")
        self.assertTrue(project.write(saved))
        project.clear()

        self.assertTrue(project.read(saved))
        self.idle(controller)
        layer, = project.mapLayers().values()
        self.assertEqual(os.path.realpath(layer.source().split("|")[0]),
                         os.path.realpath(self.path))
        self.assertEqual(layer.renderer().symbol().color().name(), "#00ff00")
        self.edit(layer, ids(1)[0], name="Mine")
        self.idle(controller)
        self.assertEqual(self.row(controller).pending.edited, 1)

        project.clear()                 # not checked out here: offer it, then use it
        controller.discard(self.ds)
        self.idle(controller)
        controller.remove_checkout(self.ds)
        self.idle(controller)
        self.assertTrue(project.read(saved))
        self.idle(controller)
        self.assertIn(("layersMissing", ["Trees"]), self.events)
        controller.check_out(self.ds)
        self.idle(controller)
        layer, = project.mapLayers().values()
        self.assertEqual(os.path.realpath(layer.source().split("|")[0]),
                         os.path.realpath(self.path))
        self.assertTrue(old.exists())

    def test_badges_leave_before_their_place_in_the_tree(self):
        """QGIS keeps badges by the address of the tree node. One that is still listed
        when the node is deleted crashes QGIS when the address is used again."""
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], name="Mine")
        self.idle(controller)
        tree, root = self.iface.tree, QgsProject.instance().layerTreeRoot()
        left = []

        def going(parent, first, last):
            for child in parent.children()[first:last + 1]:
                nodes = [child] if QgsLayerTree.isLayer(child) else child.findLayers()
                left.extend(len(tree.indicators(node)) for node in nodes)
        root.willRemoveChildren.connect(going)
        self.addCleanup(root.willRemoveChildren.disconnect, going)

        node = root.findLayer(layer.id())           # moved, like dragging it in the list
        self.assertEqual(len(tree.indicators(node)), 1)
        root.insertChildNode(0, node.clone())
        node.parent().removeChildNode(node)
        self.assertEqual(left, [0])
        pump(0.05)
        node = root.findLayer(layer.id())
        self.assertEqual(len(tree.indicators(node)), 1, "the badge follows")

        group = root.insertGroup(0, "Mine")         # then a group with the layer goes
        group.insertChildNode(0, node.clone())
        root.removeChildNode(node)
        pump(0.05)
        self.assertEqual(len(tree.indicators(root.findLayer(layer.id()))), 1)
        del node, group
        QgsProject.instance().clear()
        self.assertEqual(set(left), {0})
        self.assertEqual(controller._badges._shown, {})
        pump(0.05)
        self.assertEqual(controller._badges._shown, {})

    def test_remove_the_copy(self):
        controller, layer = self.checked_out()
        self.edit(layer, ids(1)[0], commit=False, name="Mine")
        controller.remove_checkout(self.ds)
        self.idle(controller)
        self.assertEqual(self.failures(), [])
        self.assertFalse(self.row(controller).checked_out)
        self.assertEqual(QgsProject.instance().mapLayers(), {})
        self.assertEqual(list(Path(self.path).parent.glob("d%d*" % self.ds)), [])
        controller.check_out(self.ds)
        self.idle(controller)
        self.assertTrue(self.row(controller).checked_out)


# -- the plugin as QGIS installs it ---------------------------------------------

SESSION = """
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import tests.test_bridge as t
t.setUpModule()
crashes = []
sys.excepthook = lambda *exc: (crashes.append(exc), sys.__excepthook__(*exc))
logged = []
t.QgsApplication.messageLog().messageReceived[str, str, t.Qgis.MessageLevel].connect(
    lambda *message: logged.append(message[:2]))
t.QgsApplication.authManager().setMasterPassword("test", True)

import importlib
amigocloud = importlib.import_module("qgis-amigocloud-plugin")     # like QGIS does
iface = t.FakeIface()
iface.window.show()
for link, token in ((sys.argv[3], sys.argv[4]), ("", "")):      # twice, like a plugin reload
    plugin = amigocloud.classFactory(iface)
    plugin.initGui()
    dock, controller = plugin.dock, plugin.controller
    t.pump(0.2)
    assert dock.isHidden() and not controller._started and not controller._jobs
    assert len(iface.menu) == 1 and iface.window.findChildren(t.QToolBar)
    plugin.action.trigger()
    t.wait(lambda: controller._started and controller.connection_state != "connecting")
    assert not dock.isHidden()
    if link:
        assert controller.connection_state == "none"
        controller.connect_to(token, link)
        t.wait(lambda: controller.connection_state in ("ready", "error"))
        if "127.0.0.1:1/" not in link:
            assert controller.connection_state == "ready"
            ds = controller.datasets()[0].id
            controller.check_out(ds)
            t.wait(lambda: iface.active is not None and not controller._jobs)
            assert iface.active.featureCount() == 5
            plugin._offer_checkout(["Trees"])
            assert iface.bar.currentItem() is not None
            iface.bar.clearWidgets()
    controller.refresh()        # leave something running
    plugin.unload()
    t.wait(lambda: not controller._jobs)
    del dock, controller
    t.pump(0.3)
    assert not iface.menu and not iface.docks
    assert not iface.window.findChildren(t.QToolBar)
t.QgsProject.instance().clear()
assert "core" not in sys.modules and "bridge" not in sys.modules
assert not crashes, crashes
assert not token or token[2:] not in repr(logged), logged
print("SESSION OK")
sys.stdout.flush()
os._exit(0)
"""


class PackageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(dir=str(HOME))
        cls.addClassCleanup(cls.folder.cleanup)
        cls.zip = Path(cls.folder.name) / "amigocloud.zip"
        subprocess.run([sys.executable, str(ROOT / "scripts" / "package.py"), str(cls.zip)],
                       check=True, stdout=subprocess.DEVNULL)
        cls.plugins = Path(cls.folder.name) / "plugins"
        with zipfile.ZipFile(cls.zip) as archive:
            cls.names = archive.namelist()
            archive.extractall(cls.plugins)

    def test_contents(self):
        self.assertTrue(all(name.startswith("qgis-amigocloud-plugin/") for name in self.names))
        inside = {name.split("/")[1] for name in self.names}
        self.assertEqual(inside, {"__init__.py", "plugin.py", "metadata.txt", "icon.png",
                                  "LICENSE", "README.md", "bridge", "core", "gui"})
        self.assertFalse([n for n in self.names if "test" in n or "__pycache__" in n])
        self.assertIn("qgis-amigocloud-plugin/core/sync.py", self.names)
        self.assertTrue([n for n in self.names if n.endswith(".svg")])

    def test_metadata(self):
        import configparser
        metadata = configparser.ConfigParser()
        metadata.read(self.plugins / "qgis-amigocloud-plugin" / "metadata.txt", encoding="utf-8")
        general = dict(metadata["general"])
        self.assertEqual((general["version"], general["qgisminimumversion"],
                          general["qgismaximumversion"], general["experimental"]),
                         ("2.2.1", "3.40", "4.99", "False"))
        # plugins.qgis.org compares versions as text, and shows the changelog.
        versions = re.findall(r"(?m)^([0-9][0-9.]*)$", general["changelog"])
        self.assertEqual(versions[0], general["version"])
        self.assertEqual(versions, sorted(versions, reverse=True))
        self.assertGreater(general["version"], "0.18")
        self.assertTrue(all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in versions), versions)
        for key in ("name", "description", "about", "author", "email", "repository", "tracker"):
            self.assertTrue(general[key])
        self.assertTrue((self.plugins / "qgis-amigocloud-plugin" / general["icon"]).exists())

    def session(self, link, token):
        # Its own process: here "core" is already loaded under another name.
        done = subprocess.run(
            [sys.executable, "-X", "faulthandler", "-c", SESSION, str(self.plugins), str(ROOT),
             link, token], capture_output=True, text=True, timeout=120, cwd=str(HOME))
        self.assertIn("SESSION OK", done.stdout, done.stdout + done.stderr)

    def test_installed_plugin_without_a_server(self):
        self.session("http://127.0.0.1:1/projects/7", TOKEN)

    def test_installed_plugin_with_a_server(self):
        from tests.server import TestServer
        with TestServer(state_delay=0.1) as server:
            server.create_dataset("Trees", [dict(c) for c in COLUMNS], ControllerTest.rows(5))
            self.session(server.link, server.token)


if __name__ == "__main__":
    unittest.main()
