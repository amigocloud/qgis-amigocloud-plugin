import math
import os
import random
import sqlite3
import struct
import tempfile
import time
import unittest

from core import geometry as g

try:
    from osgeo import gdal, ogr, osr
    gdal.UseExceptions()
    osr.UseExceptions()
except ImportError:
    ogr = None

NAN = float("nan")


def ewkb(kind, body, order="<", srid=4326, z=False, m=False):
    code = kind | (0x80000000 if z else 0) | (0x40000000 if m else 0)
    head = b"\x01" if order == "<" else b"\x00"
    if srid is None:
        return head + struct.pack(order + "I", code) + body
    return head + struct.pack(order + "II", code | 0x20000000, srid) + body


def coords(points, order="<"):
    flat = [v for p in points for v in p]
    return struct.pack("%sI%dd" % (order, len(flat)), len(points), *flat)


def build(kind, order="<", z=False, m=False, srid=4326, seed=1):
    """One EWKB geometry of any type, with pseudo-random coordinates."""
    rnd = random.Random(seed)
    size = 2 + z + m

    def pt():
        return tuple(rnd.uniform(-170, 170) for _ in range(size))

    def count(n):
        return struct.pack(order + "I", n)

    def ring():
        first = pt()
        return coords([first, pt(), pt(), pt(), first], order)

    def make(kind, srid):
        if kind == 1:
            body = struct.pack("%s%dd" % (order, size), *pt())
        elif kind in (2, 8):
            body = coords([pt() for _ in range(3)], order)
        elif kind == 3:
            body = count(2) + ring() + ring()
        elif kind == 17:
            first = pt()
            body = count(1) + coords([first, pt(), pt(), first], order)
        else:
            parts = {4: [1, 1], 5: [2, 2], 6: [3, 3], 7: [1, 2, 3, 4, 7 if srid else 1],
                     9: [8, 2], 10: [8], 11: [2, 8], 12: [3, 10], 15: [3], 16: [17, 17]}[kind]
            body = count(len(parts)) + b"".join(make(k, None) for k in parts)
        return ewkb(kind, body, order, srid, z, m)

    return make(kind, srid)


ALL_KINDS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 15, 16, 17)
DIMS = ((False, False), (True, False), (False, True), (True, True))


