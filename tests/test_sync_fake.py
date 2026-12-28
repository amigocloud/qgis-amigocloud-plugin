"""Sync rules against an in-memory server.

``SyncCases`` holds the scenarios. They run here on a small fake, without any
network, and again in test_sync_server.py on the real SQL. A scenario talks to
the server through a "world": see FakeWorld for the methods it needs.
"""
import os
import random
import shutil
import sqlite3
import struct
import tempfile
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from core import geometry, store, sync
from core import schema as schema_module
from core.api import DatasetInfo
from core.errors import (AmigoError, BadRequest, Cancelled, CheckoutBusy, NetworkError,
                         PermissionDenied, ServerError, Throttled)
from core.schema import Schema, to_local, values_equal

COLUMNS = [
    {"name": "amigo_id", "type": "string", "nullable": False, "max_length": 32,
     "default": "GENERATE_UUID", "auto_populate": True, "editable": False, "visible": False},
    {"name": "name", "type": "string", "max_length": 20},
    {"name": "note", "type": "string"},
    {"name": "qty", "type": "integer"},
    {"name": "price", "type": "float"},
    {"name": "ok", "type": "boolean"},
    {"name": "day", "type": "date"},
    {"name": "seen", "type": "datetime"},
    {"name": "num", "type": "integer", "default": "SEQUENCE", "auto_populate": True},
    {"name": "touched", "type": "datetime", "auto_update": True},
    {"name": "tags", "type": "string_array"},
    {"name": "geom", "type": "geometry", "geometry_type": "POINT"},
]


def key(number):
    return "%032x" % number


def point(x, y):
    """Hex EWKB, as the API writes it."""
    return struct.pack("<BIIdd", 1, 0x20000001, 4326, x, y).hex().upper()


def blob(x, y):
    """The same point as QGIS writes it into the GeoPackage."""
    return geometry.ewkb_hex_to_gpkg(point(x, y))


def sample(number):
    return {"amigo_id": key(number), "name": "Árbol %d" % number, "note": "it's \\ ñ\n日本 🌳",
            "qty": number, "price": number / 3, "ok": bool(number % 2), "day": "2024-02-29",
            "seen": "2024-02-29 23:59:59.123000+00:00", "geom": point(number, -number)}


class Crash(BaseException):
    """The process dies here."""


# -- the fake server ---------------------------------------------------------

class _Literal(str):
    value = None


def _literal(col, value, srid=None):
    schema_module.to_literal(col, value, srid)       # raises RowError like the real one
    out = _Literal("x")
    out.value = value
    return out


class FakeSql:
    """Stands in for core.sqlgen: returns the call instead of SQL text."""
    MANIFEST_PAGE = 7       # small, to go around the loop

    def __getattr__(self, name):
        return lambda *args, **kwargs: (name, args, kwargs)

    @staticmethod
    def chunk_ids(ids, fn):
        ids = list(ids)
        return [ids[i:i + 5] for i in range(0, len(ids), 5)]


class FakeWorld:
    """One dataset on a server in memory."""

    def __init__(self, columns, rows):
        self.columns = [dict(c) for c in columns]
        self.data, self.clock, self.sequence = {}, 0, 0
        self.level, self.read_only, self.states = "ADMIN", False, True
        self.faults = []        # [(kind, "read"|"write")]
        self.before_write = None
        self.log = []
        for row in rows:
            self.insert(row)
        self.ds = 5

    # what another user does

    def insert(self, row):
        if row["amigo_id"] in self.data:
            raise BadRequest("", "duplicate key value violates unique constraint")
        self.sequence += 1
        full = {c["name"]: None for c in self.columns}
        if "num" in full:
            full["num"] = self.sequence
        self._save(dict(full, **row))

    def update(self, amigo_id, **values):
        self._save(dict(self.data[amigo_id], **values))

    def delete(self, amigo_id):
        self.clock += 1
        del self.data[amigo_id]

    def rows(self):
        return {i: {k: v for k, v in r.items() if k != "_v"} for i, r in self.data.items()}

    def add_column(self, column):
        self.clock += 1
        self.columns.append(dict(column))
        for row in self.data.values():
            row[column["name"]] = None

    def drop_column(self, name):
        self.clock += 1
        self.columns = [c for c in self.columns if c["name"] != name]
        for row in self.data.values():
            row.pop(name)

    def retype_column(self, name, kind, convert):
        self.clock += 1
        for col in self.columns:
            if col["name"] == name:
                col["type"] = kind
        for row in self.data.values():
            row[name] = None if row[name] is None else convert(row[name])

    def lengthen_column(self, name, size):
        self.clock += 1
        next(c for c in self.columns if c["name"] == name)["max_length"] = size

    def fail(self, kind, n=1, on="write"):
        self.faults += [(kind, on)] * n

    def heal(self):
        self.faults = []

    def client(self, cancelled=lambda: False):
        return FakeClient(self)

    def _save(self, row):
        for col in self.columns:
            value = row.get(col["name"])
            if col.get("max_length") and value and len(value) > col["max_length"]:
                raise BadRequest("", "ERROR:  value too long for type character varying(%d)\nLINE 1"
                                 % col["max_length"])
        self.clock += 1
        if "touched" in row:
            row["touched"] = "2030-01-01 00:00:%02d+00:00" % (self.clock % 60)
        self.data[row["amigo_id"]] = dict(row, _v=str(1000 + self.clock))


