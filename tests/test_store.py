"""The checkout file: valid GeoPackage, and every way QGIS can edit it."""
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
import warnings
from types import SimpleNamespace

from core import geometry, store
from core.errors import AmigoError, CheckoutBusy
from core.schema import Schema, to_literal
from core.store import Checkout

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from qgis.core import (NULL, Qgis, QgsApplication, QgsFeature, QgsField, QgsGeometry,
                           QgsProject, QgsVectorLayer, QgsWkbTypes)
    from qgis.PyQt.QtCore import QDate, QDateTime, Qt, QTime, QVariant
except ImportError:
    QgsApplication = None

COLUMNS = [
    {"name": "amigo_id", "type": "string", "max_length": 32, "editable": False},
    {"name": "name", "type": "string", "max_length": 50},
    {"name": "qty", "type": "integer"},
    {"name": "big", "type": "bigint"},
    {"name": "x", "type": "float"},
    {"name": "ok", "type": "boolean"},
    {"name": "day", "type": "date"},
    {"name": "at", "type": "time"},
    {"name": "seen", "type": "datetime"},
    {"name": "tags", "type": "integer_array"},
    {"name": 'op "x" ON y', "type": "string"},      # a hostile name
    {"name": "geom", "type": "geometry", "geometry_type": "POINT"},
]


def key(number):
    return "%032x" % number


def point(x, y, srid=4326):
    return struct.pack("<BIIdd", 1, 0x20000001, srid, x, y).hex().upper()


def row(number, **values):
    out = {"amigo_id": key(number), "_v": str(number), "name": "ñ%d" % number, "qty": number,
           "big": 2 ** 40 + number, "x": number / 10, "ok": True, "day": "2020-01-02",
           "at": "01:02:03", "seen": "2020-01-02 03:04:05.123456+00:00", "tags": [1, 2],
           'op "x" ON y': "it's", "geom": point(number, number)}
    out.update(values)
    return out


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = os.path.join(self.folder, "a b#1", "d7.gpkg")
        self.checkout = self.build(self.path)

    def build(self, path, columns=COLUMNS, rows=None, srid=4326):
        schema = Schema.from_api(columns, "geom")
        info = SimpleNamespace(id=7, name="Árboles 'x'", display_field="name")
        checkout = Checkout.create(path, info, schema, srid=srid)
        self.addCleanup(checkout.close)
        checkout.apply_remote([row(n) for n in range(1, 11)] if rows is None else rows)
        checkout.finish_fill()
        checkout.finish_sync()
        return checkout

    def sql(self, query, *args):
        conn = sqlite3.connect(self.path)
        geometry.register_sqlite_functions(conn)
        out = conn.execute(query, args).fetchall()
        conn.commit()
        conn.close()
        return out

    def ops(self):
        return {c.amigo_id: c.op for c in self.checkout.pending()}


