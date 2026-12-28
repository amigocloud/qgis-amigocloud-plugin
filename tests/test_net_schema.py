import math
import re
import unittest

from core import geometry
from core.errors import BadRequest, RowError
from core.schema import Column, Schema, diff_schema, to_literal, to_local, values_equal

ITEMS = [
    {"name": "amigo_id", "type": "string", "nullable": False, "default": "GENERATE_UUID",
     "auto_populate": True, "editable": False, "visible": False, "max_length": 32},
    {"name": "name", "type": "string", "nullable": True, "default": None, "editable": True,
     "visible": True, "max_length": 40, "alias": "Nombre"},
    {"name": "kind", "type": "integer", "nullable": False, "choices": [{"code": 1, "value": "A"}],
     "picklist": {"id": 3}},
    {"name": "seq", "type": "integer", "default": "SEQUENCE", "auto_populate": True},
    {"name": "changed", "type": "datetime", "auto_update": True},
    {"name": "sig", "type": "string", "custom_type": "signature_field"},
    {"name": "tags", "type": "string_array"},
    {"name": "odd", "type": "<not supported>"},
    {"name": "geom", "type": "geometry", "geometry_type": "MULTIPOLYGON"},
    {"name": "geom2", "type": "geometry", "geometry_type": "POINT"},
]


def col(type, **more):
    return Column("c", type, **more)


class SchemaTest(unittest.TestCase):
    def setUp(self):
        self.schema = Schema.from_api(ITEMS, "geom")

    def test_columns(self):
        s = self.schema
        self.assertEqual([c.name for c in s.data_columns],
                         ["name", "kind", "seq", "changed", "sig", "tags"])
        self.assertEqual(s.geometry.name, "geom")
        self.assertEqual([c.name for c in s.ignored], ["odd", "geom2"])
        self.assertEqual([c.name for c in s.columns if c.writable],
                         ["name", "kind", "geom", "geom2"])
        self.assertEqual(s.column("name").label, "Nombre")
        self.assertEqual(s.column("kind").label, "kind")
        self.assertIsNone(s.column("nope"))

    def test_geometry_choice(self):
        self.assertEqual(Schema.from_api(ITEMS, "geom2").geometry.name, "geom2")
        self.assertEqual(Schema.from_api(ITEMS, None).geometry.name, "geom")
        table = Schema.from_api(ITEMS[:3], None)
        self.assertIsNone(table.geometry)
        self.assertIsNone(table.geometry_column)

    def test_json(self):
        again = Schema.from_json(self.schema.to_json())
        self.assertEqual(again, self.schema)
        self.assertEqual(again.to_json(), self.schema.to_json())
        self.assertEqual(again.column("kind").raw["picklist"], {"id": 3})
        self.assertFalse(diff_schema(self.schema, again))

    def test_gpkg_types(self):
        self.assertEqual({c.name: c.gpkg_type for c in self.schema.columns}, {
            "amigo_id": "TEXT(32)", "name": "TEXT(40)", "kind": "MEDIUMINT", "seq": "MEDIUMINT",
            "changed": "DATETIME", "sig": "TEXT", "tags": "TEXT", "odd": "TEXT",
            "geom": "MULTIPOLYGON", "geom2": "POINT"})
        for type, want in (("boolean", "BOOLEAN"), ("bigint", "INTEGER"), ("float", "REAL"),
                           ("date", "DATE"), ("time", "TEXT")):
            self.assertEqual(col(type).gpkg_type, want)

    def test_diff(self):
        items = [dict(i) for i in ITEMS if i["name"] != "kind"]
        items[1]["max_length"] = 80
        items[2]["type"] = "bigint"
        items[7]["geometry_type"] = "multilinestring"
        items.append({"name": "new", "type": "float"})
        items.append({"name": "odd2", "type": "<not supported>"})
        diff = diff_schema(self.schema, Schema.from_api(items, "geom"))
        self.assertTrue(diff and diff.structural)
        self.assertEqual([c.name for c in diff.added], ["new"])
        self.assertEqual([c.name for c in diff.removed], ["kind"])
        self.assertEqual([(a.name, a.type, b.type) for a, b in diff.retyped],
                         [("seq", "integer", "bigint"), ("geom", "geometry", "geometry")])
        self.assertEqual([(a.name, b.max_length) for a, b in diff.changed_meta], [("name", 80)])

    def test_diff_meta_keys(self):
        for key, value in (("nullable", False), ("default", "x"), ("alias", "y"), ("visible", False),
                           ("editable", False), ("choices", [{"code": 1, "value": "z"}])):
            items = [dict(i) for i in ITEMS]
            items[1][key] = value
            diff = diff_schema(self.schema, Schema.from_api(items, "geom"))
            self.assertEqual(len(diff.changed_meta), 1, key)
            self.assertFalse(diff.structural)