class FakeClient:
    def __init__(self, world):
        self.world = world
        self.connection = SimpleNamespace(host="test.example.com", project_id=9)

    def dataset(self, ds):
        w = self.world
        self._fault("read")
        return DatasetInfo(id=ds, name="Trees", geometry_column="geom", read_only=w.read_only,
                           master_state="m%d" % w.clock if w.states else None,
                           schema_hash=str(hash(repr(w.columns))), display_field="name")

    def schema(self, ds, geometry_column=None):
        return Schema.from_api(self.world.columns, geometry_column)

    def permission(self):
        return self.world.level

    def add_column(self, ds, column):
        if self.world.level == "THROTTLED":
            raise Throttled()
        self.world.add_column(column)

    def _fault(self, on):
        for index, (kind, where) in enumerate(self.world.faults):
            if where == on:
                del self.world.faults[index]
                return kind
        return None

    def select(self, call):
        name, args, kw = call
        self.world.log.append(name)
        if self._fault("read"):
            raise NetworkError()
        rows = sorted(self.world.data.values(), key=lambda r: r["amigo_id"])
        if name == "srid":
            return [{"srid": 4326}]
        if name in ("select_ids", "versions"):
            return [dict(r) for r in rows if r["amigo_id"] in args[-1]]
        if kw["bbox"]:
            w, s, e, n = kw["bbox"]
            rows = [r for r in rows if r["geom"]
                    and w <= struct.unpack("<d", bytes.fromhex(r["geom"])[9:17])[0] <= e]
        after = kw.get("after", args[1] if name == "manifest" else None) or ""
        limit = args[2] if name == "manifest" else kw["limit"]
        rows = [r for r in rows if r["amigo_id"] > after][:limit]
        if name == "select_page":
            return [dict(r) for r in rows]
        return [{"n": len(rows),
                 "m": ",".join(r["amigo_id"] + " " + r["_v"] for r in rows) or None}]

    def write(self, call):
        name, args, _ = call
        w = self.world
        w.log.append(name)
        if w.before_write:
            hook, w.before_write = w.before_write, None
            hook()
        kind = self._fault("write")
        if kind == "500_before":
            raise ServerError()
        before = {i: dict(r) for i, r in w.data.items()}
        try:
            out = self._run(name, args)
        except BadRequest:
            w.data = before
            raise
        if kind:
            raise (ServerError if kind == "500_after_commit" else NetworkError)()
        return out

    def _run(self, name, args):
        w, out = self.world, []
        schema = Schema.from_api(w.columns, "geom")
        cols, rows = ([], args[1]) if name == "delete_rows" else args[1:]
        for amigo_id, ver, literals in rows:
            values = {}
            for col, literal in zip(cols, literals):
                if literal != "DEFAULT":
                    value = literal.value
                    if col.type == "geometry":
                        value = geometry.gpkg_to_ewkb_hex(value, 4326)
                    values[schema.column(col.name).name] = value
            if name == "insert_rows":
                w.insert(dict(values, amigo_id=amigo_id))
            elif w.data.get(amigo_id, {}).get("_v") != ver:
                continue
            elif name == "delete_rows":
                w.delete(amigo_id)
                out.append({"amigo_id": amigo_id})
                continue
            else:
                w.update(amigo_id, **values)
            out.append({"amigo_id": amigo_id, "_v": w.data[amigo_id]["_v"]})
        return out


# -- the scenarios -----------------------------------------------------------

