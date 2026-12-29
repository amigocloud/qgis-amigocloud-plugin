"""The sync scenarios on the test server: real SQL on a real PostgreSQL."""
import time
import unittest

from core import geometry, sync
from core.api import Client, UrllibTransport
from core.links import parse_connection

from .test_sync_fake import COLUMNS, SyncCases, key, sample

try:
    from .server import TestServer
except ImportError as error:
    raise unittest.SkipTest("AmigoCloud test server: %s" % error)

WRITE, READ = r"^POST \S*/sql", r"^GET \S*/sql"


class ServerWorld:
    def __init__(self, server, columns, rows):
        self.server = server
        self.level, self.before_write = "ADMIN", None
        self.ds = server.create_dataset("Trees", columns, rows)

    @property
    def table(self):
        return "dataset_%d" % self.ds

    def insert(self, row):
        self.server.sql("INSERT INTO %s (%s) VALUES (%s)" % (
            self.table, ", ".join(row), ", ".join(["%s"] * len(row))), list(row.values()))

    def update(self, amigo_id, **values):
        self.server.sql("UPDATE %s SET %s WHERE amigo_id = %%s" % (
            self.table, ", ".join(k + " = %s" for k in values)), list(values.values()) + [amigo_id])

    def delete(self, amigo_id):
        self.server.sql("DELETE FROM %s WHERE amigo_id = %%s" % self.table, [amigo_id])

    def rows(self):
        return {r["amigo_id"]: r for r in self.server.sql("SELECT * FROM " + self.table)}

    def add_column(self, column):
        self.server.add_column(self.ds, column)

    def drop_column(self, name):
        self.server.drop_column(self.ds, name)

    def retype_column(self, name, kind, convert):
        self.server.alter_column(self.ds, name, type=kind)

    def lengthen_column(self, name, size):
        self.server.alter_column(self.ds, name, max_length=size)

    def freeze(self):
        """PostgreSQL does this by itself to rows that have not changed for long."""
        self.server.vacuum_freeze(self.ds)

    def fail(self, kind, n=1, on="write"):
        if on == "read":
            n *= 3          # the client tries reads three times
        self.server.fail_next(kind, n, WRITE if on == "write" else READ)

    def heal(self):
        self.server.clear_faults()

    def client(self):
        level = "ADMIN" if self.level == "THROTTLED" else self.level
        self.server.unfinished_jobs = 10 if self.level == "THROTTLED" else 0
        client = Client(parse_connection(self.server.token_for(level), self.server.link),
                        UrllibTransport(), sleep=lambda seconds: None)
        real = client.write

        def write(sql):
            if self.before_write:
                hook, self.before_write = self.before_write, None
                hook()
            return real(sql)

        client.write = write
        return client

    @property
    def read_only(self):
        return self.server._datasets[self.ds].info.get("read_only", False)

    @read_only.setter
    def read_only(self, value):
        self.server.set_info(self.ds, read_only=value)

    @property
    def states(self):
        return self.server._datasets[self.ds].has_states

    @states.setter
    def states(self, value):
        self.server.no_states(self.ds)


