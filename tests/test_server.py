"""The test API server behaves like the documented API."""
import http.client
import json
import os
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from tests.server import TestServer
from tests.server import sqltext

POINTS = [
    {"name": "name", "type": "string", "max_length": 10},
    {"name": "n", "type": "integer"},
    {"name": "geom", "type": "geometry", "geometry_type": "POINT"},
]


class SqlTextTest(unittest.TestCase):
    def verb(self, sql):
        return sqltext.main_verb(sqltext.skeleton(sql))

    def test_verbs(self):
        self.assertEqual(self.verb("  select 1"), "SELECT")
        self.assertEqual(self.verb("/* delete */ -- update\nINSERT INTO x"), "INSERT")
        self.assertEqual(self.verb("WITH v AS (SELECT ')' AS a) UPDATE d SET a=1"), "UPDATE")
        self.assertEqual(self.verb("WITH v AS (DELETE FROM d RETURNING 1) SELECT 1"), "SELECT")
        self.assertEqual(self.verb(""), "")

    def test_statements(self):
        for sql, count in [("SELECT ';'", 1), ("SELECT 1; ", 1), ("SELECT 1; SELECT 2", 2),
                           (r"SELECT E'\'; x', 'it''s;'", 1), ('SELECT 1 AS "a;b"', 1),
                           (r"SELECT 'c:\'; SELECT 2", 2)]:
            self.assertEqual(sqltext.statement_count(sqltext.skeleton(sql)), count, sql)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.s = TestServer(state_delay=0.3)
        self.s.start()
        self.addCleanup(self.s.stop)
        self.root = "/projects/%d" % self.s.project_id

    # -- helpers
    def call(self, path, params=None, body=None, token=None, timeout=10, form=False):
        """(status, parsed body)"""
        query = urlencode(dict(params or {}, token=token or self.s.token), quote_via=quote)
        url = path if path.startswith("http") else "%s/api/v1%s?%s" % (self.s.url, path, query)
        data, headers = None, {}
        if body is not None:
            data = urlencode(body).encode() if form else json.dumps(body).encode()
            headers = {} if form else {"Content-Type": "application/json"}
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, data, headers), timeout=timeout) as reply:
                status, raw = reply.status, reply.read()
        except urllib.error.HTTPError as exc:
            with exc:
                status, raw = exc.code, exc.read()
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, raw

    def select(self, sql, token=None, **params):
        return self.call(self.root + "/sql", dict(params, query=sql), token=token)

    def write(self, sql, token=None, **more):
        return self.call(self.root + "/sql", body=dict(more, query=sql), token=token)

    def points(self, n=3, **info):
        rows = [{"amigo_id": "%032x" % i, "name": "p%d" % i, "n": i,
                 "geom": "POINT(%d %d)" % (i, -i)} for i in range(1, n + 1)]
        return self.s.create_dataset("Points", POINTS, rows, **info)

    def submit(self, ds, action, item, token=None, entity=None):
        change = {"type": "DDL", "action": action, "entity": entity or "dataset_%d" % ds,
                  "parent": None, "data": [item]}
        return self.call("%s/datasets/%d/submit_change" % (self.root, ds),
                         body={"change": json.dumps(change)}, token=token)

    def column_names(self, ds):
        reply = self.call("%s/datasets/%d/schema" % (self.root, ds))[1]
        return [c["name"] for c in reply["schema"]]

    def wait_for(self, check, seconds=5):
        deadline = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), deadline, "waited too long")
            time.sleep(0.02)

    # -- tokens
    def test_project_token(self):
        status, body = self.call("/me")
        self.assertEqual((status, body["error_code"]), (401, "project_token_limit"))
        self.assertEqual(self.call("/me/projects")[0], 401)
        self.assertEqual(self.call(self.root)[1]["name"], "Test project")
        self.assertEqual(self.call("/projects/%d" % (self.s.project_id + 1))[0], 403)
        self.assertEqual(self.call(self.root, token="A:" + "x" * 38)[0], 401)
        self.assertRegex(self.s.token, r"^A:\w{38}$")

    def test_token_only_counts_in_the_query_string(self):
        status, _ = self.call("%s/api/v1%s/sql" % (self.s.url, self.root),
                              body={"token": self.s.token, "query": "SELECT 1"})
        self.assertEqual(status, 401)

    def test_user_token(self):
        token = self.s.user_token
        self.assertEqual(self.call("/me", token=token)[1]["email"], "tester@example.com")
        body = self.call("/me/projects", token=token)[1]
        self.assertEqual([p["id"] for p in body["results"]],
                         [self.s.project_id, self.s.project_id + 1])
        self.s.page_size = 1
        body = self.call("/me/projects", token=token)[1]
        self.assertEqual(self.call(body["next"])[1]["results"][0]["name"], "Second project")

    def test_permissions(self):
        ds = self.points()
        insert = "INSERT INTO dataset_%d (n) VALUES (9)" % ds
        update = "UPDATE dataset_%d SET n=0 WHERE n=1" % ds
        for level, expected in [("READ", (403, 403)), ("COLLECT", (200, 403)),
                                ("EDIT", (200, 200)), ("ADMIN", (200, 200))]:
            token = self.s.token_for(level)
            body = self.call(self.root + "/my_permission_level", token=token)[1]
            self.assertEqual(body, {"permission_level": level, "project_id": self.s.project_id})
            self.assertEqual(self.select("SELECT 1 AS a", token=token)[0], 200)
            got = self.write(insert, token)[0], self.write(update, token)[0]
            self.assertEqual(got, expected, level)

    # -- datasets
    def test_dataset_list_pages_and_next_contains_token(self):
        ids = [self.s.create_dataset("d%d" % i, POINTS) for i in range(5)]
        self.s.page_size = 2
        found, url, pages = [], self.root + "/datasets", 0
        while url:
            _, body = self.call(url, {"summary": ""})
            self.assertEqual(body["count"], 5)
            found += [d["id"] for d in body["results"]]
            url, pages = body["next"], pages + 1
            if url:
                self.assertIn(quote(self.s.token), url)
                self.assertIn("summary=", url)
        self.assertEqual((found, pages), (ids, 3))

    def test_dataset_fields(self):
        ds = self.points(read_only=True)
        empty = self.s.create_dataset("t", [{"name": "a", "type": "string"}], visible=False)
        first, second = self.call(self.root + "/datasets", {"summary": ""})[1]["results"]
        self.assertEqual(first["boundingbox"], "1.0 -3.0,3.0 -1.0")
        self.assertEqual(first["table_name"], "dataset_%d" % ds)
        self.assertEqual((first["wkt_geo_type"], first["geometry_column"], first["display_field"],
                          first["read_only"], first["visible"]), ("POINT", "geom", "name", True, True))
        self.assertNotIn("feature_count", first)
        self.assertEqual((second["id"], second["boundingbox"], second["geometry_column"],
                          second["visible"]), (empty, "", None, False))
        detail = self.call("%s/datasets/%d" % (self.root, ds))[1]
        self.assertEqual(detail["feature_count"], 3)
        self.assertEqual(detail["schema_hash"], first["schema_hash"])
        image = self.call(first["preview_image"])[1]
        self.assertTrue(image.startswith(b"\x89PNG"))
        style = self.call("%s/datasets/%d/style" % (self.root, ds))[1]["style"]
        self.assertEqual(style[0]["type"], "point")
        self.s.delete_dataset(ds)
        self.assertEqual(self.call("%s/datasets/%d" % (self.root, ds))[0], 404)

    def test_schema(self):
        ds = self.points()
        columns = {c["name"]: c for c in
                   self.call("%s/datasets/%d/schema" % (self.root, ds))[1]["schema"]}
        self.assertEqual(columns["amigo_id"]["default"], "GENERATE_UUID")
        self.assertFalse(columns["amigo_id"]["editable"])
        self.assertEqual(columns["geom"]["geometry_type"], "POINT")
        self.assertEqual(columns["name"]["max_length"], 10)

    # -- SQL
    def test_select_limits(self):
        ds = self.points(1200)
        sql = "SELECT n FROM dataset_%d ORDER BY n" % ds
        body = self.select(sql)[1]
        self.assertEqual((len(body["data"]), body["limit"], body["count"]), (100, 100, 1200))
        self.assertEqual(body["columns"], [{"name": "n", "type": "integer"}])
        self.assertEqual(body["query"], sql)
        self.assertEqual(len(self.select(sql, limit=1000)[1]["data"]), 1000)
        self.assertEqual(len(self.select(sql, limit=1001)[1]["data"]), 100)
        body = self.select(sql, limit=1000)[1]
        self.assertIn(quote(self.s.token), body["next"])
        body = self.call(body["next"])[1]
        self.assertEqual((len(body["data"]), body["data"][0]["n"], body["next"]), (200, 1001, None))

    def test_values(self):
        schema = [{"name": "c%d" % i, "type": t} for i, t in enumerate((
            "boolean", "integer", "bigint", "float", "string", "date", "time", "datetime",
            "integer_array", "string_array", "float_array", "datetime_array"))]
        schema.append({"name": "g", "type": "geometry", "geometry_type": "MULTILINESTRING"})
        row = {"c0": True, "c1": 1, "c2": 2 ** 40, "c3": 0.1, "c4": "ñ 😀", "c5": "2026-12-24",
               "c6": "01:02:03", "c7": "2026-12-24 01:02:03.5", "c8": [1, 2], "c9": ["a"],
               "c10": [0.5], "c11": ["2026-01-01 00:00"], "g": "LINESTRING(0 0,1 1)"}
        ds = self.s.create_dataset("types", schema, [row, {"c3": float("nan")}])
        body = self.select("SELECT * FROM dataset_%d ORDER BY c1" % ds)[1]
        self.assertEqual([c["type"] for c in body["columns"][1:]], [c["type"] for c in schema])
        got = body["data"][0]
        self.assertEqual(got["c7"], "2026-12-24 01:02:03.500000+00:00")
        self.assertEqual(got["c11"], ["2026-01-01 00:00:00+00:00"])
        for name in ("c0", "c1", "c2", "c3", "c4", "c5", "c6", "c8", "c9", "c10"):
            self.assertEqual(got[name], row[name])
        self.assertTrue(got["g"].startswith("0105000020E6100000"), got["g"])   # multi, 4326
        self.assertEqual(got["g"], got["g"].upper())
        self.assertNotEqual(body["data"][1]["c3"], body["data"][1]["c3"])      # NaN
        self.assertRegex(got["amigo_id"], "^[0-9a-f]{32}$")

    def test_sql_rules(self):
        ds = self.points()
        table = "dataset_%d" % ds
        cases = [
            (self.write, "SELECT 1", 400, "Use GET"),
            (self.select, "DELETE FROM %s" % table, 400, "Use POST"),
            (self.select, "SELECT 1; SELECT 2", 400, "one statement"),
            (self.write, "DELETE FROM %s; DELETE FROM %s" % (table, table), 400, "one statement"),
            (self.write, "DROP TABLE %s" % table, 400, "not supported"),
            (self.select, "SELECT * FROM pg_class", 403, "permission denied"),
            (self.select, 'SELECT * FROM "pg_tables"', 403, "permission denied"),
            (self.select, "WITH x AS (DELETE FROM %s RETURNING 1) SELECT * FROM x" % table,
             400, "read-only"),
            (self.select, "SELECT nope FROM %s" % table, 400, "does not exist"),
            (self.select, "SELECT 1/0", 400, "division by zero"),
            (self.write, "INSERT INTO %s (name) VALUES ('12345678901')" % table, 400, "too long"),
            (self.write, "INSERT INTO %s (amigo_id) VALUES ('%032x')" % (table, 1),
             400, "duplicate key"),
        ]
        for method, sql, status, text in cases:
            got, body = method(sql)
            self.assertEqual(got, status, sql)
            self.assertIn(text, body["error"], sql)
            self.assertEqual(body["query"], sql)
        self.assertEqual(self.s.sql("SELECT count(*) AS n FROM %s" % table), [{"n": 3}])
        self.assertEqual(self.select("SELECT 'pg_class; x' AS a;")[1]["data"], [{"a": "pg_class; x"}])
        self.assertEqual(self.write("WITH v AS (SELECT 1 AS a) DELETE FROM %s USING v WHERE n=a"
                                    % table)[1]["count"], 1)
        self.assertEqual(self.call(self.root + "/sql", body={
            "query": "DELETE FROM %s RETURNING n" % table}, form=True)[1]["count"], 2)

    def test_guarded_writes(self):
        ds = self.points()
        table = "dataset_%d" % ds
        rows = self.select("SELECT amigo_id, xmin::text AS _v FROM %s ORDER BY n" % table)[1]["data"]
        self.s.sql("UPDATE %s SET n=20 WHERE n=2" % table)          # someone else
        values = ",".join("('%s'::text,'%s'::text,%d::int4)" % (r["amigo_id"], r["_v"], 100 + i)
                          for i, r in enumerate(rows))
        body = self.write("UPDATE %s AS d SET n=v.c0 FROM (VALUES %s) AS v(id,ver,c0) WHERE "
                          "d.amigo_id=v.id AND d.xmin::text=v.ver RETURNING d.amigo_id, "
                          "d.xmin::text AS _v" % (table, values), limit=1000)[1]
        self.assertEqual(sorted(r["amigo_id"] for r in body["data"]),
                         [rows[0]["amigo_id"], rows[2]["amigo_id"]])
        self.assertNotIn(rows[0]["_v"], [r["_v"] for r in body["data"]])
        self.assertEqual(self.s.sql("SELECT n FROM %s ORDER BY n" % table),
                         [{"n": 20}, {"n": 100}, {"n": 102}])
        body = self.write("DELETE FROM %s AS d USING (VALUES ('%s'::text,'0'::text)) AS v(id,ver) "
                          "WHERE d.amigo_id=v.id AND d.xmin::text=v.ver RETURNING d.amigo_id"
                          % (table, rows[0]["amigo_id"]))[1]
        self.assertEqual((body["data"], body["count"]), ([], 0))

    def test_manifest_and_srid(self):
        ds = self.points(5)
        sql = ("SELECT string_agg(amigo_id||' '||xmin::text, ',' ORDER BY amigo_id) AS m, "
               "count(*) AS n FROM (SELECT amigo_id, xmin FROM dataset_%d WHERE amigo_id>'%s' "
               "ORDER BY amigo_id LIMIT 50000) s")
        row = self.select(sql % (ds, ""))[1]["data"][0]
        self.assertEqual((row["n"], len(row["m"].split(","))), (5, 5))
        self.assertEqual(self.select(sql % (ds, "g"))[1]["data"], [{"m": None, "n": 0}])
        utm = self.s.create_dataset("utm", POINTS, [{"geom": "POINT(500000 0)"}], srid=32619)
        for table, srid in ((ds, 4326), (utm, 32619)):
            body = self.select("SELECT Find_SRID('public','dataset_%d','geom') AS srid" % table)[1]
            self.assertEqual(body["data"], [{"srid": srid}])
        box = self.call("%s/datasets/%d" % (self.root, utm))[1]["boundingbox"]
        self.assertAlmostEqual(float(box.split()[0]), -69, 6)

    def test_server_filled_columns(self):
        ds = self.s.create_dataset("auto", [
            {"name": "num", "type": "integer", "default": "SEQUENCE", "auto_populate": True},
            {"name": "updated", "type": "datetime", "auto_update": True},
            {"name": "status", "type": "string", "default": "it's new"},
            {"name": "ok", "type": "boolean", "default": True},
        ], [{}, {}])
        rows = self.s.sql("SELECT * FROM dataset_%d ORDER BY num" % ds)
        self.assertEqual([(r["num"], r["status"], r["ok"]) for r in rows],
                         [(1, "it's new", True), (2, "it's new", True)])
        self.assertEqual(self.write("UPDATE dataset_%d SET updated=DEFAULT" % ds)[1]["count"], 2)
        self.assertGreater(self.s.sql("SELECT max(updated) AS u FROM dataset_%d" % ds)[0]["u"],
                           rows[0]["updated"])

    # -- limits
    def test_request_line_limit(self):
        def get(length):
            line = "GET %s HTTP/1.1"
            path = "/api/v1%s/sql?token=%s&query=SELECT%%201%%20AS%%20a&x=" % (self.root, self.s.token)
            path += "x" * (length - len(line % path))
            self.assertEqual(len(line % path), length)
            conn = http.client.HTTPConnection(urlsplit(self.s.url).netloc, timeout=10)
            self.addCleanup(conn.close)
            conn.request("GET", path)
            return conn.getresponse().status
        self.assertEqual(get(4094), 200)
        self.assertEqual(get(4095), 400)
        long_sql = "DELETE FROM dataset_%d WHERE name='%s'" % (self.points(), "x" * 50000)
        self.assertEqual(self.write(long_sql)[0], 200)
        self.assertEqual(self.write(long_sql + "x" * 1024 * 1024)[0], 413)

    def test_commit_then_500_on_non_ascii_returning(self):
        ds = self.points()
        sql = "UPDATE dataset_%d SET name='%s' WHERE n=1 RETURNING %s"
        self.assertEqual(self.write(sql % (ds, "\u00e1rbol", "amigo_id"))[0], 200)
        status, body = self.write(sql % (ds, "\u00f1and\u00fa", "name"))
        self.assertEqual(status, 500)
        self.assertIsInstance(body, bytes)
        self.assertEqual(self.s.sql("SELECT name FROM dataset_%d WHERE n=1" % ds),
                         [{"name": "\u00f1and\u00fa"}])
        self.assertEqual(self.select("SELECT name FROM dataset_%d" % ds)[0], 200)

    # -- master state
    def master(self, ds):
        return self.call("%s/datasets/%d/states/master" % (self.root, ds))[1]["master"]

    def test_master_moves_after_the_write(self):
        ds, other = self.points(), self.points()
        for write in (lambda sql: self.write(sql), lambda sql: self.s.sql(sql)):
            before, still = self.master(ds), self.master(other)
            write("UPDATE dataset_%d SET n=n+1" % ds)
            self.assertEqual(self.master(ds), before)
            self.wait_for(lambda: self.master(ds) != before)
            self.assertEqual(self.master(other), still)
        before = self.master(ds)
        self.write("UPDATE dataset_%d SET n=1 WHERE n=-5" % ds)     # nothing changed
        self.s.settle()
        self.assertEqual(self.master(ds), before)
        self.s.sql("DELETE FROM dataset_%d" % ds)
        self.s.settle()
        listed = self.call(self.root + "/datasets")[1]["results"][0]["master_state"]
        self.assertEqual(listed, self.master(ds))
        self.assertNotEqual(listed, before)

    def test_no_state_tree(self):
        ds = self.points()
        for value in (None, "None"):
            self.s.no_states(ds, value)
            self.s.sql("UPDATE dataset_%d SET n=n+1" % ds)
            self.s.settle()
            self.assertEqual(self.master(ds), value)

    # -- columns
    def test_column_changes(self):
        ds = self.points()
        hashes = []

        def note():
            hashes.append(self.call("%s/datasets/%d" % (self.root, ds))[1]["schema_hash"])
        note()
        self.s.add_column(ds, {"name": "Extra", "type": "float", "default": 1.5})
        note()
        self.assertEqual(self.s.sql("SELECT DISTINCT extra FROM dataset_%d" % ds), [{"extra": 1.5}])
        self.s.alter_column(ds, "n", type="string", alias="Number")
        note()
        self.assertEqual(self.s.sql("SELECT n FROM dataset_%d ORDER BY n" % ds)[0], {"n": "1"})
        self.s.alter_column(ds, "n", choices=[{"code": "1", "value": "One"}], nullable=False)
        note()
        self.assertIn("null value", self.write("UPDATE dataset_%d SET n=NULL" % ds)[1]["error"])
        self.s.alter_column(ds, "geom", geometry_type="MULTIPOINT")
        self.s.drop_column(ds, "name")
        note()
        self.assertEqual(self.column_names(ds), ["amigo_id", "n", "geom", "extra"])
        self.assertEqual(len(set(hashes)), 5)
        with self.assertRaises(ValueError):
            self.s.alter_column(ds, "n", name="m")

    def test_submit_change(self):
        ds = self.points()
        new = {"name": "Notes", "type": "string", "nullable": True}
        self.assertEqual(self.submit(ds, "ADD COLUMN", {"new": new},
                                     token=self.s.token_for("EDIT"))[0], 403)
        self.assertEqual(self.submit(ds, "ADD COLUMN", {"new": new}, entity="dataset_1")[0], 400)
        self.assertEqual(self.submit(ds, "RENAME COLUMN", {"new": new})[0], 400)
        status, body = self.submit(ds, "ADD COLUMN", {"new": new})
        self.assertEqual((status, list(body)), (200, ["job"]))
        self.assertNotIn("notes", self.column_names(ds))
        self.wait_for(lambda: "notes" in self.column_names(ds))
        self.assertEqual(self.select("SELECT notes FROM dataset_%d" % ds)[0], 200)
        self.submit(ds, "ALTER COLUMN", {"old": {"name": "n"}, "new": {"type": "float"}})
        self.submit(ds, "DROP COLUMN", {"old": {"name": "notes"}})
        self.wait_for(lambda: "notes" not in self.column_names(ds))
        self.wait_for(lambda: self.select("SELECT n FROM dataset_%d" % ds)[1]["columns"][0]["type"]
                      == "float")
        self.assertEqual(self.s.job_errors, [])
        self.submit(ds, "DROP COLUMN", {"old": {"name": "notes"}})
        self.wait_for(lambda: self.s.job_errors)

    def test_create_and_throttling(self):
        body = {"name": "New", "schema": json.dumps(POINTS)}
        self.s.unfinished_jobs = 10
        status, reply = self.call(self.root + "/datasets/create", body=body)
        self.assertEqual((status, reply["error_code"]), (429, "throttled"))
        ds = self.points()
        self.assertEqual(self.submit(ds, "DROP COLUMN", {"old": {"name": "n"}})[0], 429)
        self.assertEqual(self.write("UPDATE dataset_%d SET n=1" % ds)[0], 200)
        self.s.unfinished_jobs = 9
        self.assertEqual(self.call(self.root + "/datasets/create", body=body)[0], 200)
        self.assertEqual(self.call(self.root + "/datasets/create", body=body)[0], 429)
        self.wait_for(lambda: self.call(self.root + "/datasets")[1]["count"] == 2)

    # -- faults
    def n_values(self, ds):
        return [r["n"] for r in self.s.sql("SELECT n FROM dataset_%d ORDER BY n" % ds)]

    def test_faults(self):
        ds = self.points(1)
        add = "UPDATE dataset_%d SET n=n+1" % ds
        self.s.hang_seconds = 5
        self.s.fail_next("500_before")
        self.assertEqual(self.write(add)[0], 500)
        self.assertEqual(self.n_values(ds), [1])
        self.s.fail_next("429")
        self.assertEqual(self.write(add)[1]["error_code"], "throttled")
        self.assertEqual(self.n_values(ds), [1])
        self.s.fail_next("500_after_commit")
        self.assertEqual(self.write(add)[0], 500)
        self.assertEqual(self.n_values(ds), [2])
        self.s.fail_next("drop_connection")
        with self.assertRaises((OSError, http.client.HTTPException)):
            self.write(add)
        self.assertEqual(self.n_values(ds), [3])
        self.s.fail_next("timeout")
        started = time.monotonic()
        with self.assertRaises(OSError):
            self.call(self.root + "/sql", body={"query": add}, timeout=0.5)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.n_values(ds), [4])
        self.assertEqual(self.write(add)[0], 200)
        with self.assertRaises(ValueError):
            self.s.fail_next("nonsense")

    def test_fault_match_and_count(self):
        ds = self.points(1)
        self.s.fail_next(kind="500_before", n=2, match=r"^POST .*/sql .*UPDATE")
        self.assertEqual(self.select("SELECT 1 AS a")[0], 200)
        update = "UPDATE dataset_%d SET n=n+1" % ds
        self.assertEqual([self.write(update)[0] for _ in range(3)], [500, 500, 200])
        self.s.fail_next("500_before", n=5)
        self.s.clear_faults()
        self.assertEqual(self.write(update)[0], 200)

    def test_request_log_has_no_token(self):
        self.select("SELECT 1 AS a")
        self.write("DELETE FROM nothing")
        first, second = self.s.requests
        self.assertEqual((first.method, first.path, first.sql, first.status),
                         ("GET", "/api/v1%s/sql" % self.root, "SELECT 1 AS a", 200))
        self.assertEqual((second.method, second.sql, second.status), ("POST", "DELETE FROM nothing", 400))
        self.assertNotIn(self.s.token, repr(self.s.requests))


class LifeCycleTest(unittest.TestCase):
    def test_servers_are_separate_and_share_the_container(self):
        with TestServer() as one, TestServer() as two:
            self.assertIs(one._pg, two._pg)
            ds = one.create_dataset("a", POINTS)
            self.assertEqual(one.sql("SELECT count(*) AS n FROM dataset_%d" % ds), [{"n": 0}])
            with self.assertRaisesRegex(Exception, "does not exist"):
                two.sql("SELECT * FROM dataset_%d" % ds)

    def test_missing_image_skips(self):
        code = ("import unittest\nfrom tests.server import TestServer\n"
                "try:\n    TestServer().start()\nexcept unittest.SkipTest as e:\n    print(e)")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             cwd=Path(__file__).parent.parent,
                             env=dict(os.environ, AC_TEST_PG_IMAGE="no/such:image"))
        self.assertIn("no local PostgreSQL", out.stdout, out.stderr)


if __name__ == "__main__":
    unittest.main()
