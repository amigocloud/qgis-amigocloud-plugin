"""The client and the generated SQL against the test API on real PostgreSQL."""
import unittest

from core import geometry, sqlgen
from core.api import Client, UrllibTransport
from core.errors import (AuthError, BadRequest, NetworkError, NotFound, PermissionDenied,
                         ServerError, Throttled)
from core.links import parse_connection
from core.schema import DEFAULT, to_literal, to_local, values_equal

try:
    from tests.server import TestServer
except ImportError as problem:
    TestServer = None
    reason = str(problem)

SCHEMA = [
    {"name": "txt", "type": "string"},
    {"name": "ok", "type": "boolean"},
    {"name": "n", "type": "integer"},
    {"name": "big", "type": "bigint"},
    {"name": "f", "type": "float"},
    {"name": "d", "type": "date"},
    {"name": "t", "type": "time"},
    {"name": "at", "type": "datetime"},
    {"name": "tags", "type": "string_array"},
    {"name": "changed", "type": "datetime", "auto_update": True},
    {"name": "geom", "type": "geometry", "geometry_type": "MULTILINESTRING"},
]
LINE = "0102000020E610000002000000" + "00" * 16 + "000000000000F03F" * 2
SHAPE = geometry.ewkb_hex_to_gpkg(LINE)
ROWS = [
    ["it's \\ a \"test\"\n\ttab; -- %s", 1, -2147483648, 2 ** 63 - 1, 0.1 + 0.2, "2026-12-24",
     "01:02:03.5", "2026-12-24T01:02:03.456Z", SHAPE],
    ["Año 東京 \U0001F600\U0001F468\u200D\U0001F469 \u0301", 0, 2147483647, -2 ** 63, 5e-324, "0001-01-01",
     "23:59:59.999999", "1969-12-31T23:59:59.999Z", SHAPE],
    ["", None, None, None, -1.2345678901234567e300, None, None, None, None],
    [None] * 9,
    ["\x01\x7f\uffff", 1, 0, 0, -0.0, "9999-12-31", "00:00:00", "9999-12-31T23:59:59.999Z",
     geometry.ewkb_hex_to_gpkg("0102000020E610000000000000")],
]
IDS = ["%032x" % (n + 1) for n in range(len(ROWS))]