class LocalValues(unittest.TestCase):
    def check(self, type, pairs):
        for value, want in pairs:
            with self.subTest(type=type, value=value):
                got = to_local(col(type), value)
                self.assertEqual((got, got.__class__), (want, want.__class__))

    def test_plain(self):
        self.check("boolean", [(True, 1), (False, 0), (None, None)])
        self.check("integer", [(5, 5), (-2147483648, -2147483648)])
        self.check("bigint", [(9223372036854775807, 9223372036854775807)])
        self.check("string", [("", ""), ("a'b", "a'b"), ("NaN", "NaN")])
        self.check("float", [(1, 1.0), (0.1, 0.1), (float("nan"), None), (float("inf"), None)])
        self.check("date", [("2026-12-24", "2026-12-24"), ("infinity", "infinity"),
                            ("2026/12/24", "2026-12-24")])
        self.check("time", [("01:02:03", "01:02:03"), ("01:02:03.500000", "01:02:03.5"),
                            ("1:02", "01:02:00"), ("24:00:00", "24:00:00")])
        self.check("string_array", [(["á", None], '["á", null]')])

    def test_datetimes(self):
        self.check("datetime", [
            ("2026-12-24 01:02:03.500000+00:00", "2026-12-24T01:02:03.500Z"),
            ("2026-12-24 01:02:03.999999+00:00", "2026-12-24T01:02:03.999Z"),
            ("2026-12-24T01:02:03Z", "2026-12-24T01:02:03.000Z"),
            ("2026-12-24T01:02:03.123Z", "2026-12-24T01:02:03.123Z"),
            ("2026-12-24T01:02:03", "2026-12-24T01:02:03.000Z"),
            ("2026/12/24 01:02:03+02", "2026-12-23T23:02:03.000Z"),
            ("2026-12-24T01:02:03.5-0530", "2026-12-24T06:32:03.500Z"),
            ("2026-12-24T01:02:03+05:45", "2026-12-23T19:17:03.000Z"),
            ("2026-12-24T01:02Z", "2026-12-24T01:02:00.000Z"),
            ("2026-12-24", "2026-12-24T00:00:00.000Z"),
            ("0099-01-02 03:04:05", "0099-01-02T03:04:05.000Z"),
            ("infinity", "infinity"), ("0044-03-15 00:00:00 BC", "0044-03-15 00:00:00 BC")])

    def test_equal(self):
        for type, a, b in (
                ("datetime", "2026-12-24T01:02:03.500Z", "2026-12-24T03:02:03.5+02:00"),
                ("float", 1, 1.0), ("float", 0.1 + 0.2, 0.3), ("float", 0.0, -0.0),
                ("float", None, float("nan")), ("boolean", True, 1),
                ("time", "01:02:00", "1:02"), ("string", None, None), ("bigint", 2 ** 60, 2 ** 60),
                ("string_array", '["a","b"]', '["a", "b"]')):
            self.assertTrue(values_equal(col(type), a, b), (type, a, b))
        for type, a, b in (
                ("string", "", None), ("string", "a", "a "), ("float", 0.3, 0.30000000000001),
                ("float", None, 0.0), ("bigint", 2 ** 60, 2 ** 60 + 1), ("integer", 0, None),
                ("datetime", "2026-12-24T01:02:03.500Z", "2026-12-24T01:02:03.501Z"),
                ("date", "2026-12-24", "nonsense")):
            self.assertFalse(values_equal(col(type), a, b), (type, a, b))

    def test_equal_geometry(self):
        line = "0102000020E610000002000000" + "00" * 32
        single = geometry.ewkb_hex_to_gpkg(line)
        multi = geometry.ewkb_hex_to_gpkg(geometry.to_multi(line))
        self.assertTrue(values_equal(col("geometry", geometry_type="MULTILINESTRING"), single, multi))
        self.assertFalse(values_equal(col("geometry", geometry_type="GEOMETRY"), single, multi))
        self.assertFalse(values_equal(col("geometry"), single, None))


