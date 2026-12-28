import json
import logging
import socket
import threading
import time
import traceback
import unittest
from unittest import mock
from urllib.parse import parse_qs, quote, urlsplit

from core import errors, sqlgen
from core.api import Client, DatasetInfo, Response, UrllibTransport, log_in
from core.errors import (AmigoError, AuthError, BadRequest, Cancelled, NetworkError, NotFound,
                         PermissionDenied, ServerError, Throttled, is_unknown_outcome, redact)
from core.links import Connection, parse_connection
from core.login import CLIENT_ID, Login
from core.schema import Schema

SECRET = "Abc123XYZ0" * 3 + "42424242"          # made up
TOKEN = "A:" + SECRET
LINK = "https://app.amigocloud.com/dashboard/#/project-dashboard/12345/datasets"
A, B, C = ("%032x" % n for n in (1, 2, 3))


class Links(unittest.TestCase):
    def check(self, token_box, link_box, host="app.amigocloud.com", project=12345):
        got = parse_connection(token_box, link_box)
        self.assertEqual((got.host, got.token, got.project_id), (host, TOKEN, project))

    def test_accepted(self):
        api = "https://app.amigocloud.com/api/v1/projects/12345/datasets/7?token="
        for boxes in ((TOKEN, LINK), (" %s\n" % TOKEN, " %s " % LINK), (LINK, TOKEN),
                      (TOKEN + " " + LINK, ""), ("", LINK + "\n" + TOKEN), (LINK + TOKEN, None),
                      (TOKEN + LINK, None),
                      (TOKEN, "12345"), (TOKEN, "/projects/12345"), (TOKEN, "projects/12345"),
                      (TOKEN, api + TOKEN), ("", api + quote(TOKEN, safe="")), ("12345", TOKEN),
                      ("Token: %s." % TOKEN, "<%s>" % LINK),
                      (TOKEN, "app.amigocloud.com/dashboard/#/project-dashboard/12345"),
                      (TOKEN, "https://app.amigocloud.com/users/5/projects/12345")):
            with self.subTest(boxes=boxes):
                self.check(*boxes)

    def test_hosts(self):
        self.check(TOKEN, "http://127.0.0.1:8123/projects/9", "127.0.0.1:8123", 9)
        self.check(TOKEN, "localhost:8123/projects/9", "localhost:8123", 9)
        self.check(TOKEN, "https://Maps.Example.org:8443/projects/9", "maps.example.org:8443", 9)
        self.check(TOKEN, "maps.example.org/projects/9", "maps.example.org", 9)

    def test_no_project(self):
        for link in ("", None, "https://app.amigocloud.com", "app.amigocloud.com"):
            self.check(TOKEN, link, project=None)
        digits = "A:" + "1" * 38
        self.assertIsNone(parse_connection(digits, "").project_id)

    def test_rejected(self):
        for boxes, words in ((("", ""), "Paste"), ((None, None), "Paste"), (("hello", ""), "token"),
                             ((TOKEN[:-1], LINK), "token"), ((TOKEN + "x", LINK), "token"),
                             (("X" + TOKEN[1:], LINK), "token"), (("", LINK), "missing"),
                             ((TOKEN, "my project"), "link"), ((TOKEN, "road.survey"), "link"),
                             ((TOKEN, "http://app.amigocloud.com/projects/1"), "https"),
                             ((TOKEN, "ftp://app.amigocloud.com/projects/1"), "https"),
                             ((TOKEN, "https://app.amigocloud.com@evil.example/projects/1"), "address"),
                             ((TOKEN, "https://app.amigocloud.com:99999/projects/1"), "address")):
            with self.subTest(boxes=boxes):
                with self.assertRaises(AmigoError) as caught:
                    parse_connection(*boxes)
                self.assertIn(words, caught.exception.message)
                self.assertNotIn(SECRET[:-1], str(caught.exception))

    def test_base_url_and_repr(self):
        got = parse_connection(TOKEN, LINK)
        self.assertEqual(got.base_url, "https://app.amigocloud.com/api/v1")
        self.assertEqual(Connection("127.0.0.1:80", TOKEN).base_url, "http://127.0.0.1:80/api/v1")
        self.assertEqual(Connection("127.0.0.1.evil.example", TOKEN).base_url[:8], "https://")
        self.assertNotIn(SECRET, repr(got))