class SyncCases:
    """Needs self.make_world(rows, columns) from the class that mixes it in."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.files = 0
        self.world = self.make_world([sample(n) for n in range(1, 11)])
        self.client = self.world.client()

    def check_out(self, world=None, **options):
        world = world or self.world
        self.files += 1
        path = os.path.join(self.folder, "%d.gpkg" % self.files)
        sync.check_out(world.client(), SimpleNamespace(id=world.ds), path, **options)
        checkout = store.Checkout.open(path)
        self.addCleanup(checkout.close)
        return checkout

    def user(self, checkout, *statements):
        """Edit the layer the way another program does: a separate connection."""
        conn = sqlite3.connect(checkout.path)
        geometry.register_sqlite_functions(conn)
        for statement in statements:
            query, args = statement if isinstance(statement, tuple) else (statement, ())
            conn.execute(query, args)
        conn.commit()
        conn.close()

    def change(self, checkout, number, **values):
        sets = ", ".join(k + " = ?" for k in values)
        self.user(checkout, ("UPDATE data SET %s WHERE amigo_id = ?" % sets,
                             tuple(values.values()) + (key(number),)))

    def remove(self, checkout, number):
        self.user(checkout, ("DELETE FROM data WHERE amigo_id = ?", (key(number),)))

    def add(self, checkout, number, **values):
        names = ["amigo_id"] + list(values)
        self.user(checkout, ("INSERT INTO data (%s) VALUES (%s)" % (
            ", ".join(names), ", ".join("?" * len(names))), (key(number),) + tuple(values.values())))

    def local(self, checkout):
        names = [c.name for c in checkout.schema.data_columns] + [checkout.schema.geometry_column]
        conn = sqlite3.connect(checkout.path)
        rows = conn.execute("SELECT amigo_id, %s FROM data" % ", ".join(names)).fetchall()
        conn.close()
        self.assertEqual(len({r[0] for r in rows}), len(rows), "duplicate ids")
        return {r[0]: dict(zip(names, r[1:])) for r in rows}

    def assertSynced(self, checkout, world=None):
        """Same rows and values on both sides, and nothing pending."""
        self.assertEqual(checkout.pending(), [])
        self.assertEqual(checkout.conflicts(), [])
        here, there = self.local(checkout), (world or self.world).rows()
        self.assertEqual(sorted(here), sorted(there))
        cols = checkout.schema.data_columns + [checkout.schema.geometry]
        for amigo_id, row in there.items():
            for col in cols:
                self.assertTrue(
                    values_equal(col, here[amigo_id][col.name], to_local(col, row[col.name])),
                    (amigo_id, col.name, here[amigo_id][col.name], row[col.name]))
        self.assertEqual(checkout._db.execute(
            "SELECT count(*) FROM ac_base").fetchone()[0], 0)
        self.assertEqual(checkout._db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    # check out, updates

    def test_the_same_changes_from_a_copied_profile(self):
        """QGIS 4 copies the profile of QGIS 3 with everything that was not sent."""
        first = self.check_out()
        self.change(first, 1, name="Mine")
        self.add(first, 50, name="New")
        self.remove(first, 2)
        first.close()
        path = os.path.join(self.folder, "copy.gpkg")
        shutil.copy(os.path.join(self.folder, "%d.gpkg" % self.files), path)
        first = store.Checkout.open(os.path.join(self.folder, "%d.gpkg" % self.files))
        self.addCleanup(first.close)
        second = store.Checkout.open(path)
        self.addCleanup(second.close)
        result = sync.check_in(self.client, first)
        self.assertEqual((result.added, result.edited, result.deleted), (1, 1, 1))
        rows = len(self.world.rows())
        result = sync.check_in(self.client, second)
        self.assertEqual((result.conflicts, result.rejected, result.unknown), ([], [], []))
        self.assertEqual(second.pending(), [])
        self.assertEqual(len(self.world.rows()), rows)

    def test_check_out(self):
        checkout = self.check_out()
        self.assertEqual(checkout.meta["state"], "ready")
        self.assertSynced(checkout)
        self.assertFalse(sync.remote_changes(self.client, checkout))
        with self.assertRaisesRegex(AmigoError, "already checked out"):
            sync.check_out(self.client, SimpleNamespace(id=self.world.ds), checkout.path)

    def test_empty_dataset(self):
        world = self.make_world([])
        checkout = self.check_out(world)
        self.add(checkout, 1, name="first", geom=blob(1, 1))
        self.assertEqual(sync.check_in(world.client(), checkout).added, 1)
        self.assertSynced(checkout, world)

    def test_updates_from_others(self):
        checkout = self.check_out()
        self.world.update(key(1), name="new", geom=point(50, 50))
        self.world.delete(key(2))
        self.world.insert(sample(20))
        status = sync.remote_changes(self.client, checkout)
        self.assertEqual((status.added, status.changed, status.removed), (1, 1, 1))
        result = sync.get_updates(self.client, checkout)
        self.assertEqual((result.added, result.changed, result.removed), (1, 1, 1))
        self.assertSynced(checkout)
        self.assertFalse(sync.remote_changes(self.client, checkout))

    def test_dataset_without_history(self):
        self.world.states = False
        checkout = self.check_out()
        self.assertFalse(sync.remote_changes(self.client, checkout))
        self.world.update(key(1), name="new")
        self.assertEqual(sync.remote_changes(self.client, checkout).changed, 1)

    def test_resume_download(self):
        path = os.path.join(self.folder, "resume.gpkg")
        info = SimpleNamespace(id=self.world.ds)
        stop = {"after": 1}

        def cancelled():
            stop["after"] -= 1
            return stop["after"] < 0

        with mock.patch.object(sync, "PAGE_ROWS", 3):
            for allowed in range(1, 8):
                stop["after"] = allowed
                try:
                    sync.check_out(self.client, info, path, cancelled=cancelled)
                    break
                except Cancelled:
                    with store.Checkout.open(path) as partial:
                        self.assertEqual(partial.meta["state"], "filling")
                        seen = partial.feature_count()
                    # Others keep working meanwhile.
                    self.world.update(key(1), qty=100 + allowed)
            self.assertGreater(seen, 0)
            stop["after"] = 1000
            with store.Checkout.open(path) as partial:
                ready = partial.meta["state"] == "ready"
            if not ready:
                sync.check_out(self.client, info, path, cancelled=cancelled)
        with store.Checkout.open(path) as checkout:
            sync.get_updates(self.client, checkout)
            self.assertSynced(checkout)

    def test_row_changes_during_download(self):
        real, world, calls = store.Checkout.apply_remote, self.world, []

        def apply(checkout, *args, **kwargs):
            if not calls:
                world.update(key(1), name="late")
                world.delete(key(10))
                world.insert(sample(30))
            calls.append(1)
            return real(checkout, *args, **kwargs)

        with mock.patch.object(store.Checkout, "apply_remote", apply):
            checkout = self.check_out()
        self.assertSynced(checkout)

    def test_smaller_pages_when_the_server_struggles(self):
        checkout = self.check_out()
        with mock.patch.object(sync, "PAGE_ROWS", 200):
            sizes, real = [], self.client.select

            def select(sql):
                text = str(sql)
                if "LIMIT 200" in text or "'limit': 200" in text:
                    sizes.append(200)
                    raise NetworkError()
                return real(sql)

            self.client.select = select
            for n in range(1, 11):
                self.world.update(key(n), qty=0)
            sync.get_updates(self.client, checkout)
        self.assertEqual(sizes, [200])
        self.assertSynced(checkout)

    # check in

    def test_check_in_everything(self):
        checkout = self.check_out()
        self.change(checkout, 1, name="Ñandú 'x' \\ 🌳", note=None, price=0.1, ok=0,
                    day="2025-01-01", seen="2025-01-01T10:00:00.250Z")
        self.change(checkout, 2, geom=blob(7.25, 8.5))
        self.change(checkout, 3, geom=None)
        self.remove(checkout, 4)
        self.user(checkout, ("INSERT INTO data (name, geom) VALUES (?, ?)", ("Añadido", blob(3, 3))),
                  "INSERT INTO data (qty) VALUES (5)")
        counts = checkout.counts()
        self.assertEqual((counts.added, counts.edited, counts.deleted), (2, 3, 1))
        result = sync.check_in(self.client, checkout)
        self.assertEqual((result.added, result.edited, result.deleted), (2, 3, 1))
        self.assertEqual((result.conflicts, result.rejected, result.unknown, result.not_sent),
                         ([], [], [], []))
        self.assertSynced(checkout)
        rows = self.world.rows()
        self.assertEqual(rows[key(1)]["name"], "Ñandú 'x' \\ 🌳")
        self.assertIsNone(rows[key(3)]["geom"])
        self.assertNotIn(key(4), rows)
        self.assertEqual(len(rows), 11)
        self.assertTrue(all(r["num"] for r in rows.values()), "server fills its own columns")

    def test_check_in_only_some(self):
        checkout = self.check_out()
        self.change(checkout, 1, qty=100)
        self.change(checkout, 2, qty=200)
        self.assertEqual(sync.check_in(self.client, checkout, [key(1)]).edited, 1)
        self.assertEqual([c.amigo_id for c in checkout.pending()], [key(2)])
        self.assertEqual(self.world.rows()[key(2)]["qty"], 2)

    def test_not_allowed(self):
        checkout = self.check_out()
        self.change(checkout, 1, qty=100)
        self.world.read_only = True
        with self.assertRaises(PermissionDenied):
            sync.check_in(self.client, checkout)
        self.world.read_only = False
        for level in ("READ", "COLLECT"):
            self.world.level = level
            with self.assertRaises(PermissionDenied):
                sync.check_in(self.world.client(), checkout)
        self.world.level = "EDIT"
        self.assertEqual(sync.check_in(self.world.client(), checkout).edited, 1)

    def test_values_that_cannot_be_saved_are_set_aside(self):
        checkout = self.check_out()
        self.change(checkout, 1, tags='["a"]', qty=100)
        self.change(checkout, 2, num=999)
        result = sync.check_in(self.client, checkout)
        self.assertEqual(result.edited, 1)
        self.assertEqual({(o.amigo_id, o.column, o.value) for o in checkout.orphans()},
                         {(key(1), "tags", '["a"]'), (key(2), "num", 999)})
        self.assertEqual([(o.amigo_id, o.column) for o in result.set_aside],
                         [(key(1), "tags"), (key(2), "num")])
        self.assertEqual((result.already_there, result.not_sent), ([], []))
        self.assertSynced(checkout)

    def test_changes_that_can_never_be_saved_are_marked(self):
        checkout = self.check_out()
        self.change(checkout, 1, tags='["a"]', qty=100)
        self.change(checkout, 2, num=999)
        first, second = checkout.pending()
        self.assertEqual({f.column: f.writable for f in first.fields},
                         {"tags": False, "qty": True})
        self.assertEqual((first.can_be_saved, second.can_be_saved), (True, False))

    def test_rejected_rows_do_not_stop_the_others(self):
        checkout = self.check_out()
        for n in range(1, 11):
            self.change(checkout, n, name="x" * (30 if n in (3, 8) else n))
        for n in range(20, 30):
            self.add(checkout, n, name="y" * (30 if n == 25 else 5))
        self.change(checkout, 5, qty="many")        # not even a number
        result = sync.check_in(self.client, checkout)
        self.assertEqual((result.added, result.edited), (9, 7))
        self.assertEqual({i for i, _ in result.rejected}, {key(3), key(5), key(8), key(25)})
        self.assertIn("too long", dict(result.rejected)[key(3)])
        self.assertIn("qty", dict(result.rejected)[key(5)])
        self.assertEqual(checkout.counts().rejected, 4)
        self.assertTrue(all(c.error for c in checkout.pending()))
        for n in (3, 8, 25):
            self.change(checkout, n, name="short")
        self.change(checkout, 5, qty=1)
        self.assertEqual(sync.check_in(self.client, checkout).rejected, [])
        self.assertSynced(checkout)

    def test_edit_during_check_in(self):
        checkout = self.check_out()
        self.change(checkout, 1, name="sent", qty=100)
        self.change(checkout, 2, name="sent")
        self.remove(checkout, 3)
        self.add(checkout, 20, name="sent")
        self.add(checkout, 21, name="sent")
        gone = checkout._rows("ac_base", [key(3)])[key(3)][0]
        steps = [
            lambda: self.add(checkout, 3, **{k: v for k, v in gone.items() if k != "num"}),
            lambda: (self.change(checkout, 1, name="newer"), self.remove(checkout, 2)),
            lambda: (self.change(checkout, 20, name="newer"), self.remove(checkout, 21))]
        real = self.client.write

        def write(sql):
            out = real(sql)
            steps.pop(0)()          # the user acts before the answer is processed
            return out

        with mock.patch.object(self.client, "write", write), \
                mock.patch.object(sync, "BATCH_ROWS", 200):
            # Rows 1 and 2 change different columns: put them in one batch.
            self.change(checkout, 2, qty=100)
            sync.check_in(self.client, checkout)
        self.assertEqual(steps, [])
        self.assertEqual({(c.amigo_id, c.op) for c in checkout.pending()},
                         {(key(1), "U"), (key(2), "D"), (key(3), "I"), (key(20), "U"),
                          (key(21), "D")})
        change = next(c for c in checkout.pending() if c.amigo_id == key(1))
        self.assertEqual([(f.column, f.before, f.after) for f in change.fields],
                         [("name", "sent", "newer")])
        result = sync.check_in(self.client, checkout)
        self.assertEqual((result.conflicts, result.rejected), ([], []))
        self.assertSynced(checkout)
        rows = self.world.rows()
        self.assertEqual((rows[key(1)]["name"], rows[key(20)]["name"]), ("newer", "newer"))
        self.assertIn(key(3), rows)
        self.assertFalse({key(2), key(21)} & set(rows))

    def test_somebody_edits_between_our_write_and_reading_it_back(self):
        """The same field was edited again here meanwhile, so it is a conflict."""
        checkout = self.check_out()
        self.change(checkout, 1, name="mine")
        self.change(checkout, 2, name="mine")
        real = self.client.write

        def write(sql):
            out = real(sql)
            self.change(checkout, 1, name="newer")
            self.world.update(key(1), name="theirs")
            self.world.update(key(2), name="theirs")
            return out

        with mock.patch.object(self.client, "write", write):
            result = sync.check_in(self.client, checkout)
        self.assertEqual((result.edited, result.conflicts), (2, [key(1)]))
        field = checkout.conflicts()[0].fields[0]
        self.assertEqual((field.mine, field.theirs), ("newer", "theirs"))
        self.assertEqual(self.local(checkout)[key(2)]["name"], "theirs")
        self.assertEqual(sync.check_in(self.client, checkout).edited, 0)
        self.assertEqual(self.world.rows()[key(1)]["name"], "theirs")

    # somebody else edits the same rows

    def test_merge_of_different_columns(self):
        checkout = self.check_out()
        self.change(checkout, 1, name="mine")
        self.change(checkout, 2, qty=7)
        self.world.update(key(1), qty=99, geom=point(9, 9))
        self.world.update(key(2), qty=7)            # the same edit
        result = sync.get_updates(self.client, checkout)
        self.assertEqual((result.merged, result.conflicts), (1, 0))
        pending = checkout.pending()
        self.assertEqual([c.amigo_id for c in pending], [key(1)])
        self.assertEqual([f.column for f in pending[0].fields], ["name"])
        self.assertEqual(sync.check_in(self.client, checkout).edited, 1)
        self.assertSynced(checkout)
        row = self.world.rows()[key(1)]
        self.assertEqual((row["name"], row["qty"]), ("mine", 99))

    def test_somebody_edits_just_before_the_write(self):
        checkout = self.check_out()
        self.change(checkout, 1, name="mine")
        self.change(checkout, 2, name="mine")
        self.change(checkout, 3, name="mine")

        def others():
            self.world.update(key(1), qty=99)       # can be merged
            self.world.update(key(2), name="theirs")
            self.world.delete(key(3))

        self.world.before_write = others
        result = sync.check_in(self.client, checkout)
        self.assertEqual(result.edited, 1)
        self.assertEqual(sorted(result.conflicts), [key(2), key(3)])
        self.assertEqual(self.world.rows()[key(1)]["name"], "mine")
        self.assertEqual(self.world.rows()[key(1)]["qty"], 99)
        self.assertEqual(self.world.rows()[key(2)]["name"], "theirs")
        self.assertEqual(self.local(checkout)[key(2)]["name"], "mine")

    def make_conflicts(self):
        checkout = self.check_out()
        self.change(checkout, 1, name="mine", qty=100, note="only mine")
        self.change(checkout, 2, geom=blob(70, 70))
        self.remove(checkout, 3)
        self.change(checkout, 4, name="mine")
        self.world.update(key(1), name="theirs", qty=200, price=5.5)
        self.world.update(key(2), geom=point(80, 80))
        self.world.update(key(3), name="theirs")
        self.world.delete(key(4))
        self.assertEqual(sync.get_updates(self.client, checkout).conflicts, 4)
        return checkout

    def test_conflicts_are_reported_and_not_sent(self):
        checkout = self.make_conflicts()
        found = {c.amigo_id: c for c in checkout.conflicts()}
        self.assertEqual({i: c.kind for i, c in found.items()},
                         {key(1): "edited", key(2): "edited", key(3): "deleted_here",
                          key(4): "deleted_there"})
        fields = {f.column: (f.base, f.mine, f.theirs) for f in found[key(1)].fields}
        self.assertEqual(fields, {"name": ("Árbol 1", "mine", "theirs"), "qty": (1, 100, 200)})
        self.assertTrue(found[key(2)].fields[0].is_geometry)
        mine = self.local(checkout)
        self.assertEqual((mine[key(1)]["name"], mine[key(1)]["price"]), ("mine", 5.5))
        self.assertEqual((checkout.counts().conflicts, checkout.counts().total), (4, 0))
        before = self.world.rows()
        result = sync.check_in(self.client, checkout)
        self.assertEqual(sorted(result.conflicts), [key(n) for n in (1, 2, 3, 4)])
        self.assertEqual(self.world.rows(), before)
        self.assertEqual(checkout.counts().conflicts, 4)

    def test_resolve_mine(self):
        checkout = self.make_conflicts()
        for conflict in checkout.conflicts():
            sync.resolve(checkout, conflict.amigo_id, "mine")
        self.assertEqual({(c.amigo_id, c.op) for c in checkout.pending()},
                         {(key(1), "U"), (key(2), "U"), (key(3), "D"), (key(4), "I")})
        sync.check_in(self.client, checkout)
        self.assertSynced(checkout)
        rows = self.world.rows()
        self.assertEqual((rows[key(1)]["name"], rows[key(1)]["qty"], rows[key(1)]["price"]),
                         ("mine", 100, 5.5))
        self.assertNotIn(key(3), rows)
        self.assertEqual(rows[key(4)]["name"], "mine")

    def test_resolve_theirs(self):
        checkout = self.make_conflicts()
        before = self.world.rows()
        for conflict in checkout.conflicts():
            sync.resolve(checkout, conflict.amigo_id, "theirs")
        self.assertSynced(checkout)
        self.assertEqual(self.world.rows(), before)

    def test_resolve_by_column(self):
        checkout = self.make_conflicts()
        sync.resolve(checkout, key(1), {"name": "mine"})
        self.assertEqual([f.column for c in checkout.conflicts() if c.amigo_id == key(1)
                          for f in c.fields], ["qty"])
        sync.resolve(checkout, key(1), {"qty": "theirs"})
        change = checkout.pending()[0]
        self.assertEqual({f.column: f.after for f in change.fields},
                         {"name": "mine", "note": "only mine"})
        with self.assertRaises(ValueError):
            sync.resolve(checkout, key(2), "ours")
        self.assertEqual(sync.check_in(self.client, checkout, [key(1)]).edited, 1)
        row = self.world.rows()[key(1)]
        self.assertEqual((row["name"], row["note"], row["qty"]), ("mine", "only mine", 200))

    def test_conflict_that_solves_itself(self):
        checkout = self.make_conflicts()
        self.change(checkout, 1, name="theirs", qty=200)    # the user types their values
        self.remove(checkout, 4)                            # and deletes it here too
        self.world.update(key(3), name="Árbol 3")           # they put it back
        sync.get_updates(self.client, checkout)
        self.assertEqual([c.amigo_id for c in checkout.conflicts()], [key(2)])
        self.assertEqual({(c.amigo_id, c.op) for c in checkout.pending()},
                         {(key(1), "U"), (key(3), "D")})

    def test_discard(self):
        checkout = self.make_conflicts()
        self.change(checkout, 5, name="oops", geom=blob(1, 1))
        self.remove(checkout, 6)
        self.add(checkout, 20, name="oops")
        checkout.discard([key(5)])
        self.assertEqual(self.local(checkout)[key(5)]["name"], "Árbol 5")
        checkout.discard()
        self.assertSynced(checkout)

    def test_rows_replaced_with_sql(self):
        """OR REPLACE takes a row away without firing a trigger."""
        checkout = self.check_out()
        self.change(checkout, 1, name="a")
        self.user(checkout, ("UPDATE OR REPLACE data SET name = 'b' WHERE amigo_id = ?", (key(1),)))
        self.assertEqual(checkout.pending()[0].fields[0].before, "Árbol 1")
        self.user(checkout, "INSERT OR REPLACE INTO data (_fid, name) VALUES (5, 'other')")
        self.assertNotIn(key(5), self.local(checkout))
        result = sync.check_in(self.client, checkout)
        self.assertEqual((result.added, result.edited, result.rejected), (1, 1, []))
        self.assertSynced(checkout)
        self.assertIn(key(5), self.local(checkout))

    # broken connections

    def edits(self, checkout):
        """Changes of every kind, and what the server must have afterwards."""
        self.change(checkout, 1, name="uno", geom=blob(1, 2))
        self.change(checkout, 2, name="dos", geom=blob(2, 2))
        self.change(checkout, 3, qty=33)
        self.remove(checkout, 4)
        self.add(checkout, 20, name="veinte", geom=blob(20, 20))
        self.add(checkout, 21, name="veintiuno", geom=blob(21, 21))
        return {key(n): name for n, name in (
            (1, "uno"), (2, "dos"), (3, "Árbol 3"), (5, "Árbol 5"), (6, "Árbol 6"),
            (7, "Árbol 7"), (8, "Árbol 8"), (9, "Árbol 9"), (10, "Árbol 10"),
            (20, "veinte"), (21, "veintiuno"))}

    def assertServerHas(self, expected, world=None):
        rows = (world or self.world).rows()
        self.assertEqual({i: r["name"] for i, r in rows.items()}, expected)
        self.assertEqual(rows[key(3)]["qty"], 33)

    def test_write_fails_or_only_seems_to(self):
        for kind in ("500_before", "500_after_commit", "drop_connection"):
            for n in (1, 3):
                with self.subTest(kind=kind, n=n):
                    world = self.make_world([sample(i) for i in range(1, 11)])
                    client, checkout = world.client(), self.check_out(world)
                    expected = self.edits(checkout)
                    world.fail(kind, n)
                    result = sync.check_in(client, checkout)
                    world.heal()
                    if result.unknown or result.not_sent:
                        self.assertEqual(kind, "500_before")
                        result = sync.check_in(client, checkout)
                    self.assertEqual((result.conflicts, result.rejected, result.unknown),
                                     ([], [], []))
                    self.assertServerHas(expected, world)
                    self.assertSynced(checkout, world)

    def test_connection_lost_for_good(self):
        for kind in ("500_before", "drop_connection"):
            with self.subTest(kind=kind):
                world = self.make_world([sample(i) for i in range(1, 11)])
                client, checkout = world.client(), self.check_out(world)
                expected = self.edits(checkout)

                def cut():
                    world.fail(kind, 1)
                    world.fail("drop_connection", 50, on="read")

                world.before_write = cut
                result = sync.check_in(client, checkout)
                self.assertEqual(result.unknown, [key(4)])
                self.assertEqual(len(result.not_sent), 5)
                self.assertEqual(len(checkout.pending()), 6)
                world.heal()
                result = sync.check_in(client, checkout)
                self.assertEqual((result.conflicts, result.rejected), ([], []))
                self.assertServerHas(expected, world)
                self.assertSynced(checkout, world)

    def test_changes_that_were_already_saved_are_reported(self):
        """The server saved them but we never heard, or somebody made the same change."""
        checkout = self.check_out()
        self.change(checkout, 1, name="uno")
        self.remove(checkout, 2)
        self.change(checkout, 3, name="mine")
        self.change(checkout, 4, name="cuatro")
        self.world.update(key(1), name="uno")
        self.world.delete(key(2))
        self.world.update(key(3), name="theirs")
        result = sync.check_in(self.client, checkout)
        self.assertEqual(sorted(result.already_there), [key(1), key(2)])
        self.assertEqual((result.edited, result.deleted, result.conflicts), (1, 0, [key(3)]))
        self.change(checkout, 5, qty=55)
        self.change(checkout, 6, qty=66)
        self.world.update(key(6), qty=66)
        self.assertEqual(sync.check_in(self.client, checkout, [key(5)]).already_there, [])

    def test_stop_in_the_middle(self):
        """What was sent is reported, and the rest stays here."""
        for moment, sent in (("write", 3), ("select", 3)):
            with self.subTest(moment=moment), mock.patch.object(sync, "BATCH_ROWS", 3):
                world = self.make_world([sample(i) for i in range(1, 11)])
                checkout, client, stop = self.check_out(world), world.client(), []
                for n in range(1, 9):
                    self.change(checkout, n, qty=100 + n)
                real, wrote = getattr(client, moment), []

                def step(*args, **kwargs):
                    if moment == "select" and wrote:
                        raise Cancelled()       # as the client does when asked to stop
                    out = real(*args, **kwargs)
                    if moment == "write":
                        stop.append(1)
                    return out

                setattr(client, moment, step)
                if moment == "select":
                    write = client.write
                    client.write = lambda sql: (write(sql), wrote.append(1))[0]
                result = sync.check_in(client, checkout, cancelled=lambda: bool(stop))
                self.assertTrue(result.stopped)
                self.assertEqual((result.edited, len(result.not_sent)), (sent, 5))
                self.assertEqual(len(checkout.pending()), 5)
                self.assertEqual(sum(r["qty"] > 100 for r in world.rows().values()), 3)
                self.assertEqual(sync.check_in(world.client(), checkout).edited, 5)
                self.assertSynced(checkout, world)

    def test_stop_before_anything_was_sent(self):
        checkout = self.check_out()
        self.change(checkout, 1, qty=100)
        stop = []
        with mock.patch.object(checkout, "clear_errors", lambda ids: stop.append(1)), \
                self.assertRaises(Cancelled):
            sync.check_in(self.client, checkout, cancelled=lambda: bool(stop))
        self.assertEqual(len(checkout.pending()), 1)

    def test_stop_while_a_write_is_not_answered(self):
        checkout = self.check_out()
        self.change(checkout, 1, qty=100)
        self.change(checkout, 2, name="dos")

        def answer_never_comes(sql):
            def select(*args):
                raise Cancelled()
            self.client.select = select
            raise NetworkError()

        with mock.patch.object(self.client, "write", answer_never_comes):
            result = sync.check_in(self.client, checkout)
        self.assertEqual((result.unknown, result.not_sent), ([key(1)], [key(2)]))

    def test_saved_but_not_read_back(self):
        checkout = self.check_out()
        self.change(checkout, 1, name="uno")
        self.world.before_write = lambda: self.world.fail("drop_connection", 10, on="read")
        result = sync.check_in(self.client, checkout)
        self.assertEqual((result.edited, result.unknown), (1, []))
        self.assertEqual(checkout.pending(), [])
        self.world.heal()
        self.assertTrue(sync.remote_changes(self.client, checkout))
        sync.get_updates(self.client, checkout)
        self.assertSynced(checkout)

    # crashes

    def crash_everywhere(self, prepare, action, recover, verify):
        """Run ``action``, dying at the first step, then at the second, and so
        on until it gets through. After each death reopen, recover, verify."""
        step, real = 0, store.Checkout._transaction
        while True:
            world = self.make_world([sample(i) for i in range(1, 11)])
            checkout = self.check_out(world)
            state = prepare(world, checkout)
            client, left = world.client(), [step]

            def tick():
                left[0] -= 1
                if left[0] < 0:
                    raise Crash()

            def around(function):
                def call(*args, **kwargs):
                    tick()
                    out = function(*args, **kwargs)
                    tick()
                    return out
                return call

            def transaction(this, *args, **kwargs):
                manager = real(this, *args, **kwargs)

                class Around:
                    def __enter__(self):
                        tick()
                        return manager.__enter__()

                    def __exit__(self, *exc):
                        if exc[0] is None:
                            try:
                                tick()          # dies with the transaction still open
                            except Crash as crash:
                                manager.__exit__(Crash, crash, None)
                                raise
                        out = manager.__exit__(*exc)
                        if exc[0] is None:
                            tick()              # dies just after the commit
                        return out
                return Around()

            for name in ("select", "write", "dataset", "schema"):
                setattr(client, name, around(getattr(client, name)))
            crashed = False
            with mock.patch.object(store.Checkout, "_transaction", transaction):
                try:
                    action(client, checkout)
                except Crash:
                    crashed = True
            checkout.close()
            checkout = store.Checkout.open(checkout.path)
            with self.subTest(step=step), checkout:
                recover(world.client(), checkout)
                verify(world, checkout, state)
            if not crashed:
                return step
            step += 1

    def test_crash_during_check_in(self):
        def prepare(world, checkout):
            expected = self.edits(checkout)
            world.update(key(3), price=4.5)
            return expected

        def verify(world, checkout, expected):
            self.assertServerHas(expected, world)
            self.assertEqual(world.rows()[key(3)]["price"], 4.5)
            self.assertSynced(checkout, world)

        steps = self.crash_everywhere(prepare, sync.check_in, sync.check_in, verify)
        self.assertGreater(steps, 40)

    def test_crash_while_columns_change(self):
        def prepare(world, checkout):
            self.change(checkout, 1, note="lost", qty=11)
            self.change(checkout, 2, note="lost")
            self.add(checkout, 20, name="new", note="lost")
            world.drop_column("note")
            world.add_column({"name": "extra", "type": "string"})
            for n in range(1, 11):
                world.update(key(n), extra="e%d" % n)

        def verify(world, checkout, _):
            self.assertEqual(sorted((o.amigo_id, o.column, o.value) for o in checkout.orphans()),
                             [(key(n), "note", "lost") for n in (1, 2, 20)])
            self.assertEqual({(c.amigo_id, c.op) for c in checkout.pending()},
                             {(key(1), "U"), (key(20), "I")})
            self.assertEqual(checkout.conflicts(), [])
            result = sync.check_in(world.client(), checkout)
            self.assertEqual((result.added, result.edited), (1, 1))
            self.assertSynced(checkout, world)
            self.assertEqual(self.local(checkout)[key(7)]["extra"], "e7")

        steps = self.crash_everywhere(prepare, sync.get_updates, sync.get_updates, verify)
        self.assertGreater(steps, 8)

    # columns

    def test_columns_changed_with_pending_edits(self):
        checkout = self.check_out()
        self.change(checkout, 1, name="mine", qty=12, note="lost")
        self.change(checkout, 2, qty=13)
        self.remove(checkout, 3)
        self.world.retype_column("qty", "string", str)
        self.world.drop_column("note")
        self.world.add_column({"name": "color", "type": "string", "alias": "Colour"})
        self.world.update(key(5), color="rojo", price=1.5)
        with self.assertRaisesRegex(AmigoError, "[Cc]olumns"):
            sync.check_in(self.client, checkout)
        self.assertTrue(sync.remote_changes(self.client, checkout).schema_changed)
        self.assertEqual(len(checkout.pending()), 3, "nothing was touched")
        result = sync.get_updates(self.client, checkout)
        self.assertEqual([c.name for c in result.schema.added], ["color"])
        self.assertEqual([c.name for c in result.schema.removed], ["note"])
        self.assertEqual([new.name for _, new in result.schema.retyped], ["qty"])
        self.assertEqual((result.orphans, result.changed), (3, 1))
        self.assertEqual({(o.column, o.value) for o in checkout.orphans()},
                         {("qty", 12), ("note", "lost"), ("qty", 13)})
        rows = self.local(checkout)
        self.assertEqual((rows[key(1)]["name"], rows[key(1)]["qty"]), ("mine", "1"))
        self.assertEqual(rows[key(5)]["color"], "rojo")
        self.assertEqual({(c.amigo_id, c.op) for c in checkout.pending()},
                         {(key(1), "U"), (key(3), "D")})
        self.assertFalse(sync.remote_changes(self.client, checkout).schema_changed)
        sync.check_in(self.client, checkout)
        self.assertSynced(checkout)

    def test_column_dropped_and_added_again(self):
        """It looks the same, but its values are gone on the server."""
        checkout = self.check_out()
        self.change(checkout, 2, note="mine")
        self.change(checkout, 3, name="mine")
        self.world.drop_column("note")
        self.world.add_column({"name": "note", "type": "string"})
        self.assertTrue(sync.remote_changes(self.client, checkout).schema_changed)
        result = sync.get_updates(self.client, checkout)
        self.assertEqual((result.changed, result.merged, result.conflicts), (8, 1, 1))
        self.assertIsNone(self.local(checkout)[key(1)]["note"])
        self.assertFalse(sync.remote_changes(self.client, checkout))
        sync.resolve(checkout, key(2), "mine")
        self.assertEqual(sync.check_in(self.client, checkout).edited, 2)
        self.assertSynced(checkout)

    def test_columns_with_an_index(self):
        """QGIS can add an index to a column. SQLite does not drop a column that has one."""
        for change in ("drop", "retype", "longer"):
            with self.subTest(change=change):
                world = self.make_world([sample(n) for n in range(1, 11)])
                checkout = self.check_out(world)
                self.user(checkout, "CREATE INDEX data_name_idx ON data (name)",
                          'CREATE INDEX both ON data ("name", "price")',
                          "CREATE INDEX data_price_idx ON data (price)")
                self.change(checkout, 1, qty=100)
                if change == "drop":
                    world.drop_column("name")
                elif change == "retype":
                    world.retype_column("price", "string", str)
                else:
                    world.lengthen_column("name", 40)
                sync.get_updates(world.client(), checkout)
                self.assertEqual(sync.check_in(world.client(), checkout).edited, 1)
                kept = {r[0] for r in checkout._db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND sql NOT NULL")}
                self.assertEqual(kept - {"ac_data_id"}, {"data_price_idx"} if change == "drop"
                                 else {"data_name_idx", "data_price_idx", "both"})
                self.assertEqual(checkout.pending(), [])

    def test_geometry_column_dropped_and_added(self):
        checkout = self.check_out()
        self.change(checkout, 1, geom=blob(9, 9), name="kept")
        self.world.drop_column("geom")
        result = sync.get_updates(self.client, checkout)
        self.assertEqual(result.orphans, 1)
        self.assertEqual(checkout.orphans()[0].value, point(9, 9))
        self.assertIsNone(checkout.schema.geometry)
        self.world.add_column({"name": "geom", "type": "geometry", "geometry_type": "POINT"})
        self.world.update(key(2), geom=point(5, 5))
        sync.get_updates(self.client, checkout)
        self.assertEqual(sync.check_in(self.client, checkout).edited, 1)
        self.assertSynced(checkout)
        found = checkout._db.execute("SELECT id FROM rtree_data_geom WHERE minx > 4").fetchall()
        self.assertEqual(len(found), 1)

    def test_add_a_local_column_to_the_server(self):
        checkout = self.check_out()
        self.user(checkout, "ALTER TABLE data ADD COLUMN Notes TEXT(30)",
                  "UPDATE data SET Notes = 'ñ' || qty WHERE qty < 3")
        self.assertEqual([(c.name, c.type) for c in checkout.local_columns()],
                         [("Notes", "string")])
        self.assertEqual(checkout.pending(), [])
        for level, error in (("EDIT", PermissionDenied), ("THROTTLED", AmigoError)):
            self.world.level = level
            with self.assertRaises(error):
                sync.push_column(self.world.client(), checkout, "Notes", sleep=self.sleep)
        self.world.level = "ADMIN"
        self.assertEqual(len(checkout.local_columns()), 1)
        result = sync.push_column(self.world.client(), checkout, "Notes", sleep=self.sleep)
        self.assertEqual([c.name for c in result.schema.added], ["notes"])
        self.assertEqual(checkout.local_columns(), [])
        self.assertEqual({c.amigo_id: [(f.column, f.after) for f in c.fields]
                          for c in checkout.pending()},
                         {key(1): [("notes", "ñ1")], key(2): [("notes", "ñ2")]})
        self.assertEqual(sync.check_in(self.client, checkout).edited, 2)
        self.assertSynced(checkout)
        self.assertEqual(self.world.rows()[key(2)]["notes"], "ñ2")

    def test_local_column_with_the_name_of_a_different_new_one(self):
        checkout = self.check_out()
        self.user(checkout, "ALTER TABLE data ADD COLUMN extra TEXT", "UPDATE data SET extra = 'x'")
        self.world.add_column({"name": "extra", "type": "date"})
        sync.get_updates(self.client, checkout)
        self.assertEqual([c.name for c in checkout.local_columns()], ["extra_local"])
        self.assertSynced(checkout)
        self.assertEqual(checkout._db.execute(
            "SELECT DISTINCT extra_local FROM data").fetchall(), [("x",)])

    def sleep(self, seconds):
        pass

    # only an area

    def test_area(self):
        checkout = self.check_out(bbox=(0, -90, 5.5, 90))
        self.assertEqual(sorted(self.local(checkout)), [key(n) for n in range(1, 6)])
        self.assertFalse(sync.remote_changes(self.client, checkout))
        self.world.update(key(1), geom=point(60, 0), name="moved away")
        self.world.delete(key(2))
        self.world.update(key(9), geom=point(3, 3))         # moved in
        self.change(checkout, 3, geom=blob(70, 0))          # we move one out
        self.add(checkout, 20, name="far", geom=blob(80, 0))
        result = sync.get_updates(self.client, checkout)
        self.assertEqual((result.added, result.changed, result.removed), (1, 1, 1))
        result = sync.check_in(self.client, checkout)
        self.assertEqual((result.added, result.edited), (1, 1))
        self.assertFalse(sync.remote_changes(self.client, checkout))
        rows = self.local(checkout)
        self.assertEqual(sorted(rows), [key(n) for n in (1, 3, 4, 5, 9, 20)])
        self.assertEqual(rows[key(1)]["name"], "moved away")
        self.world.delete(key(20))
        self.assertEqual(sync.get_updates(self.client, checkout).removed, 1)

    def test_added_row_outside_the_area_is_not_added_twice(self):
        checkout = self.check_out(bbox=(0, -90, 5.5, 90))
        self.add(checkout, 20, name="far", geom=blob(80, 0))
        self.world.insert({"amigo_id": key(20), "name": "far", "geom": point(80, 0)})
        result = sync.check_in(self.client, checkout)
        self.assertEqual((result.added, result.rejected, result.conflicts), (0, [], []))
        self.assertEqual(checkout.pending(), [])
        self.assertEqual(len(self.world.rows()), 11)


class FakeSyncTest(SyncCases, unittest.TestCase):
    def make_world(self, rows, columns=COLUMNS):
        return FakeWorld(columns, rows)

    def setUp(self):
        for name, fake in (("sqlgen", FakeSql()), ("to_literal", _literal)):
            patch = mock.patch.object(sync, name, fake)
            patch.start()
            self.addCleanup(patch.stop)
        super().setUp()

    def test_incomplete_list_of_rows_deletes_nothing(self):
        checkout = self.check_out()
        self.world.update(key(1), qty=5)
        real = self.client.select

        def select(call):
            out = real(call)
            if call[0] == "manifest":
                out[0]["m"] = None
            return out

        self.client.select = select
        with self.assertRaises(ServerError):
            sync.get_updates(self.client, checkout)
        self.assertEqual(len(self.local(checkout)), 10)

    def test_file_is_closed_during_requests(self):
        checkout = self.check_out()
        self.change(checkout, 1, qty=5)
        self.world.update(key(2), qty=6)
        asked = []
        for name in ("select", "write", "dataset", "schema", "permission"):
            def call(*args, real=getattr(self.client, name), **kwargs):
                asked.append(checkout._conn)
                return real(*args, **kwargs)
            setattr(self.client, name, call)
        sync.remote_changes(self.client, checkout)
        sync.get_updates(self.client, checkout)
        sync.check_in(self.client, checkout)
        self.assertGreater(len(asked), 8)
        self.assertEqual(set(asked), {None})

    def test_busy_file(self):
        checkout = self.check_out()
        checkout._db.execute("PRAGMA busy_timeout = 10")
        other = sqlite3.connect(checkout.path)
        other.execute("BEGIN IMMEDIATE")
        with self.assertRaises(CheckoutBusy):
            checkout.discard([key(1)])
        other.close()

    def test_random_work_never_loses_an_edit(self):
        for seed in range(int(os.environ.get("AMIGO_SEEDS", 20))):
            with self.subTest(seed=seed):
                self._random_work(random.Random(seed))

    def _random_work(self, rand):
        """Two people and a bad network. Every value typed is unique, so it can
        be followed: ours must reach the server or stay visible here, and theirs
        may only be replaced by somebody who had seen it."""
        world = self.make_world([sample(n) for n in range(1, 7)])
        checkout, client = self.check_out(world), world.client()
        typed, reached, seen, serial = {}, set(), set(), iter(range(10 ** 6))
        columns = ("name", "note")

        def look():
            for row in self.local(checkout).values():
                seen.update(row[c] for c in columns)
            for conflict in checkout.conflicts():
                seen.update(f.theirs for f in conflict.fields)

        def theirs():
            amigo_id = rand.choice(list(world.data) or [None])
            action = rand.random()
            if amigo_id is None or action < 0.15:
                world.insert({"amigo_id": uuid.uuid4().hex, "name": "t%d" % next(serial)})
            elif action < 0.3:
                world.delete(amigo_id)
            else:
                world.update(amigo_id, **{rand.choice(columns): "t%d" % next(serial)})

        def ours():
            look()
            ids, action = list(self.local(checkout)), rand.random()
            value, column = "o%d" % next(serial), rand.choice(columns)
            if not ids or action < 0.15:
                amigo_id = uuid.uuid4().hex
                self.user(checkout, ("INSERT INTO data (amigo_id, %s) VALUES (?, ?)" % column,
                                     (amigo_id, value)))
            elif action < 0.3:
                amigo_id = rand.choice(ids)
                self.user(checkout, ("DELETE FROM data WHERE amigo_id = ?", (amigo_id,)))
                typed.pop((amigo_id, "name"), None), typed.pop((amigo_id, "note"), None)
                return
            else:
                amigo_id = rand.choice(ids)
                self.user(checkout, ("UPDATE data SET %s = ? WHERE amigo_id = ?" % column,
                                     (value, amigo_id)))
            typed[amigo_id, column] = value

        real = client._run

        def run(name, args):
            before = {i: dict(r) for i, r in world.data.items()}
            out = real(name, args)
            for amigo_id, row in before.items():
                now = world.data.get(amigo_id, {})
                for column in columns:
                    if now.get(column) != row[column] and row[column] is not None:
                        self.assertIn(row[column], seen, "replaced a value nobody here saw")
            for row in world.data.values():
                reached.update(row[c] for c in columns)
            return out

        client._run = run
        look()
        for _ in range(40):
            for _ in range(rand.randrange(3)):
                theirs()
            for _ in range(rand.randrange(3)):
                ours()
            if rand.random() < 0.3:
                world.before_write = rand.choice((theirs, ours))
            if rand.random() < 0.3:
                world.fail(rand.choice(("500_before", "500_after_commit", "drop_connection")),
                           rand.randrange(1, 4), rand.choice(("read", "write")))
            try:
                rand.choice((sync.get_updates, sync.check_in))(client, checkout)
            except NetworkError:
                pass
            world.before_write = None
            world.heal()
            look()
            visible = {(i, c): r[c] for i, r in self.local(checkout).items() for c in columns}
            for place, value in list(typed.items()):
                self.assertTrue(value in reached or visible.get(place) == value,
                                "lost %s in %s" % (value, place))
            for conflict in checkout.conflicts():
                if rand.random() < 0.5:
                    choice = rand.choice(("mine", "theirs"))
                    sync.resolve(checkout, conflict.amigo_id, choice)
                    if choice == "theirs":
                        for column in columns:
                            typed.pop((conflict.amigo_id, column), None)
        sync.get_updates(client, checkout)
        look()
        for conflict in checkout.conflicts():
            sync.resolve(checkout, conflict.amigo_id, "mine")
        result = sync.check_in(client, checkout)
        self.assertEqual((result.conflicts, result.rejected, result.unknown), ([], [], []))
        self.assertSynced(checkout, world)


if __name__ == "__main__":
    unittest.main()