class RoundTrip(unittest.TestCase):
    def test_every_type_dimension_and_byte_order(self):
        for kind in ALL_KINDS:
            for z, m in DIMS:
                with self.subTest(kind=kind, z=z, m=m):
                    little = build(kind, "<", z, m).hex().upper()
                    big = build(kind, ">", z, m).hex()
                    blob = g.ewkb_hex_to_gpkg(little)
                    self.assertEqual(g.gpkg_to_ewkb_hex(blob, 4326), little)
                    self.assertEqual(g.ewkb_hex_to_gpkg(big), blob)
                    self.assertEqual(g.srid_of(blob), 4326)
                    code = struct.unpack_from("<I", blob, 41)[0]
                    self.assertEqual(code, kind + 1000 * z + 2000 * m)

    def test_header(self):
        blob = g.ewkb_hex_to_gpkg(ewkb(2, coords([(3, 9), (-5, 7)])).hex())
        self.assertEqual(blob[:4], b"GP\x00\x03")
        self.assertEqual(struct.unpack_from("<i4d", blob, 4), (4326, -5, 3, 7, 9))
        self.assertEqual(g.envelope(blob), (-5, 7, 3, 9))

    def test_none(self):
        for value in (None, ""):
            self.assertIsNone(g.ewkb_hex_to_gpkg(value))
            self.assertIsNone(g.to_multi(value))
        self.assertIsNone(g.gpkg_to_ewkb_hex(None, 4326))
        self.assertIsNone(g.envelope(None))
        self.assertIsNone(g.canonical(None))
        self.assertTrue(g.is_empty(None))

    def test_empties(self):
        for z, m in DIMS:
            size = 2 + z + m
            for kind in ALL_KINDS:
                def empty(order):
                    body = (struct.pack("%s%dd" % (order, size), *[NAN] * size) if kind == 1
                            else struct.pack(order + "I", 0))
                    return ewkb(kind, body, order, 4326, z, m).hex().upper()
                for order in "<>":
                    with self.subTest(kind=kind, z=z, m=m, order=order):
                        blob = g.ewkb_hex_to_gpkg(empty(order))
                        self.assertEqual(blob[3], 0x11)
                        self.assertTrue(g.is_empty(blob))
                        self.assertIsNone(g.envelope(blob))
                        self.assertEqual(g.gpkg_to_ewkb_hex(blob, 4326), empty("<"))

    def test_foreign_headers(self):
        """Any header a GeoPackage writer may use, in both byte orders."""
        wkb = struct.pack("<BI3d", 1, 1001, 1.5, 2.5, 3.5)
        ours = g.ewkb_hex_to_gpkg(ewkb(1, struct.pack("<3d", 1.5, 2.5, 3.5), z=True).hex())
        for order, bit in (("<", 1), (">", 0)):
            for kind, env in ((0, ()), (1, (1.5, 1.5, 2.5, 2.5)),
                              (2, (1.5, 1.5, 2.5, 2.5, 3.5, 3.5)),
                              (3, (1.5, 1.5, 2.5, 2.5, 0, 0)),
                              (4, (1.5, 1.5, 2.5, 2.5, 3.5, 3.5, 0, 0))):
                blob = b"GP\0" + bytes([bit | kind << 1]) + struct.pack(
                    "%si%dd" % (order, len(env)), 3857, *env) + wkb
                self.assertEqual(g.envelope(blob), (1.5, 2.5, 1.5, 2.5))
                self.assertEqual(g.canonical(blob), g.canonical(ours))
                self.assertEqual(g.srid_of(blob), 3857)
                self.assertEqual(g.gpkg_to_ewkb_hex(blob, 4326), g.gpkg_to_ewkb_hex(ours, 4326))

    def test_canonical_tells_shapes_apart(self):
        a, b = (g.ewkb_hex_to_gpkg(build(6, seed=s).hex()) for s in (1, 2))
        self.assertNotEqual(g.canonical(a), g.canonical(b))
        flat, high = (g.ewkb_hex_to_gpkg(build(1, z=z).hex()) for z in (False, True))
        self.assertNotEqual(g.canonical(flat), g.canonical(high))

    def test_to_multi(self):
        for order in "<>":
            for z, m in DIMS:
                for single, multi in ((1, 4), (2, 5), (3, 6)):
                    part = build(single, order, z, m)
                    wrapped = g.to_multi(part.hex())
                    inner = build(single, "<", z, m, srid=None)
                    self.assertEqual(wrapped, ewkb(multi, struct.pack("<I", 1) + inner,
                                                   "<", 4326, z, m).hex().upper())
                    self.assertEqual(g.to_multi(wrapped), wrapped)
                    self.assertEqual(
                        g.canonical(g.ewkb_hex_to_gpkg(part.hex()), multi=True),
                        g.canonical(g.ewkb_hex_to_gpkg(wrapped)))
        empty = ewkb(3, struct.pack("<I", 0)).hex()
        self.assertEqual(g.to_multi(empty), ewkb(6, struct.pack("<I", 0)).hex().upper())

    def test_damaged(self):
        good = build(6)
        for cut in range(1, len(good)):
            with self.assertRaises(ValueError):
                g.ewkb_hex_to_gpkg(good[:cut].hex())
        for bad in ("zz", (good + b"x").hex(), "02" + good.hex()[2:],
                    ewkb(99, b"").hex(), ewkb(2, struct.pack("<I", 0xFFFFFFFF)).hex()):
            with self.assertRaises(ValueError):
                g.ewkb_hex_to_gpkg(bad)
        nested = b"".join(struct.pack("<BII", 1, 7, 1) for _ in range(5000))
        with self.assertRaises(ValueError):
            g.ewkb_hex_to_gpkg(nested.hex())
        for bad in (b"", b"GP", b"XX" + bytes(40), b"GP\0\x0f" + bytes(80)):
            with self.assertRaises(ValueError):
                g.canonical(bad)

    def test_nan_first_coordinate_does_not_spoil_bounds(self):
        blob = g.ewkb_hex_to_gpkg(ewkb(2, coords([(NAN, NAN), (1, 2), (3, 4)])).hex())
        self.assertEqual(g.envelope(blob), (1, 2, 3, 4))

    def test_speed(self):
        n = 100000
        ring = [(math.cos(i / n), math.sin(i / n)) for i in range(n)]
        for order in "<>":
            big = ewkb(3, struct.pack(order + "I", 1) + coords(ring, order), order).hex()
            started = time.perf_counter()
            blob = g.ewkb_hex_to_gpkg(big)
            g.gpkg_to_ewkb_hex(blob, 4326)
            g.canonical(blob)
            self.assertLess(time.perf_counter() - started, 1)
        points = [ewkb(1, struct.pack("<2d", i, i)).hex() for i in range(n)]
        started = time.perf_counter()
        for text in points:
            g.ewkb_hex_to_gpkg(text)
        self.assertLess(time.perf_counter() - started, 3)