class ServerSyncTest(SyncCases, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = TestServer(state_delay=0)
        cls.server.start()
        cls.addClassCleanup(cls.server.stop)
        cls.server.hang_seconds = 0.5

    def setUp(self):
        self.addCleanup(self.server.clear_faults)
        super().setUp()

    def make_world(self, rows, columns=COLUMNS):
        return ServerWorld(self.server, columns, rows)

    def sleep(self, seconds):
        time.sleep(0.1)

    def test_shapes_with_parts_and_heights(self):
        for kind, first, edited in (
                ("MULTIPOLYGON", "POLYGON((0 0,4 0,4 4,0 0))", "POLYGON((0 0,5 0,5 5,0 0))"),
                ("MULTILINESTRING", "LINESTRING(0 0,1 1)", "LINESTRING(0 0,2 2,3 1)"),
                ("POINTZ", "POINT Z (1 2 3)", "POINT Z (4 5 6)")):
            with self.subTest(kind=kind):
                columns = [{"name": "name", "type": "string"},
                           {"name": "shape", "type": "geometry", "geometry_type": kind}]
                world = self.make_world([{"amigo_id": key(1), "name": "a", "shape": first}], columns)
                checkout = self.check_out(world)
                registered = checkout._db.execute(
                    "SELECT geometry_type_name, z FROM gpkg_geometry_columns").fetchone()
                self.assertEqual(registered, (kind.rstrip("Z"), int(kind.endswith("Z"))))
                wkb = world.server.sql("SELECT ST_GeomFromText(%s, 4326) AS g", [edited])[0]["g"]
                self.change(checkout, 1, shape=geometry.ewkb_hex_to_gpkg(wkb))
                self.add(checkout, 2, name="b", shape=geometry.ewkb_hex_to_gpkg(wkb))
                result = sync.check_in(world.client(), checkout)
                self.assertEqual((result.added, result.edited, result.rejected), (1, 1, []))
                self.assertSynced(checkout, world)

    def test_other_projection(self):
        ds = self.server.create_dataset(
            "Utm", [{"name": "name", "type": "string"},
                    {"name": "geom", "type": "geometry", "geometry_type": "POINT"}],
            [{"amigo_id": key(n), "name": "p", "geom": "POINT(%d 7000000)" % (500000 + n * 100000)}
             for n in range(3)], srid=32719)
        world = ServerWorld.__new__(ServerWorld)
        world.server, world.ds, world.level, world.before_write = self.server, ds, "ADMIN", None
        checkout = self.check_out(world, bbox=(-69.5, -89, -68, 89))
        self.assertEqual(list(self.local(checkout)), [key(0)])
        self.assertEqual(checkout.meta["srid"], 32719)
        self.change(checkout, 0, geom=geometry.ewkb_hex_to_gpkg(
            self.server.sql("SELECT ST_GeomFromText('POINT(500001 7000001)', 32719) AS g")[0]["g"]))
        self.assertEqual(sync.check_in(world.client(), checkout).edited, 1)
        self.assertEqual(checkout.pending(), [])

    def test_table_without_geometry(self):
        world = self.make_world([{"amigo_id": key(1), "name": "a"}],
                                [{"name": "name", "type": "string"}])
        checkout = self.check_out(world, bbox=(0, 0, 1, 1))
        self.assertIsNone(checkout.meta["bbox"])
        self.change(checkout, 1, name="b")
        self.add(checkout, 2, name="c")
        result = sync.check_in(world.client(), checkout)
        self.assertEqual((result.added, result.edited), (1, 1))
        self.assertEqual({i: r["name"] for i, r in world.rows().items()},
                         {key(1): "b", key(2): "c"})

    def test_history_that_lags_behind(self):
        """The master state moves a second after a write."""
        checkout = self.check_out()
        self.addCleanup(setattr, self.server, "state_delay", 0)
        self.server.state_delay = 60
        self.world.update(key(1), name="theirs")
        self.assertFalse(sync.remote_changes(self.client, checkout))    # cannot know yet
        self.assertEqual(sync.get_updates(self.client, checkout).changed, 1)
        self.change(checkout, 2, name="mine")
        self.world.update(key(2), qty=50)       # not visible in the state either
        self.assertEqual(sync.check_in(self.client, checkout).edited, 1)
        self.server.settle()
        self.assertFalse(sync.remote_changes(self.client, checkout))
        self.assertEqual(checkout.meta["master_state"], self.server.master(self.world.ds))
        self.assertSynced(checkout)
        self.world.update(key(3), name="late")
        self.server.settle()
        self.assertEqual(sync.remote_changes(self.client, checkout).changed, 1)

    def test_frozen_rows(self):
        """PostgreSQL 9.3 gives all rows it freezes the same xmin."""
        self.world.freeze()
        checkout = self.check_out()
        self.assertEqual(len(set(checkout.versions().values())), 10)
        self.change(checkout, 1, name="mine")
        self.change(checkout, 2, name="mine")
        self.remove(checkout, 3)
        self.world.update(key(1), name="theirs")
        self.world.update(key(4), name="theirs")
        self.world.freeze()
        self.assertEqual(sync.remote_changes(self.client, checkout).changed, 2)
        result = sync.check_in(self.client, checkout)
        self.assertEqual((result.edited, result.deleted, result.conflicts), (1, 1, [key(1)]))
        self.assertEqual(self.world.rows()[key(1)]["name"], "theirs")
        sync.resolve(checkout, key(1), "mine")
        self.assertEqual(sync.check_in(self.client, checkout).edited, 1)
        self.assertSynced(checkout)

    def test_a_column_called_d(self):
        world = self.make_world([{"amigo_id": key(1), "d": "a"}], [{"name": "d", "type": "string"}])
        world.freeze()
        checkout = self.check_out(world)
        self.change(checkout, 1, d="b")
        self.assertEqual(sync.check_in(world.client(), checkout).edited, 1)

    def test_write_that_never_answers(self):
        checkout = self.check_out()
        self.change(checkout, 1, name="uno")
        self.world.fail("timeout")
        self.assertEqual(sync.check_in(self.client, checkout).edited, 1)
        self.assertSynced(checkout)

    def test_rows_that_must_have_a_value(self):
        columns = [dict(c) for c in COLUMNS]
        columns[1]["nullable"] = False
        world = self.make_world([sample(1), sample(2)], columns)
        checkout = self.check_out(world)
        self.change(checkout, 1, name=None)
        self.change(checkout, 2, name="ok")
        self.add(checkout, 3, qty=1)
        result = sync.check_in(world.client(), checkout)
        self.assertEqual((result.edited, {i for i, _ in result.rejected}), (1, {key(1), key(3)}))
        self.assertIn("name", result.rejected[0][1])

    def test_twenty_thousand_rows(self):
        count = 20000
        ds = self.server.create_dataset("Big", COLUMNS, [])
        self.server.sql(
            "INSERT INTO dataset_%d (amigo_id, name, qty, price, geom) SELECT lpad(to_hex(i), 32, "
            "'0'), 'Árbol ' || i, i, i / 7.0, ST_SetSRID(ST_MakePoint(i %%%% 180, i %%%% 90), 4326) "
            "FROM generate_series(1, %d) i".replace("%%%%", "%%") % (ds, count))
        world = ServerWorld.__new__(ServerWorld)
        world.server, world.ds, world.level, world.before_write = self.server, ds, "ADMIN", None
        client, times = world.client(), {}

        def timed(name, function, *args):
            asked, start = len(self.server.requests), time.perf_counter()
            out = function(*args)
            times[name] = (round(time.perf_counter() - start, 1),
                           len(self.server.requests) - asked)
            return out

        checkout = timed("check out", lambda: self.check_out(world))
        self.assertEqual(checkout.feature_count(), count)
        timed("nothing new", sync.get_updates, client, checkout)
        self.user(checkout, "UPDATE data SET qty = qty + 1 WHERE qty <= 5000",
                  "DELETE FROM data WHERE qty > 19500")
        self.assertEqual(timed("count", checkout.counts).total, 5500)
        self.server.sql("UPDATE dataset_%d SET note = 'x' WHERE qty > 19000" % ds)
        status = sync.remote_changes(client, checkout)
        self.assertEqual(status.changed, 1000)
        result = timed("get updates", sync.get_updates, client, checkout)
        self.assertEqual((result.changed, result.conflicts), (500, 500))
        for conflict in checkout.conflicts():
            sync.resolve(checkout, conflict.amigo_id, "mine")
        result = timed("check in", sync.check_in, client, checkout)
        self.assertEqual((result.edited, result.deleted), (5000, 500))
        self.assertSynced(checkout, world)
        print("\n20,000 rows (seconds, requests):", times)
        self.assertLess(times["check out"][0], 30)
        self.assertLess(times["check in"][0], 60)


if __name__ == "__main__":
    unittest.main()