class FileTest(StoreCase):
    def test_created_whole_or_not_at_all(self):
        with self.assertRaisesRegex(AmigoError, "already"):
            self.build(self.path)
        self.assertEqual(self.checkout.feature_count(), 10)
        path = os.path.join(self.folder, "x.gpkg")
        twice = COLUMNS + [{"name": "NAME", "type": "string"}]
        with self.assertRaisesRegex(AmigoError, "upper and lower case"):
            self.build(path, twice)
        self.assertEqual([f for f in os.listdir(self.folder) if f.startswith("x")], [])

    def test_open_refuses_other_files(self):
        with self.assertRaises(AmigoError):
            Checkout.open(os.path.join(self.folder, "missing.gpkg"))
        self.assertFalse(os.path.exists(os.path.join(self.folder, "missing.gpkg")))
        for content in (b"", b"this is not a database at all, really" * 40):
            path = os.path.join(self.folder, "other.gpkg")
            with open(path, "wb") as out:
                out.write(content)
            with self.assertRaises(AmigoError):
                Checkout.open(path)
        self.checkout.set_meta(format=99)
        with self.assertRaisesRegex(AmigoError, "newer version"):
            Checkout.open(self.path)

    def test_path(self):
        self.assertEqual(store.checkout_path("/r", "127.0.0.1:80/..", 1, 2),
                         os.path.join("/r", "127.0.0.1_80_..", "p1", "d2.gpkg"))

    @unittest.skipUnless(shutil.which("ogrinfo"), "ogrinfo is not installed")
    def test_gdal_opens_it_without_warnings(self):
        other = [dict(c, geometry_type="MULTIPOLYGON") if c["name"] == "geom" else c
                 for c in COLUMNS]
        utm = os.path.join(self.folder, "utm.gpkg")
        self.build(utm, other, [], srid=32719).close()
        table = os.path.join(self.folder, "table.gpkg")
        self.build(table, COLUMNS[:3], []).close()
        self.checkout.close()
        for path, words in ((self.path, ["Point", "Feature Count: 10", 'ID["EPSG",4326]',
                                         "Extent: (1.000000, 1.000000) - (10.000000, 10.000000)",
                                         "name: String (50.0)", "seen: DateTime"]),
                            (utm, ["Multi Polygon", 'ID["EPSG",32719]']),
                            (table, ["Geometry: None"])):
            done = subprocess.run(["ogrinfo", "-so", "-al", path], capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            for word in words:
                self.assertIn(word, done.stdout)
            try:
                from osgeo_utils.samples import validate_gpkg
            except ImportError:
                continue
            validate_gpkg.check(path)       # raises if the file breaks the standard

    def test_errors_and_labels(self):
        self.sql("UPDATE data SET name = NULL WHERE _fid = 1")
        self.checkout.set_error(key(1), "too long")
        change = self.checkout.pending()[0]
        self.assertEqual((change.error, change.label, change.fid), ("too long", "Row 1", 1))
        self.checkout.discard()
        self.assertEqual(self.checkout.counts(), store.Counts())

    def test_failed_transaction_leaves_tracking_on(self):
        with self.assertRaises(KeyError):
            self.checkout.apply_remote([row(1, name="new"), {"amigo_id": key(2)}])
        self.assertEqual(self.sql("SELECT v FROM ac_meta WHERE k = 'applying'"), [(0,)])
        self.sql("UPDATE data SET qty = 0 WHERE _fid = 1")
        self.assertEqual(self.ops(), {key(1): "U"})
        self.assertEqual(self.sql("SELECT name FROM data WHERE _fid = 1"), [("ñ1",)])

    def test_missing_triggers_come_back(self):
        self.sql("DROP TRIGGER ac_update")
        self.checkout.close()
        self.checkout = Checkout.open(self.path)
        self.addCleanup(self.checkout.close)
        self.sql("UPDATE data SET qty = 0 WHERE _fid = 1")
        self.assertEqual(self.ops(), {key(1): "U"})


@unittest.skipIf(QgsApplication is None, "QGIS is not installed")
class QgisEditTest(StoreCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QgsApplication.instance()
        if cls.app is None:
            cls.app = QgsApplication([], False)
            cls.app.initQgis()
        cls.keep = cls.app      # never exitQgis: other tests share it

    def setUp(self):
        super().setUp()
        self.layer = self.open_layer()

    def open_layer(self):
        layer = QgsVectorLayer(self.path + "|layername=data", "trees", "ogr")
        self.assertTrue(layer.isValid())
        return layer

    def index(self, name):
        return self.layer.fields().indexOf(name)

    def commit(self, stop=True):
        self.assertTrue(self.layer.commitChanges(stop), self.layer.commitErrors())

    def feature(self, at_x=None, **values):
        feature = QgsFeature(self.layer.fields())
        for name, value in values.items():
            feature[name] = value
        if at_x is not None:
            feature.setGeometry(QgsGeometry.fromWkt("Point(%s %s)" % (at_x, at_x)))
        return feature

    def paste(self, fid):
        """What QGIS adds when a copied feature is pasted."""
        source = self.layer.getFeature(fid)
        copy = QgsFeature(self.layer.fields())
        copy.setAttributes([None] + source.attributes()[1:])
        copy.setGeometry(source.geometry())
        return copy

    def test_layer(self):
        layer = self.layer
        self.assertEqual((layer.featureCount(), layer.crs().authid()), (10, "EPSG:4326"))
        self.assertEqual(layer.wkbType(), QgsWkbTypes.Type.Point)
        self.assertEqual(layer.extent().toString(0), "1,1 : 10,10")
        self.assertEqual(layer.getFeature(3)["name"], "ñ3")
        types = [f.typeName() for f in layer.fields()]
        self.assertEqual(types, ["Integer64", "String", "String", "Integer", "Integer64", "Real",
                                 "Boolean", "Date", "String", "DateTime", "String", "String"])

    def test_edit_session(self):
        layer = self.layer
        layer.startEditing()
        layer.changeAttributeValue(1, self.index("name"), "O'B\n")
        layer.changeGeometry(2, QgsGeometry.fromWkt("Point(50 50)"))
        layer.deleteFeature(3)
        layer.addFeature(self.feature(5, name="new"))
        layer.addFeature(self.paste(5))
        layer.addFeature(self.feature(amigo_id="junk"))
        self.assertEqual(self.ops(), {})
        self.commit()
        changes = {c.amigo_id: c for c in self.checkout.pending()}
        self.assertEqual(sorted(c.op for c in changes.values()), ["D", "I", "I", "I", "U", "U"])
        self.assertEqual([(f.column, f.before, f.after) for f in changes[key(1)].fields],
                         [("name", "ñ1", "O'B\n")])
        self.assertEqual((changes[key(2)].fields, changes[key(2)].geometry_changed), ([], True))
        self.assertEqual(changes[key(3)].label, "ñ3")
        ids = [r[0] for r in self.sql("SELECT amigo_id FROM data")]
        self.assertEqual(len(set(ids)), 12)
        self.assertTrue(all(len(i) == 32 and int(i, 16) for i in ids))
        self.assertEqual(self.sql("SELECT id FROM rtree_data_geom WHERE minx > 40"), [(2,)])

    def test_undo_and_rollback(self):
        layer = self.layer
        layer.startEditing()
        layer.changeAttributeValue(1, self.index("name"), "a")
        layer.deleteFeature(2)
        layer.undoStack().undo()
        self.commit(False)
        self.assertEqual(self.ops(), {key(1): "U"})
        layer.changeAttributeValue(3, self.index("name"), "a")
        layer.rollBack()
        self.assertEqual(self.ops(), {key(1): "U"})

    def test_edit_that_was_put_back(self):
        layer = self.layer
        original = layer.getFeature(1)
        layer.startEditing()
        for name, value in (("name", "a"), ("x", 5.5), ("ok", False),
                            ("day", QDate(2021, 1, 1)),
                            ("seen", QDateTime(QDate(2021, 1, 1), QTime(1, 2), Qt.TimeSpec.UTC))):
            layer.changeAttributeValue(1, self.index(name), value)
        layer.changeGeometry(1, QgsGeometry.fromWkt("Point(9 9)"))
        self.commit(False)
        self.assertEqual(self.checkout.counts().edited, 1)
        for name in ("name", "x", "ok", "day", "seen"):
            layer.changeAttributeValue(1, self.index(name), original[name])
        layer.changeGeometry(1, original.geometry())
        self.commit()
        self.assertEqual(self.ops(), {})

    def test_every_type_can_be_sent(self):
        when = QDateTime(QDate(2021, 5, 6), QTime(23, 30, 1, 250), Qt.TimeSpec.OffsetFromUTC, -14400)
        self.layer.startEditing()
        self.layer.addFeature(self.feature(
            1.1, name="ñ", qty=-5, big=2 ** 50, x=0.1, ok=True, day=QDate(2021, 5, 6),
            at="10:11:12", seen=when))
        self.layer.addFeature(self.feature(name=NULL, qty=NULL, seen=NULL))
        self.commit()
        first, second = self.checkout.snapshot()
        cols = {c.name: c for c in self.checkout.schema.data_columns}
        sent = {n: to_literal(cols[n], first.values[n]) for n in first.changed if n in cols}
        self.assertEqual(sent, {
            "name": "E'\\u00F1'::text", "qty": "'-5'::int4", "big": "'%d'::int8" % 2 ** 50,
            "x": "'0.1'::float8", "ok": "true::bool", "day": "'2021-05-06'::date",
            "at": "'10:11:12'::time", "seen": "'2021-05-07 03:30:01.250'::timestamp"})
        self.assertEqual(second.changed, [])

    def test_new_feature_edited_again_without_reloading(self):
        layer = self.layer
        layer.startEditing()
        layer.addFeature(self.feature(1, name="new"))
        self.commit(False)
        added = next(iter(self.ops()))
        layer.changeAttributeValue(11, self.index("name"), "newer")
        self.commit(False)
        self.assertEqual(self.ops(), {added: "I"})
        self.assertEqual(self.checkout.pending()[0].label, "newer")
        layer.deleteFeature(11)
        self.commit()
        self.assertEqual(self.ops(), {})
        self.assertEqual(self.sql("SELECT count(*) FROM ac_base"), [(0,)])

    def test_id_cannot_be_changed(self):
        self.layer.startEditing()
        self.layer.changeAttributeValue(1, self.index("amigo_id"), "f" * 32)
        self.layer.changeAttributeValue(2, self.index("amigo_id"), NULL)
        self.layer.changeAttributeValue(2, self.index("qty"), 0)
        self.commit()
        self.assertEqual(self.sql("SELECT amigo_id FROM data WHERE _fid < 3 ORDER BY _fid"),
                         [(key(1),), (key(2),)])
        self.assertEqual(self.ops(), {key(2): "U"})

    def test_cut_and_paste(self):
        self.layer.startEditing()
        copy = self.paste(4)
        self.layer.deleteFeature(4)
        self.commit(False)
        self.assertEqual(self.ops(), {key(4): "D"})
        copy["qty"] = 44
        self.layer.addFeature(copy)
        self.commit()
        self.assertEqual(self.ops(), {key(4): "U"})
        self.assertEqual([f.column for f in self.checkout.pending()[0].fields], ["qty"])

    def test_cut_and_paste_in_one_commit(self):
        self.layer.startEditing()
        copy = self.paste(4)
        self.layer.deleteFeature(4)
        self.layer.addFeature(copy)
        self.commit()
        self.assertEqual(len(self.sql("SELECT 1 FROM data WHERE name = 'ñ4'")), 1)
        self.assertIn(self.ops(), ({}, dict({key(4): "D"}, **{
            i: "I" for i in self.ops() if i != key(4)})))

    def test_without_an_edit_session(self):
        provider = self.layer.dataProvider()
        self.assertTrue(provider.changeAttributeValues({1: {self.index("qty"): -1}}))
        self.assertTrue(provider.changeGeometryValues({2: QgsGeometry.fromWkt("Point(0 0)")}))
        self.assertTrue(provider.deleteFeatures([3]))
        self.assertTrue(provider.addFeatures([self.feature(1, name="p")])[0])
        self.assertEqual(sorted(self.ops().values()), ["D", "I", "U", "U"])
        self.assertTrue(provider.truncate())
        self.assertEqual(set(self.ops().values()), {"D"})
        self.assertEqual(len(self.ops()), 10)
        self.checkout.discard()
        self.assertEqual(self.checkout.feature_count(), 10)

    def test_server_changes_while_the_layer_is_open_and_being_edited(self):
        layer = self.layer
        layer.startEditing()
        layer.changeAttributeValue(1, self.index("name"), "typing")
        features = layer.getFeatures()
        next(features)              # a read is in progress, as while drawing
        self.checkout.apply_remote([row(1, _v="101", qty=99), row(2, _v="102", name="theirs"),
                                    row(50, geom=point(90, 80))], [key(3)])
        self.checkout.finish_sync()
        self.assertEqual(self.ops(), {})
        sum(1 for _ in features)
        self.commit()
        self.assertEqual(self.ops(), {key(1): "U"})
        self.assertEqual(self.sql("SELECT name, qty FROM data WHERE _fid = 1"), [("typing", 99)])
        fresh = self.open_layer()
        self.assertEqual(fresh.featureCount(), 10)
        self.assertEqual(fresh.extent().toString(0), "1,1 : 90,80")

    def test_automatic_transaction_groups(self):
        project = QgsProject.instance()
        before = project.transactionMode()
        project.setTransactionMode(Qgis.TransactionMode.AutomaticGroups)
        self.addCleanup(project.setTransactionMode, before)
        project.addMapLayer(self.layer, False)
        self.addCleanup(project.removeMapLayer, self.layer.id())
        self.layer.startEditing()
        self.layer.changeAttributeValue(1, self.index("name"), "a")
        self.layer.deleteFeature(2)
        self.checkout._db.execute("PRAGMA busy_timeout = 50")
        with self.assertRaises(CheckoutBusy):       # QGIS holds the file until it saves
            self.checkout.discard([key(5)])
        self.commit(False)
        self.assertEqual(self.ops(), {key(1): "U", key(2): "D"})
        self.layer.changeAttributeValue(3, self.index("name"), "a")
        self.layer.rollBack()
        self.assertEqual(self.ops(), {key(1): "U", key(2): "D"})

    def test_another_program_opens_the_file(self):
        """GDAL drops this process's locks, so WAL mode must not outlive an edit
        session: then another program would undo what was saved here."""
        look = ("import sqlite3, sys; d = sqlite3.connect(sys.argv[1]); print(d.execute("
                "'SELECT name FROM data WHERE _fid = 1').fetchone()[0], "
                "d.execute('PRAGMA integrity_check').fetchone()[0], "
                "d.execute('SELECT count(*) FROM ac_base').fetchone()[0])")
        for stop in (True, False, True, True):
            for number in range(3):
                name = "v%d%d" % (stop, number)
                self.layer.startEditing()
                self.layer.changeAttributeValue(1, self.index("name"), name)
                self.assertEqual(self.checkout.feature_count(), 10)
                self.checkout.close()           # as sync does around every request
                self.commit(stop)
                self.assertEqual(self.checkout.counts().edited, 1)
                self.checkout.close()
                done = subprocess.run([sys.executable, "-c", look, self.path],
                                      capture_output=True, text=True)
                self.assertEqual((done.stdout.split(), done.stderr), ([name, "ok", "1"], ""))
            self.assertEqual(self.checkout.pending()[0].fields[0].after, name)
            self.checkout.close()
            self.layer.commitChanges()

    def test_columns_changed_in_qgis(self):
        provider = self.layer.dataProvider()
        self.sql("UPDATE data SET qty = 0 WHERE _fid = 1")
        self.assertFalse(provider.deleteAttributes([self.index("qty")]))
        self.assertTrue(provider.renameAttributes({self.index("name"): "x2",
                                                   self.index('op "x" ON y'): "other"}))
        with warnings.catch_warnings():     # the spelling that also works on old QGIS
            warnings.simplefilter("ignore", DeprecationWarning)
            fields = [QgsField("Notes", QVariant.String, "text", 20),
                      QgsField("n", QVariant.Int, "integer"), QgsField("d", QVariant.Double, "real"),
                      QgsField("w", QVariant.DateTime, "datetime"),
                      QgsField("b", QVariant.Bool, "boolean")]
        self.assertTrue(provider.addAttributes(fields))
        self.layer.updateFields()
        self.assertTrue(provider.changeAttributeValues({2: {self.index("x2"): "renamed"}}))
        self.checkout.close()
        self.checkout = Checkout.open(self.path)
        self.addCleanup(self.checkout.close)
        self.assertEqual([(c.name, c.type, c.max_length) for c in self.checkout.local_columns()],
                         [("Notes", "string", 20), ("n", "integer", None), ("d", "float", None),
                          ("w", "datetime", None), ("b", "boolean", None)])
        self.assertEqual(self.ops(), {key(1): "U", key(2): "U"})
        self.layer = self.open_layer()
        self.assertEqual(self.layer.getFeature(2)["name"], "renamed")
        self.assertEqual(self.layer.getFeature(2)['op "x" ON y'], "it's")

    def test_layer_after_the_columns_changed(self):
        self.sql("ALTER TABLE data ADD COLUMN color TEXT")
        self.sql("UPDATE data SET color = 'red', qty = 0 WHERE _fid = 1")
        columns = [c for c in COLUMNS if c["name"] not in ("qty", "big")]
        columns[1] = dict(columns[1], max_length=80)
        columns += [{"name": "color", "type": "string"}, {"name": "size", "type": "float"}]
        diff, orphans = self.checkout.migrate(Schema.from_api(columns, "geom"), "h2")
        self.assertEqual((len(diff.added), len(diff.removed), orphans), (2, 2, 1))
        self.assertTrue(self.checkout.needs_reading())
        self.layer = self.open_layer()
        self.assertEqual(self.layer.fields().field("name").length(), 80)
        self.layer.startEditing()
        self.layer.changeAttributeValue(2, self.index("size"), 1.5)
        self.layer.changeGeometry(3, QgsGeometry.fromWkt("Point(3 4)"))
        self.commit()
        self.assertEqual({c.amigo_id: [f.column for f in c.fields]
                          for c in self.checkout.pending()},
                         {key(1): ["color"], key(2): ["size"], key(3): []})


if __name__ == "__main__":
    unittest.main()