@unittest.skipIf(ogr is None, "GDAL's Python module is not installed")
class AgainstGdal(unittest.TestCase):
    WKT = (
        "POINT (1.1 -2.2)", "POINT Z (1 2 3)", "POINT M (1 2 3)", "POINT ZM (1 2 3 4)",
        "LINESTRING (0 0,1.5 2.5,-3 4)", "LINESTRING Z (0 0 1,1 1 2)", "LINESTRING M (0 0 1,1 1 2)",
        "POLYGON ((0 0,9 0,9 9,0 0),(2 1,3 1,3 2,2 1))",
        "POLYGON ZM ((0 0 1 2,9 0 1 2,9 9 1 2,0 0 1 2))",
        "MULTIPOINT ((1 2),(3 4))", "MULTIPOINT Z ((1 2 3),(3 4 5))",
        "MULTILINESTRING ((0 0,1 1),(2 2,3 3,4 5))", "MULTIPOLYGON (((0 0,1 0,1 1,0 0)),((5 5,6 5,6 6,5 5)))",
        "MULTIPOLYGON Z (((0 0 1,1 0 1,1 1 1,0 0 1)))",
        "GEOMETRYCOLLECTION (POINT (1 2),LINESTRING (0 0,7 8),GEOMETRYCOLLECTION (POINT (-9 3)))",
        "CIRCULARSTRING (0 0,1 1,2 0)", "COMPOUNDCURVE ((0 0,1 1),CIRCULARSTRING (1 1,2 2,3 1))",
        "CURVEPOLYGON (CIRCULARSTRING (0 0,1 1,2 0,1 -1,0 0))", "MULTICURVE ((0 0,1 1))",
        "MULTISURFACE (((0 0,1 0,1 1,0 0)))", "TIN (((0 0,1 0,1 1,0 0)))",
        "POLYHEDRALSURFACE Z (((0 0 0,1 0 0,1 1 0,0 0 0)))",
        "POINT EMPTY", "POINT Z EMPTY", "LINESTRING EMPTY", "POLYGON EMPTY", "MULTIPOINT EMPTY",
        "MULTILINESTRING EMPTY", "MULTIPOLYGON EMPTY", "GEOMETRYCOLLECTION EMPTY",
    )

    def test_iso_wkb_both_ways(self):
        for wkt in self.WKT:
            geom = ogr.CreateGeometryFromWkt(wkt)
            for order in (ogr.wkbNDR, ogr.wkbXDR):
                with self.subTest(wkt=wkt, order=order):
                    iso = bytes(geom.ExportToIsoWkb(order))
                    header = b"GP\0\x01" + struct.pack("<i", 4326)
                    hexed = g.gpkg_to_ewkb_hex(header + iso, 4326)
                    blob = g.ewkb_hex_to_gpkg(hexed)
                    back = ogr.CreateGeometryFromWkb(blob[8 if g.is_empty(blob) else 40:])
                    self.assertEqual(back.ExportToIsoWkt(), geom.ExportToIsoWkt())
                    self.assertEqual(g.is_empty(blob), geom.IsEmpty())
                    if not geom.IsEmpty():
                        x0, x1, y0, y1 = geom.GetEnvelope()
                        box = g.envelope(blob)
                        if "CIRCULAR" not in wkt:    # GDAL measures the arc itself
                            self.assertEqual(box, (x0, y0, x1, y1))

    def test_rtree_triggers_of_a_gdal_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "t.gpkg")
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            source = ogr.GetDriverByName("GPKG").CreateDataSource(path)
            layer = source.CreateLayer("data", srs, ogr.wkbMultiLineString,
                                       ["GEOMETRY_NAME=geom", "FID=fid", "SPATIAL_INDEX=YES"])
            layer.CreateFeature(ogr.Feature(layer.GetLayerDefn()))
            del layer, source

            conn = sqlite3.connect(path)
            g.register_sqlite_functions(conn)
            shape = g.ewkb_hex_to_gpkg(build(5).hex())
            other = g.ewkb_hex_to_gpkg(build(5, seed=9).hex())
            empty = g.ewkb_hex_to_gpkg(ewkb(5, struct.pack("<I", 0)).hex())
            insert = "INSERT INTO data(fid, geom) VALUES (?,?)"
            conn.executemany(insert, [(10, shape), (11, None), (12, empty)])

            def index():
                return [row[0] for row in conn.execute("SELECT id FROM rtree_data_geom ORDER BY id")]
            self.assertEqual(index(), [10])
            box = conn.execute("SELECT minx,miny,maxx,maxy FROM rtree_data_geom").fetchone()
            for got, want in zip(box, g.envelope(shape)):
                self.assertAlmostEqual(got, want, 3)
            conn.execute("UPDATE data SET geom=? WHERE fid=12", (other,))
            conn.execute("UPDATE data SET geom=NULL WHERE fid=10")
            self.assertEqual(index(), [12])
            conn.execute("DELETE FROM data WHERE fid=12")
            self.assertEqual(index(), [])
            conn.executemany(insert, [(20, shape), (21, other)])
            conn.commit()
            conn.close()

            source = ogr.Open(path)
            layer = source.GetLayer(0)
            wanted = ogr.CreateGeometryFromWkb(shape[40:])
            feature = layer.GetFeature(20)
            self.assertTrue(feature.GetGeometryRef().Equals(wanted))
            x0, y0, x1, y1 = g.envelope(shape)
            layer.SetSpatialFilterRect(x0, y0, x1, y1)
            self.assertIn(20, [f.GetFID() for f in layer])
            del feature, layer, source

    def test_reads_what_gdal_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "t.gpkg")
            gdal.PushErrorHandler("CPLQuietErrorHandler")    # TIN is not a standard type
            self.addCleanup(gdal.PopErrorHandler)
            source = ogr.GetDriverByName("GPKG").CreateDataSource(path)
            layer = source.CreateLayer("data", None, ogr.wkbUnknown, ["GEOMETRY_NAME=geom"])
            for wkt in self.WKT:
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
                layer.CreateFeature(feature)
            del layer, source
            conn = sqlite3.connect(path)
            blobs = [row[0] for row in conn.execute("SELECT geom FROM data ORDER BY fid")]
            conn.close()
        for wkt, blob in zip(self.WKT, blobs):
            with self.subTest(wkt=wkt):
                again = g.ewkb_hex_to_gpkg(g.gpkg_to_ewkb_hex(blob, 4326))
                self.assertEqual(g.canonical(again), g.canonical(blob))
                self.assertEqual(g.is_empty(blob), "EMPTY" in wkt)


class SqliteFunctions(unittest.TestCase):
    def test_null_and_garbage(self):
        conn = sqlite3.connect(":memory:")
        g.register_sqlite_functions(conn)
        for name in ("ST_IsEmpty", "ST_MinX", "ST_MaxX", "ST_MinY", "ST_MaxY"):
            for value in (None, b"rubbish", "text", 5):
                self.assertEqual(conn.execute("SELECT %s(?)" % name, (value,)).fetchone(), (None,))
        conn.execute("CREATE TABLE t(g)")
        conn.execute("CREATE INDEX i ON t(ST_MinX(g))")     # needs deterministic functions
        conn.close()


if __name__ == "__main__":
    unittest.main()