def decode_e_string(literal):
    """What PostgreSQL reads from an E'...' literal."""
    match = re.fullmatch(r"E'((?:[^'\\]|''|\\.)*)'::text", literal, re.DOTALL)
    return re.sub(r"\\U([0-9A-F]{8})|\\u([0-9A-F]{4})|\\(n|\\)|('')", lambda m: (
        chr(int(m[1] or m[2], 16)) if m[1] or m[2] else
        "'" if m[4] else {"n": "\n", "\\": "\\"}[m[3]]), match[1])


class Literals(unittest.TestCase):
    def test_nulls_are_cast(self):
        for type, cast in (("boolean", "bool"), ("integer", "int4"), ("bigint", "int8"),
                           ("float", "float8"), ("string", "text"), ("date", "date"),
                           ("time", "time"), ("datetime", "timestamp"), ("geometry", "geometry")):
            self.assertEqual(to_literal(col(type), None), "NULL::" + cast)
        self.assertEqual(to_literal(col("float"), float("nan")), "NULL::float8")
        self.assertEqual(to_literal(col("float"), float("-inf")), "NULL::float8")

    def test_values(self):
        for type, value, want in (
                ("boolean", 1, "true::bool"), ("boolean", False, "false::bool"),
                ("integer", -2147483648, "'-2147483648'::int4"), ("integer", 5.0, "'5'::int4"),
                ("bigint", -2 ** 63, "'-9223372036854775808'::int8"),
                ("float", 0.1, "'0.1'::float8"), ("float", 5, "'5.0'::float8"),
                ("float", 5e-324, "'5e-324'::float8"),
                ("date", "2026-12-24", "'2026-12-24'::date"),
                ("time", "01:02:03.5", "'01:02:03.5'::time"),
                ("datetime", "2026-12-24T01:02:03+02:00", "'2026-12-23 23:02:03.000'::timestamp"),
                ("string", 12, "E'12'::text")):
            self.assertEqual(to_literal(col(type), value), want)

    def test_floats_are_exact(self):
        for value in (0.1 + 0.2, 1 / 3, 1.7976931348623157e308, -2.5e-300, 123456789.123456789):
            text = re.fullmatch(r"'(.*)'::float8", to_literal(col("float"), value))[1]
            self.assertEqual(float(text), value)

    def test_text(self):
        for text in ("", "it's", "''", "\\", "\\'", "a\\nb", "two\nlines\r\n\ttab", "Año – 東京",
                     "\U0001F600 emoji \U0001F468\u200D\U0001F469", "'; DROP TABLE x; --", "%s %% :x ?",
                     "\x01\x7f\x80\uffff"):
            literal = to_literal(col("string"), text)
            self.assertTrue(literal.isascii() and literal.isprintable(), literal)
            self.assertEqual(decode_e_string(literal), text)

    def test_rejected(self):
        for type, value in (
                ("string", "a\0b"), ("string", "\ud800"), ("integer", 2 ** 31), ("integer", 1.5),
                ("integer", "abc"), ("bigint", 2 ** 63), ("float", "abc"), ("boolean", "maybe"),
                ("date", "2026-02-30"), ("date", "x"), ("time", "25:00"), ("datetime", "today"),
                ("datetime", "0001-01-01T00:00:00+02:00"), ("geometry", b"rubbish"),
                ("string_array", "[]"), ("<not supported>", "1")):
            with self.subTest(type=type, value=value):
                with self.assertRaises(RowError) as caught:
                    to_literal(Column("c", type, alias="Height"), value)
                self.assertIsInstance(caught.exception, BadRequest)
                self.assertEqual(caught.exception.column, "c")
                self.assertIn("Height", caught.exception.message)

    def test_geometry(self):
        line = "0102000020E610000002000000" + "00" * 32
        blob = geometry.ewkb_hex_to_gpkg(line)
        self.assertEqual(to_literal(col("geometry", geometry_type="LINESTRING"), blob),
                         "'%s'::geometry" % line)
        self.assertEqual(to_literal(col("geometry", geometry_type="MULTILINESTRING"), blob),
                         "'%s'::geometry" % geometry.to_multi(line))
        self.assertIn("20110F0000", to_literal(col("geometry"), blob, srid=3857))
        no_srid = blob[:4] + bytes(4) + blob[8:]
        self.assertEqual(to_literal(col("geometry"), no_srid), "'%s'::geometry" % line)

    def test_huge_year(self):
        self.assertEqual(to_local(col("date"), "12026-01-01"), "12026-01-01")
        self.assertTrue(math.isfinite(to_local(col("float"), "1.5")))


if __name__ == "__main__":
    unittest.main()