class Logins(unittest.TestCase):
    HOST = "https://app.amigocloud.com/api/v1"

    def setUp(self):
        self.calls, self.answers = [], []

    def request(self, method, url, body, headers, timeout):
        self.calls.append((method, url, body, headers))
        status, answer = self.answers.pop(0)
        return Response(status, json.dumps(answer).encode())

    def client(self, *answers, **login):
        self.answers = list(answers)
        login = Login("ana@example.com", "access1", "refresh1", **login)
        return Client(Connection("app.amigocloud.com", project_id=7, login=login), self)

    def renewed(self, number=2, **more):
        return 200, dict({"access_token": "access%d" % number, "refresh_token": "refresh1",
                          "expires_in": 1000}, **more)

    def test_log_in(self):
        self.answers = [self.renewed(1)]
        login = log_in(Connection("app.amigocloud.com"), "ana@example.com", "ñ&= 1", self)
        method, url, body, headers = self.calls[0]
        self.assertEqual((method, url), ("POST", self.HOST + "/oauth2/access_token"))
        self.assertEqual(parse_qs(body.decode()), {
            "grant_type": ["password"], "username": ["ana@example.com"], "password": ["ñ&= 1"],
            "client_id": [CLIENT_ID]})
        self.assertEqual((login.access, login.refresh, login.changed),
                         ("access1", "refresh1", False))
        self.assertAlmostEqual(login.renew_at, time.time() + 900, delta=5)
        self.assertNotIn("access1", repr(login) + repr(Connection("x", login=login)))

    def test_refused(self):
        for answer, words in (((401, {"error": "invalid_grant"}), "this email and password"),
                              ((401, {"error": "invalid_client"}), "Use a token instead"),
                              ((400, {"error": "unsupported_grant_type"}), "Use a token instead")):
            self.answers = [answer]
            with self.assertRaisesRegex(AuthError, words):
                log_in(Connection("app.amigocloud.com"), "a", "b", self)
        self.answers = [(500, {})]
        with self.assertRaises(ServerError):
            log_in(Connection("app.amigocloud.com"), "a", "b", self)

    def test_the_header_and_not_the_address(self):
        client = self.client((200, {"master": "abc"}))
        self.assertEqual(client.master(5), "abc")
        _, url, _, headers = self.calls[0]
        self.assertNotIn("access1", url)
        self.assertNotIn("token", url)
        self.assertEqual(headers["Authorization"], "Bearer access1")

    def test_other_hosts_do_not_get_it(self):
        self.answers = []
        client = self.client((302, {}), (200, {}))
        with mock.patch("core.api._header", lambda response, name: "https://cdn.example.com/a.png"):
            client.image("/preview.png")
        self.assertIn("Authorization", self.calls[0][3])
        self.assertTrue(self.calls[1][1].startswith("https://cdn.example.com/"))
        self.assertNotIn("Authorization", self.calls[1][3])

    def test_renewed_when_refused_or_due(self):
        client = self.client((401, {}), self.renewed(), (200, {"data": []}))
        client.write("UPDATE")
        self.assertEqual([c[3].get("Authorization") for c in self.calls],
                         ["Bearer access1", None, "Bearer access2"])
        self.assertIn(b"grant_type=refresh_token&refresh_token=refresh1", self.calls[1][2])
        self.assertTrue(client.connection.login.changed)
        self.calls.clear()
        self.client(self.renewed(), (200, {"master": "x"}), renew_at=1).master(5)
        self.assertEqual([c[0] for c in self.calls], ["POST", "GET"])

    def test_ended(self):
        for answers in (((401, {}), (401, {"error": "invalid_grant"})),
                        ((401, {}), self.renewed(), (401, {}))):
            with self.assertRaisesRegex(AuthError, "Log in again") as caught:
                self.client(*answers).master(5)
            self.assertEqual(caught.exception.code, "login")

    def test_threads_renew_once(self):
        asked = []

        def ask(refresh):
            asked.append(refresh)
            time.sleep(0.05)
            return {"access_token": "new"}
        login = Login("a", "old", "refresh1")
        got = []
        threads = [threading.Thread(target=lambda: got.append(login.renew("old", ask)))
                   for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((got, asked, login.refresh), (["new"] * 8, ["refresh1"], "refresh1"))


class Errors(unittest.TestCase):
    def test_redact(self):
        for form in (TOKEN, quote(TOKEN, safe=""), "A%3a" + SECRET, "A%253A" + SECRET):
            text = "GET /x?token=%s&a=1 failed" % form
            self.assertEqual(redact(text), "GET /x?token=[token]&a=1 failed")
            error = BadRequest(text, detail=text)
            for shown in (str(error), repr(error), error.message, error.detail, str(error.args)):
                self.assertNotIn(SECRET, shown)

    def test_defaults_and_unknown(self):
        for kind in (AuthError, PermissionDenied, NotFound, Throttled, BadRequest, NetworkError,
                     ServerError, Cancelled, errors.CheckoutBusy, errors.LayerBeingEdited):
            self.assertTrue(kind().message)
            self.assertEqual(is_unknown_outcome(kind()), kind in (NetworkError, ServerError))
        self.assertFalse(is_unknown_outcome(ValueError()))


VERSION = "CASE WHEN d.xmin::text='2' THEN '2.'||md5((d.*)::text) ELSE d.xmin::text END"


class Sql(unittest.TestCase):
    def test_reads(self):
        self.assertEqual(
            sqlgen.select_page(7, ["name", 'we"ird'], "geom", A, 50),
            'SELECT "amigo_id","name","we""ird","geom",%s AS _v FROM dataset_7 AS d '
            "WHERE amigo_id>'%s' ORDER BY amigo_id LIMIT 50" % (VERSION, A))
        self.assertEqual(
            sqlgen.select_page(7, [], None),
            'SELECT "amigo_id",%s AS _v FROM dataset_7 AS d ORDER BY amigo_id LIMIT 1000' % VERSION)
        self.assertIn("WHERE \"geom\" && ST_Transform(ST_MakeEnvelope(-1.5,2.0,3.0,4.0,4326),3857)",
                      sqlgen.count(7, "geom", (-1.5, 2, 3, 4), 3857))
        self.assertEqual(sqlgen.srid(7, "o'g"), "SELECT Find_SRID('public','dataset_7','o''g') AS srid")
        self.assertIn("FROM (SELECT amigo_id, %s AS _v FROM dataset_7 AS d WHERE amigo_id>'%s'" % (VERSION, B),
                      sqlgen.manifest(7, B))

    def test_columns_or_names(self):
        schema = Schema.from_api([{"name": "a", "type": "string"},
                                  {"name": "g", "type": "geometry"}])
        self.assertEqual(sqlgen.select_page(7, schema.data_columns, schema.geometry),
                         sqlgen.select_page(7, ["a"], "g"))

    def test_too_many_columns_for_a_url(self):
        cols = ["a_rather_long_column_name_%d" % i for i in range(200)]
        sql = sqlgen.select_ids(7, cols, "geom", [A])
        self.assertTrue(sql.startswith("SELECT *,%s AS _v FROM dataset_7 AS d" % VERSION))

    def test_writes(self):
        self.assertEqual(
            sqlgen.insert_rows(7, ["a", "b"], [(A, None, ["1", "DEFAULT"]), (B, None, ["2", "3"])]),
            "INSERT INTO dataset_7 (\"amigo_id\",\"a\",\"b\") VALUES ('%s',1,DEFAULT),('%s',2,3) "
            "RETURNING amigo_id, xmin::text AS _v" % (A, B))
        self.assertEqual(
            sqlgen.update_rows(7, ["a", "t", "b"], [(A, "5", ["1", "DEFAULT", "2"])]),
            'UPDATE dataset_7 AS d SET "a"=v.c0,"t"=DEFAULT,"b"=v.c1 '
            "FROM (VALUES ('%s'::text,'5'::text,1,2)) AS v(id,ver,c0,c1) "
            "WHERE d.amigo_id=v.id AND %s=v.ver "
            "RETURNING d.amigo_id, d.xmin::text AS _v" % (A, VERSION))
        frozen = "2." + "a" * 32
        self.assertIn("'%s'::text" % frozen, sqlgen.update_rows(7, ["a"], [(A, frozen, ["1"])]))
        self.assertEqual(
            sqlgen.delete_rows(7, [(A, "5"), (B, "6", [])]),
            "DELETE FROM dataset_7 AS d USING (VALUES ('%s'::text,'5'::text),('%s'::text,'6'::text)) "
            "AS v(id,ver) WHERE d.amigo_id=v.id AND %s=v.ver RETURNING d.amigo_id" % (A, B, VERSION))

    def test_bad_input(self):
        nan = float("nan")
        for call in (lambda: sqlgen.versions(7, ["x' OR 1=1"]),
                     lambda: sqlgen.versions(7, [A.upper() + "F"]),
                     lambda: sqlgen.versions(7, [A + "\n"]), lambda: sqlgen.versions(7, [None]),
                     lambda: sqlgen.manifest(7, "zz"), lambda: sqlgen.count("7; x"),
                     lambda: sqlgen.delete_rows(7, [(A, None)]), lambda: sqlgen.delete_rows(7, []),
                     lambda: sqlgen.update_rows(7, ["a"], [(A, "1 OR 1", ["1"])]),
                     lambda: sqlgen.update_rows(7, ["a"], [(A, "1", ["1"]), (B, "1", ["DEFAULT"])]),
                     lambda: sqlgen.update_rows(7, ["a"], [(A, "1", ["1", "2"])]),
                     lambda: sqlgen.insert_rows(7, ["a"], []),
                     lambda: sqlgen.count(7, "g", (nan, 0, 1, 1), 4326),
                     lambda: sqlgen.count(7, None, (0, 0, 1, 1), 4326)):
            with self.assertRaises(ValueError):
                call()

    def test_chunks(self):
        ids = ["%032x" % n for n in range(1234)]
        cols = ["column_%d" % i for i in range(60)]
        for fn in (lambda part: sqlgen.versions(123456, part),
                   lambda part: sqlgen.select_ids(123456, cols, "geom", part)):
            chunks = sqlgen.chunk_ids(ids, fn, sqlgen.MAX_SQL)
            self.assertEqual([i for part in chunks for i in part], ids)
            lengths = [sqlgen.encoded_len(fn(part)) for part in chunks]
            self.assertLessEqual(max(lengths), sqlgen.MAX_SQL)
            self.assertGreater(lengths[0], sqlgen.MAX_SQL - 50)     # full chunks
        self.assertEqual(sqlgen.chunk_ids([], None), [])
        self.assertEqual(sqlgen.chunk_ids(ids[:1], lambda p: sqlgen.versions(1, p)), [ids[:1]])
        with self.assertRaises(ValueError):
            sqlgen.chunk_ids(ids, lambda part: sqlgen.versions(1, part), 50)


class FakeTransport:
    """Answers from a list: a (status, body) pair, or an exception to raise."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def request(self, method, url, body, headers, timeout):
        self.calls.append((method, url, body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer[:2]
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return Response(status, body, answer[2] if len(answer) > 2 else {})


OK = (200, {"master": "abc"})


class ClientTest(unittest.TestCase):
    def client(self, *answers, project=12345, **more):
        self.slept = []
        self.transport = FakeTransport(*answers)
        return Client(Connection("app.amigocloud.com", TOKEN, project), self.transport,
                      sleep=self.slept.append, **more)

    def assertClean(self, error):
        """The token is nowhere a log or crash report would look."""
        seen = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        while error:
            seen += str(error) + repr(error) + repr(error.args) + repr(vars(error))
            error = error.__cause__ or error.__context__
        self.assertNotIn(SECRET, seen)

    def test_token_and_url(self):
        client = self.client(OK)
        self.assertEqual(client.master(7), "abc")
        method, url, body = self.transport.calls[0]
        self.assertEqual((method, body), ("GET", None))
        self.assertEqual(url, "https://app.amigocloud.com/api/v1/projects/12345/datasets/7"
                              "/states/master?token=" + quote(TOKEN, safe=""))
        self.assertNotIn(SECRET, repr(client) + repr(client.__dict__["connection"]))

    def test_no_master(self):
        for value in (None, "None", ""):
            self.assertIsNone(self.client((200, {"master": value})).master(7))

    def test_status_mapping(self):
        leak = "bad token=" + TOKEN + " "
        for status, kind in ((400, BadRequest), (401, AuthError), (403, PermissionDenied),
                             (404, NotFound), (413, BadRequest), (429, Throttled)):
            client = self.client((status, {"error": leak + "\nLINE 1"}))
            with self.assertRaises(kind) as caught:
                client.master(7)
            self.assertEqual(caught.exception.status, status)
            self.assertIn("LINE 1", caught.exception.detail)
            self.assertClean(caught.exception)
            self.assertEqual(len(self.transport.calls), 1)       # not worth retrying
        with self.assertRaises(BadRequest) as caught:
            self.client((400, b"<html>Request Line is too large")).master(7)
        self.assertNotIn("<html>", caught.exception.message)

    def test_reads_retry(self):
        for bad in ((500, b"<h1>"), (503, b""), NetworkError(), (408, b"")):
            client = self.client(bad, bad, OK)
            self.assertEqual(client.master(7), "abc")
            self.assertAlmostEqual(sum(self.slept), 2.0)
        for bad, kind in (((502, b""), ServerError), (NetworkError("x " + TOKEN), NetworkError)):
            client = self.client(bad, bad, bad, OK)
            with self.assertRaises(kind) as caught:
                client.master(7)
            self.assertEqual(len(self.transport.calls), 3)
            self.assertClean(caught.exception)

    def test_writes_never_retry(self):
        for bad, kind in (((500, b"<h1>"), ServerError), (NetworkError(), NetworkError),
                          ((200, b"<html>login"), ServerError), ((302, b""), ServerError),
                          ((400, {"error": "x"}), BadRequest)):
            client = self.client(bad, OK)
            with self.assertRaises(kind) as caught:
                client.write("DELETE")
            self.assertEqual(is_unknown_outcome(caught.exception), kind is not BadRequest)
            self.assertEqual(len(self.transport.calls), 1)
            self.assertClean(caught.exception)

    def test_write(self):
        client = self.client((200, {"data": [{"amigo_id": A}]}), (200, {"count": 1}))
        self.assertEqual(client.write("UPDATE 'é'"), [{"amigo_id": A}])
        self.assertEqual(client.write("UPDATE"), [])
        method, url, body = self.transport.calls[0]
        self.assertEqual(method, "POST")
        self.assertNotIn("UPDATE", url)
        self.assertEqual(json.loads(body), {"query": "UPDATE 'é'", "limit": 1000})
        self.assertTrue(body.isascii())

    def test_cancel(self):
        for call in (lambda c: c.master(7), lambda c: c.write("DELETE")):
            with self.assertRaises(Cancelled):
                call(self.client(OK, cancelled=lambda: True))
            self.assertEqual(self.transport.calls, [])
        client = self.client((500, b""), OK, cancelled=lambda: bool(self.slept))
        with self.assertRaises(Cancelled):
            client.master(7)
        self.assertEqual(len(self.transport.calls), 1)

    def test_pages(self):
        def item(n, **more):
            return dict({"id": n, "name": "d%d" % n, "type": "vector", "visible": True}, **more)

        after = "https://app.amigocloud.com/api/v1/projects/12345/datasets?summary=&token=%s&offset=%d"
        client = self.client(
            (200, {"next": after % (TOKEN, 2), "results": [item(1), item(2, type="raster")]}),
            (200, {"next": (after % (TOKEN, 4)).replace("https://app.amigocloud.com",
                                                        "http://elsewhere.example"),
                   "results": [item(3), item(4, visible=False)]}),
            (200, {"next": None, "results": [item(5)]}))
        self.assertEqual([d.id for d in client.datasets()], [1, 3, 5])
        for index, (_, url, _) in enumerate(self.transport.calls):
            parts = urlsplit(url)
            query = parse_qs(parts.query, keep_blank_values=True)
            self.assertEqual(parts[:3], ("https", "app.amigocloud.com",
                                         "/api/v1/projects/12345/datasets"))
            self.assertEqual((query["token"], query["summary"]), ([TOKEN], [""]))
            self.assertEqual(query.get("offset"), [str(index * 2)] if index else None)

    def test_pages_that_never_end(self):
        page = (200, {"next": "https://x/api/v1/me/projects?offset=1&token=" + TOKEN, "results": []})
        with self.assertRaises(ServerError) as caught:
            self.client(page, page, page).projects()
        self.assertClean(caught.exception)

    def test_select_follows_a_full_page_only(self):
        full = [{"n": i} for i in range(1000)]
        client = self.client((200, {"data": full, "next": "x"}), (200, {"data": [{"n": 1000}]}))
        self.assertEqual(len(client.select("SELECT")), 1001)
        self.assertIn("offset=1000", self.transport.calls[1][1])
        self.assertEqual(len(self.client((200, {"data": full, "next": None})).select("S")), 1000)

    def test_request_line_limit(self):
        client = self.client((200, {"data": []}), (200, {"data": []}))
        ids = sqlgen.chunk_ids(["%032x" % n for n in range(500)],
                               lambda part: sqlgen.versions(12345678, part))[0]
        client.select(sqlgen.versions(12345678, ids))
        url = self.transport.calls[0][1]
        self.assertLessEqual(len(url) - len("https://app.amigocloud.com"), 3800)
        with self.assertRaises(AmigoError):
            client.select("SELECT '%s'" % ("é" * 700))
        self.assertEqual(len(self.transport.calls), 1)

    def test_whoami(self):
        me = self.client((200, {"id": 1, "email": "a@example.com", "first_name": "Ana"})).whoami()
        self.assertEqual((me.kind, me.label, me.email), ("user", "Ana", "a@example.com"))
        limit = (401, {"error_code": "project_token_limit"})
        me = self.client(limit, (200, {"id": 12345, "name": "Roads"})).whoami()
        self.assertEqual((me.kind, me.label, me.email), ("project", "Roads", ""))
        with self.assertRaisesRegex(AmigoError, "link"):
            self.client(limit, project=None).whoami()
        with self.assertRaises(AuthError):
            self.client((401, {"detail": "Invalid token."})).whoami()

    def test_no_project_chosen(self):
        with self.assertRaisesRegex(AmigoError, "project"):
            self.client(project=None).datasets()

    def test_dataset_info(self):
        info = DatasetInfo.from_api({
            "id": 5, "name": "Año", "boundingbox": "-1.5 2,3 4", "master_state": "None",
            "record_owner_updates_only": True, "feature_count": 9, "geometry_column": ""})
        self.assertEqual(info.bbox, (-1.5, 2.0, 3.0, 4.0))
        self.assertEqual((info.master_state, info.owner_only, info.feature_count,
                          info.geometry_column), (None, True, 9, None))
        for text in ("", None, "1 2", "a b,c d"):
            self.assertIsNone(DatasetInfo.from_api({"id": 5, "boundingbox": text}).bbox)

    def test_image(self):
        moved = {"Location": "https://files.example/año.png?sig=%2F1"}
        client = self.client((302, b"", moved), (200, b"PNG"))
        self.assertEqual(client.image("/api/v1/projects/1/preview?size=2"), b"PNG")
        first, second = (call[1] for call in self.transport.calls)
        self.assertIn("size=2&token=A%3A", first)
        self.assertEqual(second, "https://files.example/a%C3%B1o.png?sig=%2F1")
        with self.assertRaises(ServerError):
            self.client().image("http://files.example/x.png")
        with self.assertRaises(ServerError):
            self.client(*[(302, b"", {"location": "/again"})] * 9).image("/x")

    def test_add_column(self):
        client = self.client((200, {"job": "j1"}), (429, {"error_code": "throttled"}))
        self.assertEqual(client.add_column(7, {"name": "height", "type": "float"}), "j1")
        _, url, body = self.transport.calls[0]
        self.assertIn("/projects/12345/datasets/7/submit_change?", url)
        self.assertEqual(json.loads(json.loads(body)["change"]), {
            "type": "DDL", "action": "ADD COLUMN", "entity": "dataset_7", "parent": None,
            "data": [{"new": {"name": "height", "type": "float", "nullable": True}}]})
        with self.assertRaises(Throttled):
            client.add_column(7, {"name": "height", "type": "float"})


class UrllibTest(unittest.TestCase):
    """The standard-library transport against misbehaving sockets."""

    def failing(self, url, timeout=0.3):
        logs = []
        handler = logging.Handler(level=0)
        handler.emit = lambda record: logs.append(record.getMessage())
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)
        with self.assertRaises(NetworkError) as caught:
            UrllibTransport().request("GET", url + "?token=" + TOKEN, None, {}, timeout)
        ClientTest.assertClean(self, caught.exception)
        self.assertIsNone(caught.exception.__context__)
        self.assertNotIn(SECRET, "".join(logs))
        return caught.exception.message

    def serve(self, reply):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def run():
            try:
                conn, _ = server.accept()
            except OSError:
                return
            conn.recv(65536)
            if reply is None:
                threading.Event().wait(1)
            else:
                conn.sendall(reply)
            conn.close()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        return "http://127.0.0.1:%d/" % server.getsockname()[1]

    def test_failures(self):
        with socket.create_server(("127.0.0.1", 0)) as closed:
            port = closed.getsockname()[1]
        self.failing("http://127.0.0.1:%d/" % port)
        self.failing("http://127.0.0.1:%d/a b" % port)                      # invalid URL
        self.failing("nonsense")
        self.failing(self.serve(b""))                                       # hangs up
        self.failing(self.serve(b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\nshort"))
        self.failing(self.serve(b"HTTP/1.1 500 X\r\nContent-Length: 99\r\n\r\nshort"))
        self.assertIn("too long", self.failing(self.serve(None)))

    def test_status_and_redirect_are_returned(self):
        for status in (302, 404, 500):
            url = self.serve(b"HTTP/1.1 %d X\r\nLocation: http://127.0.0.1:1/\r\n"
                             b"Content-Length: 2\r\n\r\nhi" % status)
            reply = UrllibTransport().request("GET", url, None, {}, 2)
            self.assertEqual((reply.status, reply.body), (status, b"hi"))
            self.assertEqual(reply.headers["Location"], "http://127.0.0.1:1/")
            self.assertNotIn("127", repr(reply))


if __name__ == "__main__":
    unittest.main()