@unittest.skipIf(TestServer is None, "no test server")
class LiveSql(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = TestServer(state_delay=0)
        cls.s.start()
        cls.addClassCleanup(cls.s.stop)

    def setUp(self):
        self.addCleanup(self.s.clear_faults)

    def client(self, token=None, link=None):
        return Client(parse_connection(token or self.s.token, link or self.s.link),
                      UrllibTransport(), sleep=lambda seconds: None)

    def dataset(self, schema=SCHEMA, rows=(), **info):
        ds = self.s.create_dataset("Test", schema, rows, **info)
        return ds, self.client().schema(ds, "geom")

    def test_every_value_survives_insert_update_and_reading(self):
        ds, schema = self.dataset()
        client = self.client()
        cols = [c for c in schema.data_columns if c.writable] + [schema.geometry]
        self.assertEqual(len(cols), 9)
        rows = [(i, None, [to_literal(c, v) for c, v in zip(cols, row)])
                for i, row in zip(IDS, ROWS)]
        saved = client.write(sqlgen.insert_rows(ds, cols, rows))
        self.assertEqual([r["amigo_id"] for r in saved], IDS)
        versions = {r["amigo_id"]: r["_v"] for r in saved}

        def check(expected):
            got = client.select(sqlgen.select_page(ds, schema.data_columns, "geom"))
            self.assertEqual([r["amigo_id"] for r in got], IDS)
            for row, want in zip(got, expected):
                self.assertEqual(row["_v"], versions[row["amigo_id"]])
                for col, value in zip(cols, want):
                    local = to_local(col, row[col.name])
                    self.assertTrue(values_equal(col, local, value), (col.name, local, value))
                    if col.type not in ("geometry", "time", "float"):
                        self.assertEqual(local, value, col.name)

        check(ROWS)
        exact = self.s.sql("SELECT count(*) AS n FROM dataset_%d WHERE f=%r" % (ds, 0.1 + 0.2))
        self.assertEqual(exact, [{"n": 1}])     # stored exactly, although read as 0.3
        turned = ROWS[1:] + ROWS[:1]        # every row gets another row's values
        changed = [c for c in schema.columns if c.name == "changed"]
        saved = client.write(sqlgen.update_rows(ds, cols + changed, [
            (i, versions[i], [to_literal(c, v) for c, v in zip(cols, row)] + [DEFAULT])
            for i, row in zip(IDS, turned)]))
        self.assertEqual(len(saved), len(IDS))
        for row in saved:
            self.assertNotEqual(row["_v"], versions[row["amigo_id"]])
            versions[row["amigo_id"]] = row["_v"]
        check(turned)

    def test_every_character_reaches_the_server(self):
        ds, schema = self.dataset([{"name": "txt", "type": "string"}])
        text = "".join(map(chr, range(1, 0x300))) + "\ud7ff\ue000\ufffe\uffff\U00010000\U0010ffff"
        self.client().write(sqlgen.insert_rows(
            ds, ["txt"], [(IDS[0], None, [to_literal(schema.column("txt"), text)])]))
        self.assertEqual(self.s.sql("SELECT txt FROM dataset_%d" % ds), [{"txt": text}])

    def test_geometry_against_postgis(self):
        """PostGIS's own EWKB, in both byte orders, and what it reads from ours."""
        shapes = ("POINT(1.5 -2)", "POINT Z (1 2 3)", "POINT M (1 2 3)", "POINT ZM (1 2 3 4)",
                  "LINESTRING(0 0,1 1)", "LINESTRING Z (0 0 5,1 1 6)", "LINESTRING M (0 0 5,1 1 6)",
                  "POLYGON((0 0,9 0,9 9,0 0),(2 1,3 1,3 2,2 1))",
                  "POLYGON ZM ((0 0 1 2,9 0 1 2,9 9 1 2,0 0 1 2))",
                  "MULTIPOINT(1 2,3 4)", "MULTIPOINT Z (1 2 3,3 4 5)",
                  "MULTILINESTRING M ((0 0 1,1 1 2),(2 2 3,3 3 4))",
                  "MULTIPOLYGON Z (((0 0 1,1 0 1,1 1 1,0 0 1)))",
                  "GEOMETRYCOLLECTION Z (POINT Z (1 2 3),LINESTRING Z (0 0 1,7 8 2))",
                  "CIRCULARSTRING(0 0,1 1,2 0)",
                  "CURVEPOLYGON(CIRCULARSTRING(0 0,1 1,2 0,1 -1,0 0))",
                  "TIN(((0 0,1 0,1 1,0 0)))", "POLYHEDRALSURFACE Z (((0 0 0,1 0 0,1 1 0,0 0 0)))",
                  "POINT EMPTY", "POINT Z EMPTY", "LINESTRING EMPTY", "POLYGON ZM EMPTY",
                  "MULTIPOINT EMPTY", "MULTIPOLYGON EMPTY", "GEOMETRYCOLLECTION EMPTY")
        for wkt in shapes:
            with self.subTest(wkt=wkt):
                row, = self.s.sql(
                    "SELECT ST_AsHexEWKB(g,'NDR') AS ndr, ST_AsHexEWKB(g,'XDR') AS xdr, "
                    "ST_AsEWKT(g) AS wkt, ST_AsEWKT(ST_Multi(g)) AS multi, g::text AS hex, "
                    "ST_XMin(g) AS x0, ST_YMin(g) AS y0, ST_XMax(g) AS x1, ST_YMax(g) AS y1 "
                    "FROM (SELECT ST_GeomFromEWKT(%s) AS g) s", ("SRID=4326;" + wkt,))
                blob = geometry.ewkb_hex_to_gpkg(row["ndr"])
                self.assertEqual(geometry.ewkb_hex_to_gpkg(row["xdr"]), blob)
                self.assertEqual(geometry.ewkb_hex_to_gpkg(row["hex"]), blob)
                ours = geometry.gpkg_to_ewkb_hex(blob, 4326)
                if "EMPTY" not in wkt:
                    self.assertEqual(ours, row["ndr"])
                    if "CIRCULAR" not in wkt:       # PostGIS measures the arc itself
                        self.assertEqual(geometry.envelope(blob),
                                         (row["x0"], row["y0"], row["x1"], row["y1"]))
                self.assertEqual(geometry.is_empty(blob), "EMPTY" in wkt)
                back, = self.s.sql("SELECT ST_AsEWKT(%s::geometry) AS wkt", (ours,))
                self.assertEqual(back["wkt"], row["wkt"])
                if wkt.split("(")[0].split(" ")[0] in ("POINT", "LINESTRING", "POLYGON"):
                    back, = self.s.sql("SELECT ST_AsEWKT(%s::geometry) AS wkt",
                                       (geometry.to_multi(ours),))
                    self.assertEqual(back["wkt"], row["multi"])

    def test_null_first_row_keeps_types(self):
        ds, schema = self.dataset(rows=[{"amigo_id": i} for i in IDS[:2]])
        client = self.client()
        versions = client.select(sqlgen.versions(ds, IDS[:2]))
        cols = [c for c in schema.columns if c.writable]
        rows = [(r["amigo_id"], r["_v"], [to_literal(c, None) for c in cols]) for r in versions]
        rows[1][2][:] = [to_literal(c, v) for c, v in zip(cols, ROWS[0])]
        self.assertEqual(len(client.write(sqlgen.update_rows(ds, cols, rows))), 2)

    def test_guards(self):
        ds, _ = self.dataset(rows=[{"amigo_id": i, "n": 1} for i in IDS[:3]])
        client = self.client()
        old = {r["amigo_id"]: r["_v"] for r in client.select(sqlgen.versions(ds, IDS))}
        self.s.sql("UPDATE dataset_%d SET n=9 WHERE amigo_id='%s'" % (ds, IDS[0]))
        saved = client.write(sqlgen.update_rows(
            ds, ["n"], [(i, old[i], ["'5'::int4"]) for i in IDS[:2]]))
        self.assertEqual([r["amigo_id"] for r in saved], [IDS[1]])
        gone = client.write(sqlgen.delete_rows(ds, [(i, old[i]) for i in IDS[:3]]))
        self.assertEqual([r["amigo_id"] for r in gone], [IDS[2]])
        self.assertEqual(self.s.sql("SELECT n FROM dataset_%d ORDER BY n" % ds), [{"n": 5}, {"n": 9}])

    def test_pages_manifest_and_chunks(self):
        ids = ["%032x" % (n * 7919) for n in range(1, 2502)]
        ds, schema = self.dataset(rows=[
            {"amigo_id": i, "n": k, "geom": "LINESTRING(%f 0,%f 1)" % (k / 100, k / 100)}
            for k, i in enumerate(ids)])
        client = self.client()
        cols = schema.data_columns
        got, last = [], None
        while True:
            page = client.select(sqlgen.select_page(ds, cols, "geom", last, 1000))
            got += [r["amigo_id"] for r in page]
            if len(page) < 1000:
                break
            last = page[-1]["amigo_id"]
        self.assertEqual(got, ids)

        everything = client.select("SELECT amigo_id FROM dataset_%d ORDER BY amigo_id" % ds)
        self.assertEqual([r["amigo_id"] for r in everything], ids)       # over the 1000 cap

        first, = client.select(sqlgen.manifest(ds, None, 2000))
        rest, = client.select(sqlgen.manifest(ds, first["m"].split(",")[-1].split(" ")[0], 2000))
        self.assertEqual((first["n"], rest["n"]), (2000, 501))
        pairs = [p.split(" ") for p in (first["m"] + "," + rest["m"]).split(",")]
        self.assertEqual([p[0] for p in pairs], ids)
        end, = client.select(sqlgen.manifest(ds, ids[-1]))
        self.assertEqual((end["m"], end["n"]), (None, 0))

        seen = []
        for part in sqlgen.chunk_ids(ids, lambda p: sqlgen.versions(ds, p)):
            seen += client.select(sqlgen.versions(ds, part))
        self.assertEqual(sorted(([r["amigo_id"], r["_v"]] for r in seen)), pairs)

        box = (4.995, -1, 9.995, 2)          # k = 500..999
        srid, = client.select(sqlgen.srid(ds, "geom"))
        self.assertEqual(srid["srid"], 4326)
        self.assertEqual(client.select(sqlgen.count(ds, "geom", box, 4326)), [{"n": 500}])
        self.assertEqual(client.select(sqlgen.manifest(ds, None, 5000, "geom", box, 4326))[0]["n"], 500)
        self.assertEqual(len(client.select(
            sqlgen.select_page(ds, cols, "geom", None, 1000, box, 4326))), 500)

    def test_whole_world_in_a_projected_dataset(self):
        ds, _ = self.dataset([{"name": "geom", "type": "geometry"}],
                             [{"geom": "POINT(500000 4000000)"}], srid=3857)
        client = self.client()
        srid = client.select(sqlgen.srid(ds, "geom"))[0]["srid"]
        self.assertEqual(srid, 3857)
        for box, n in (((-400, -100, 400, 100), 1), ((4, 33, 5, 34), 1), ((5, 33, 6, 34), 0)):
            self.assertEqual(client.select(sqlgen.count(ds, "geom", box, srid)), [{"n": n}], box)

    def test_wide_dataset(self):
        ds, schema = self.dataset(
            [{"name": "a_rather_long_column_name_%d" % i, "type": "integer"} for i in range(150)],
            [{"amigo_id": IDS[0], "a_rather_long_column_name_149": 7}])
        row, = self.client().select(sqlgen.select_ids(ds, schema.data_columns, None, IDS[:1]))
        self.assertEqual(row["a_rather_long_column_name_149"], 7)
        self.assertTrue(row["_v"].isdigit())

    def test_lists_and_details(self):
        ds, _ = self.dataset(rows=[{"n": 1}])
        for n in range(25):                  # more than one page
            self.s.create_dataset("D%d" % n, SCHEMA[:1])
        hidden = self.s.create_dataset("hidden", SCHEMA[:1], visible=False)
        client = self.client()
        listed = {d.id: d for d in client.datasets()}
        self.assertGreaterEqual(len(listed), 26)
        self.assertNotIn(hidden, listed)
        self.assertEqual(listed[ds].geometry_column, "geom")
        info = client.dataset(ds)
        self.assertEqual((info.feature_count, info.name), (1, "Test"))
        self.assertEqual(info.schema_hash, listed[ds].schema_hash)
        self.assertEqual(client.master(ds), info.master_state)
        self.assertEqual(client.style(ds)[0]["type"], "line")
        self.assertEqual(client.permission(), "ADMIN")
        if info.preview_image:
            self.assertTrue(client.image(info.preview_image).startswith(b"\x89PNG"))

    def test_identity(self):
        me = self.client().whoami()
        self.assertEqual((me.kind, me.label), ("project", "Test project"))
        user = self.client(self.s.user_token)
        self.assertEqual((user.whoami().kind, user.whoami().email), ("user", "tester@example.com"))
        self.assertEqual(sorted(p.id for p in user.projects()),
                         [self.s.project_id, self.s.project_id + 1])

    def test_refusals(self):
        ds, _ = self.dataset(rows=[{"amigo_id": IDS[0], "n": 1}])
        with self.assertRaises(AuthError):
            self.client("A:" + "z" * 38).datasets()
        with self.assertRaises(NotFound):
            self.client().dataset(1)
        with self.assertRaises(PermissionDenied):
            self.client(self.s.token_for("READ")).write(sqlgen.insert_rows(ds, [], [(IDS[1], None, [])]))
        with self.assertRaises(BadRequest) as caught:
            self.client().write(sqlgen.insert_rows(ds, [], [(IDS[0], None, [])]))
        self.assertIn("duplicate key", caught.exception.detail)
        with self.assertRaises(PermissionDenied):
            self.client().select("SELECT 1 FROM pg_class")

    def test_faults(self):
        ds, _ = self.dataset(rows=[{"amigo_id": IDS[0], "n": 1}])
        client = self.client()
        self.s.fail_next("500_before", n=2)
        self.assertEqual(client.select(sqlgen.count(ds)), [{"n": 1}])
        for kind, error, saved in (("500_before", ServerError, False), ("429", Throttled, False),
                                   ("500_after_commit", ServerError, True),
                                   ("drop_connection", NetworkError, True)):
            self.s.sql("UPDATE dataset_%d SET n=0" % ds)
            version, = client.select(sqlgen.versions(ds, IDS[:1]))
            self.s.requests.clear()
            self.s.fail_next(kind)
            with self.assertRaises(error):
                client.write(sqlgen.update_rows(ds, ["n"], [(IDS[0], version["_v"], ["'5'::int4"])]))
            self.assertEqual(len(self.s.requests), 1)           # sent once
            self.assertEqual(self.s.sql("SELECT n FROM dataset_%d" % ds), [{"n": 5 if saved else 0}])

    def test_add_column(self):
        ds, _ = self.dataset()
        client = self.client()
        self.s.unfinished_jobs = 10
        with self.assertRaises(Throttled):
            client.add_column(ds, {"name": "height", "type": "float"})
        self.s.unfinished_jobs = 0
        self.assertTrue(client.add_column(ds, {"name": "height", "type": "float"}))
        for _ in range(100):
            if client.schema(ds).column("height"):
                break
            self.s.stopping.wait(0.1)
        self.assertEqual(client.schema(ds).column("height").type, "float")


if __name__ == "__main__":
    unittest.main()
