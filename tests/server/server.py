"""A local AmigoCloud-like API on a real PostgreSQL, for tests."""
import datetime
import decimal
import hashlib
import json
import random
import re
import secrets
import string
import threading
import time
import unittest
import uuid
from dataclasses import dataclass, field

from . import postgres, sqltext
from .http_api import ApiServer

try:
    import psycopg2
    import psycopg2.pool
except ImportError:
    psycopg2 = None

LEVELS = {"R": "READ", "C": "COLLECT", "E": "EDIT", "A": "ADMIN"}

PG_TYPES = {
    "boolean": "bool", "integer": "int4", "bigint": "int8", "float": "float8",
    "string": "text", "date": "date", "time": "time", "datetime": "timestamp",
    "integer_array": "int4[]", "string_array": "text[]", "float_array": "float8[]",
    "datetime_array": "timestamp[]", "geometry": "geometry", "<not supported>": "interval",
}

OID_TYPES = {
    16: "boolean", 21: "integer", 23: "integer", 20: "bigint", 700: "float", 701: "float",
    1700: "float", 25: "string", 1043: "string", 1042: "string", 19: "string",
    1082: "date", 1083: "time", 1114: "datetime", 1184: "datetime",
    1007: "integer_array", 1016: "integer_array", 1009: "string_array", 1015: "string_array",
    1022: "float_array", 1115: "datetime_array",
}

GEO_TYPES = {"POINT": "point", "MULTIPOINT": "point", "LINESTRING": "line",
             "MULTILINESTRING": "line", "POLYGON": "polygon", "MULTIPOLYGON": "polygon"}

STYLES = {
    "point": {"type": "point", "color": "#e8590c", "opacity": 0.9, "size": 8,
              "outline-color": "#ffffff", "outline-size": 1, "outline-opacity": 1},
    "line": {"type": "line", "color": "#1971c2", "opacity": 1, "size": 2,
             "outline-color": "#1971c2", "outline-size": 0, "outline-opacity": 1},
    "polygon": {"type": "polygon", "color": "#2f9e44", "opacity": 0.4,
                "outline-color": "#2b8a3e", "outline-size": 1, "outline-opacity": 1},
}

FAULTS = ("500_before", "500_after_commit", "drop_connection", "timeout", "429")
AMIGO_ID = {"name": "amigo_id", "type": "string", "nullable": False,
            "default": "GENERATE_UUID", "auto_populate": True, "editable": False,
            "visible": False, "max_length": 32}


class SqlError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass
class Request:
    """One entry of TestServer.requests. The token is never kept here."""
    method: str
    path: str
    params: dict
    body: str
    sql: str = ""
    status: int = 0          # 0: no response was sent
    fault: str = ""

    @property
    def text(self):
        """What fail_next(match=...) is searched in."""
        return "%s %s %s %s" % (self.method, self.path, json.dumps(self.params), self.sql or self.body)


@dataclass
class Fault:
    kind: str
    n: int
    match: object


@dataclass
class Dataset:
    id: int
    project_id: int
    name: str
    columns: list
    srid: int
    info: dict
    style: list
    master: object = field(default_factory=lambda: uuid.uuid4().hex)
    due: list = field(default_factory=list)      # [(time, new master)]
    has_states: bool = True
    updated: str = ""

    @property
    def table(self):
        return "dataset_%d" % self.id

    @property
    def geometry(self):
        return next((c for c in self.columns if c["type"] == "geometry"), None)

    def column(self, name):
        for col in self.columns:
            if col["name"] == name:
                return col
        raise KeyError("no column %r in %s" % (name, self.table))

    @property
    def schema_hash(self):
        return hashlib.md5(json.dumps(self.columns, sort_keys=True).encode()).hexdigest()


@dataclass
class Gallery:
    id: int
    dataset_id: int
    name: str
    columns: list
    files: dict = field(default_factory=dict)        # amigo_id -> (file name, bytes)
    uploads: dict = field(default_factory=dict)      # upload id -> bytearray
    received: list = field(default_factory=list)     # file names, one per file stored
    places: set = field(default_factory=set)         # (amigo_id, file name), never reused
    storage: dict = field(default_factory=dict)      # amigo_id -> bytes, once moved there

    @property
    def table(self):
        return "gallery_%d" % self.id


GALLERY_COLUMNS = (
    ("amigo_id", "string", 32), ("source_amigo_id", "string", 32), ("filename", "string", 256),
    ("s3_filename", "string", 300), ("file_size", "bigint", None), ("mime_type", "string", 129),
    ("datetime", "datetime", None), ("location", "geometry", None),
    ("amigocloud_url", "string", 700))


def quote(name):
    return '"%s"' % name.replace('"', '""')


def make_token(letter):
    alphabet = string.ascii_letters + string.digits
    return letter + ":" + "".join(secrets.choice(alphabet) for _ in range(38))


def api_value(value):
    """A psycopg2 value the way the API writes it in JSON."""
    if isinstance(value, datetime.datetime):
        return str(value.replace(tzinfo=datetime.timezone.utc) if value.tzinfo is None
                   else value.astimezone(datetime.timezone.utc))
    if isinstance(value, (datetime.date, datetime.time, datetime.timedelta)):
        return str(value)
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, list):
        return [api_value(v) for v in value]
    return value


class TestServer:
    """Use as a context manager. Skips the test if docker or the image is missing.

    Settings that tests may change at any time:
      state_delay     seconds between a write and the new master state
      job_delay       seconds a submit_change job takes
      unfinished_jobs jobs the account already has; at 10 the job endpoints say 429
      page_size       results per page of the dataset and project lists
      hang_seconds    how long a "timeout" fault holds the connection
    """
    __test__ = False

    def __init__(self, state_delay=1.0, project_name="Test project"):
        self.state_delay = state_delay
        self.job_delay = 0.3
        self.unfinished_jobs = 0
        self.page_size = 20
        self.hang_seconds = 30
        self.requests = []
        self.job_errors = []
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.project_id = random.randint(10000, 99999)
        self.projects = {self.project_id: project_name,
                         self.project_id + 1: "Second project"}
        self.user = {"id": 7, "email": "tester@example.com",
                     "first_name": "Test", "last_name": "User"}
        self.tokens = {}                      # token -> (is_user, level)
        for letter, level in LEVELS.items():
            self.tokens[make_token(letter)] = (False, level)
        self.user_token = make_token("A")
        self.tokens[self.user_token] = (True, "ADMIN")
        self.token = self.token_for("ADMIN")
        self.passwords = {"tester@example.com": "pässword & 1+1"}
        self.logins = {}                      # refresh token -> its access token
        self.logins_allowed = True
        self.login_seconds = 2678400
        self._datasets = {}
        self._galleries = {}
        self._next_id = random.randint(1000, 9000)
        self._faults = []
        self._jobs = []

    # -- life cycle ---------------------------------------------------------
    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    def start(self):
        try:
            self._pg = postgres.shared()
        except postgres.Unavailable as exc:
            raise unittest.SkipTest("AmigoCloud test server: %s" % exc)
        self._database = self._pg.create_database()
        self._pool = psycopg2.pool.ThreadedConnectionPool(1, 60, self._pg.dsn(self._database))
        rows, _ = self._run(
            "SELECT c.relname, (SELECT oid::int FROM pg_type WHERE typname='geometry') "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE nspname='pg_catalog'")
        self._catalog = {row[0] for row in rows}
        self._geometry_oid = rows[0][1]
        self._http = ApiServer(self)
        self.url = "http://127.0.0.1:%d" % self._http.server_address[1]
        self.link = "%s/dashboard/#/project-dashboard/%d/datasets" % (self.url, self.project_id)
        self._thread = threading.Thread(target=self._http.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self.stopping.set()
        self._http.shutdown()
        self._http.close_all()
        self._thread.join(5)
        for job in list(self._jobs):
            job.join(5)
        self._pool.closeall()
        self._pg.drop_database(self._database)

    def token_for(self, level):
        """Project token with READ, COLLECT, EDIT or ADMIN permission."""
        return next(t for t, value in self.tokens.items() if value == (False, level))

    # -- database -----------------------------------------------------------
    def _run(self, query, args=None, read_only=False):
        """Run and commit. Returns (rows or None, (description, rowcount))."""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                if read_only:
                    cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(query, args)
                rows = cur.fetchall() if cur.description else None
                result = rows, (cur.description, cur.rowcount)
            conn.commit()
            return result
        except BaseException:
            if not conn.closed:
                conn.rollback()
            raise
        finally:
            self._pool.putconn(conn)

    def sql(self, query, args=None):
        """Run SQL directly, as another user would. Returns a list of dicts.

        Values look like the API's. Changes move the dataset's master state.
        """
        rows, (description, count) = self._run(query, args)
        bare = sqltext.skeleton(query)
        if sqltext.main_verb(bare) != "SELECT" and count != 0:
            self._touch(sqltext.dataset_ids(bare))
        return [{d[0]: api_value(v) for d, v in zip(description, row)} for row in rows or ()]

    def api_sql(self, query, limit, offset, writing, level):
        """The /sql endpoint. Returns (reply, lost); lost means commit, then 5xx."""
        bare = sqltext.skeleton(query)
        verb = sqltext.main_verb(bare)
        if sqltext.statement_count(bare) > 1:
            raise SqlError(400, "Only one statement per request is allowed")
        if writing and verb == "SELECT":
            raise SqlError(400, "Use GET for 'SELECT' queries")
        if not writing and verb in ("INSERT", "UPDATE", "DELETE"):
            raise SqlError(400, "Use POST for '%s' queries" % verb)
        if verb not in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            raise SqlError(400, "Query type not supported")
        blocked = sorted(sqltext.names(bare) & self._catalog)
        if blocked:
            raise SqlError(403, "permission denied for relation %s" % blocked[0])
        if writing and level not in (("COLLECT", "EDIT", "ADMIN") if verb == "INSERT"
                                     else ("EDIT", "ADMIN")):
            raise SqlError(403, "permission denied for relation %s" % (
                "dataset_%d" % min(sqltext.dataset_ids(bare) or {0})))
        try:
            rows, (description, count) = self._run(query, read_only=not writing)
        except (psycopg2.Error, ValueError) as exc:
            raise SqlError(400, str(exc).strip())
        if writing and count:
            self._touch(sqltext.dataset_ids(bare))
        rows = rows or []
        page = [{d[0]: api_value(v) for d, v in zip(description, row)}
                for row in rows[offset:offset + limit]]
        columns = [{"name": d[0], "type": "geometry" if d[1] == self._geometry_oid
                    else OID_TYPES.get(d[1], "<not supported>")} for d in description or ()]
        lost = writing and any(isinstance(v, str) and not v.isascii()
                               for row in page for v in row.values())
        return {"query": query, "count": count, "limit": limit, "offset": offset,
                "columns": columns, "data": page, "next": None}, lost

    # -- datasets -----------------------------------------------------------
    def create_dataset(self, name, schema, rows=(), srid=4326, style=None, **info):
        """Create dataset_<id> and return the id.

        schema: columns as in the API's /schema; only name and type are needed.
        amigo_id is added if missing. rows: dicts; geometry as WKT or hex EWKB.
        info: extra or replaced fields of the dataset list (read_only, visible...).
        """
        columns = [self._complete(col) for col in schema]
        if not any(col["name"] == "amigo_id" for col in columns):
            columns.insert(0, dict(AMIGO_ID))
        with self.lock:
            self._next_id += 1
            ds = Dataset(self._next_id, self.project_id, name, columns, srid, info, style or [])
        geometry = ds.geometry
        if geometry and style is None:
            kind = GEO_TYPES.get(geometry["geometry_type"], "polygon")
            ds.style = [dict(STYLES[kind])]
        statements = ["CREATE TABLE %s (%s)" % (
            ds.table, ", ".join(self._column_sql(ds, col) for col in columns))]
        if geometry:
            statements.append("CREATE INDEX ON %s USING gist (%s)" % (
                ds.table, quote(geometry["name"])))
        self._run(";".join(statements))
        self._insert(ds, list(rows))
        ds.updated = self._now()
        with self.lock:
            self._datasets[ds.id] = ds
        return ds.id

    def delete_dataset(self, ds_id):
        with self.lock:
            ds = self._datasets.pop(ds_id)
        self._run("DROP TABLE %s CASCADE" % ds.table)

    # -- photo galleries ------------------------------------------------------
    def create_gallery(self, ds_id, name="Photos", without=()):
        """``without``: columns that older galleries do not have."""
        with self.lock:
            self._next_id += 1
            gallery = Gallery(self._next_id, ds_id, name, [
                {"name": n, "type": t, "max_length": size, **(
                    {"geometry_type": "POINT"} if t == "geometry" else {})}
                for n, t, size in GALLERY_COLUMNS if n not in without])
        self._run("CREATE TABLE %s (%s)" % (gallery.table, ", ".join(
            "%s %s%s" % (c["name"], "geometry(POINT,4326)" if c["type"] == "geometry"
                         else PG_TYPES[c["type"]],
                         " PRIMARY KEY" if c["name"] == "amigo_id" else "")
            for c in gallery.columns)))
        self._galleries[gallery.id] = gallery
        return gallery.id

    def gallery(self, gallery_id):
        return self._galleries.get(gallery_id)

    def delete_gallery(self, gallery_id):
        self._run("DROP TABLE %s" % self._galleries.pop(gallery_id).table)

    def add_photo(self, gallery_id, row, data=b"photo", name="photo.jpg", amigo_id=None, **facts):
        """Like the API: any row id is taken, and an id that exists is updated, with
        the file stored once more. Returns (amigo_id, file name)."""
        gallery, amigo_id = self._galleries[gallery_id], amigo_id or uuid.uuid4().hex
        name = re.sub(r"[^\w \-_.,()\[\]{}'^@]", "_", name)
        while (amigo_id, name) in gallery.places:
            stem, dot, end = name.rpartition(".")
            name = "%s_%s%s%s" % (stem, secrets.token_hex(3), dot, end)
        gallery.received.append(name)
        gallery.places.add((amigo_id, name))
        gallery.files[amigo_id] = (name, bytes(data))
        values = {"amigo_id": amigo_id, "source_amigo_id": row, "filename": name,
                  "file_size": len(data), "mime_type": "image/jpeg", **facts}
        names = [c["name"] for c in gallery.columns if c["name"] in values]
        self._run("DELETE FROM %s WHERE amigo_id = %%s; INSERT INTO %s (%s) VALUES (%s)" % (
            gallery.table, gallery.table, ",".join(names), ",".join(["%s"] * len(names))),
            [amigo_id] + [values[n] for n in names])
        return amigo_id, name

    def delete_photo(self, gallery_id, amigo_id):
        gallery = self._galleries[gallery_id]
        self._run("DELETE FROM %s WHERE amigo_id = %%s" % gallery.table, [amigo_id])
        gallery.storage.pop(amigo_id, None)
        return gallery.files.pop(amigo_id, None) is not None

    def photos(self, gallery_id):
        """{amigo_id: row} as they are in the database."""
        return {r["amigo_id"]: r for r in self.sql(
            "SELECT *%s FROM %s" % (", ST_AsText(location) AS place", "gallery_%d" % gallery_id))}

    def move_to_storage(self, gallery_id):
        """What the server does some minutes after an upload: rows change, facts do not."""
        gallery = self._galleries[gallery_id]
        self._run("UPDATE %s SET s3_filename = filename" % gallery.table)
        for amigo_id, (_, data) in gallery.files.items():
            gallery.storage.setdefault(amigo_id, data)      # it is not moved a second time

    def related_tables(self, ds, base):
        out = []
        for gallery in self._galleries.values():
            if gallery.dataset_id == ds.id:
                rows = self._run("SELECT md5(string_agg(t.amigo_id || coalesce(t.filename, ''), "
                                 "',' ORDER BY amigo_id)) FROM %s t" % gallery.table)[0]
                out.append({"id": gallery.id, "name": gallery.name, "type": "gallery",
                            "table_name": gallery.table, "master_state": rows[0][0] or "0" * 32,
                            "url": "%s/related_tables/%d" % (base, gallery.id)})
        return out

    def set_info(self, ds_id, **info):
        """Change fields of the dataset list, e.g. read_only=True."""
        self._datasets[ds_id].info.update(info)

    @staticmethod
    def _complete(column):
        col = {"nullable": True, "default": None, "editable": True, "visible": True}
        col.update(column)
        col["name"] = col["name"].lower()
        if col["type"] not in PG_TYPES:
            raise ValueError("unknown column type %r" % col["type"])
        if col["type"] == "geometry":
            col["geometry_type"] = col.get("geometry_type", "POINT").upper()
        return col

    @staticmethod
    def _type_sql(ds, col):
        if col["type"] == "geometry":
            return "geometry(%s,%d)" % (col["geometry_type"], ds.srid)
        if col["type"] == "string" and col.get("max_length"):
            return "varchar(%d)" % col["max_length"]
        return PG_TYPES[col["type"]]

    @staticmethod
    def _default_sql(col):
        default = col.get("default")
        if default == "GENERATE_UUID":
            return "replace(uuid_generate_v4()::text, '-', '')"
        if col.get("auto_populate") or col.get("auto_update"):
            if col["type"] in ("datetime", "date", "time"):
                return "now()"
            if col["type"] == "string":
                return "'tester@example.com'"
        if default is None:
            return None
        text = str(default).lower() if isinstance(default, bool) else str(default)
        return "'%s'::%s" % (text.replace("'", "''"), PG_TYPES[col["type"]])

    def _column_sql(self, ds, col):
        name = quote(col["name"])
        not_null = "" if col["nullable"] else " NOT NULL"
        if col.get("default") == "SEQUENCE":
            return "%s %s%s" % (name, "bigserial" if col["type"] == "bigint" else "serial", not_null)
        default = self._default_sql(col)
        related = ' REFERENCES dataset_%d ("amigo_id") ON DELETE %s' % (
            col["related_to"], "SET NULL" if col["nullable"] else "CASCADE"
        ) if col.get("related_to") else ""
        return "%s %s%s%s%s%s" % (
            name, self._type_sql(ds, col), " DEFAULT " + default if default else "", not_null,
            " UNIQUE" if col["name"] == "amigo_id" else "", related)

    def _insert(self, ds, rows):
        if not rows:
            return
        names = [col["name"] for col in ds.columns if any(col["name"] in row for row in rows)]
        if set().union(*rows) - set(names):
            raise KeyError("rows have columns that are not in the schema")
        if not names:
            names = ["amigo_id"]
        cols = [ds.column(name) for name in names]
        conn = self._pool.getconn()
        try:
            with conn, conn.cursor() as cur:
                for start in range(0, len(rows), 1000):
                    values = []
                    for row in rows[start:start + 1000]:
                        cells = []
                        for col in cols:
                            if col["name"] not in row:
                                cells.append("DEFAULT")
                            else:
                                cells.append(self._cell(ds, cur, col, row[col["name"]]))
                        values.append("(%s)" % ",".join(cells))
                    cur.execute("INSERT INTO %s (%s) VALUES %s" % (
                        ds.table, ",".join(map(quote, names)), ",".join(values)))
        finally:
            self._pool.putconn(conn)

    @staticmethod
    def _cell(ds, cur, col, value):
        if col["type"] == "geometry" and value is not None:
            if not re.match(r"SRID=|[0-9A-Fa-f]+$", value):
                value = "SRID=%d;%s" % (ds.srid, value)
            text = cur.mogrify("%s::geometry", (value,)).decode()
            return "ST_Multi(%s)" % text if col["geometry_type"].startswith("MULTI") else text
        return cur.mogrify("%s::" + PG_TYPES[col["type"]], (value,)).decode()

    # -- schema changes -----------------------------------------------------
    def add_column(self, ds_id, column, **more):
        """add_column(ds, {"name":..,"type":..}) or add_column(ds, "name", type=..)."""
        column = dict(column, **more) if isinstance(column, dict) else dict(more, name=column)
        with self.lock:
            ds = self._datasets[ds_id]
            col = self._complete(column)
            self._run("ALTER TABLE %s ADD COLUMN %s" % (ds.table, self._column_sql(ds, col)))
            ds.columns.append(col)
        self._touch([ds_id])

    def drop_column(self, ds_id, name):
        with self.lock:
            ds = self._datasets[ds_id]
            col = ds.column(name)
            self._run("ALTER TABLE %s DROP COLUMN %s" % (ds.table, quote(name)))
            ds.columns.remove(col)
        self._touch([ds_id])

    def alter_column(self, ds_id, name, /, **changes):
        """Change type, nullable, default, max_length, alias, choices, editable..."""
        if changes.get("name", name) != name:
            raise ValueError("columns cannot be renamed")
        with self.lock:
            ds = self._datasets[ds_id]
            old = ds.column(name)
            new = self._complete(dict(old, **changes))
            column = "ALTER TABLE %s ALTER COLUMN %s " % (ds.table, quote(name))
            statements = []
            if self._type_sql(ds, new) != self._type_sql(ds, old):
                using = ("ST_Multi(%s)" if new.get("geometry_type", "").startswith("MULTI")
                         else "%%s::%s" % PG_TYPES[new["type"]]) % quote(name)
                statements += [column + "DROP DEFAULT",
                               column + "TYPE %s USING %s" % (self._type_sql(ds, new), using)]
            if new["default"] != "SEQUENCE":
                default = self._default_sql(new)
                statements.append(column + ("SET DEFAULT " + default if default else "DROP DEFAULT"))
            if new["nullable"] != old["nullable"]:
                statements.append(column + ("DROP" if new["nullable"] else "SET") + " NOT NULL")
            if statements:
                self._run(";".join(statements))
            ds.columns[ds.columns.index(old)] = new
        self._touch([ds_id])

    def vacuum_freeze(self, ds_id):
        """What PostgreSQL does by itself, sooner or later, to rows that stay unchanged."""
        conn = psycopg2.connect(self._pg.dsn(self._database))
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("VACUUM FREEZE " + self._datasets[ds_id].table)
        finally:
            conn.close()

    # -- jobs ---------------------------------------------------------------
    def submit(self, work):
        """Run work() later, as the API's jobs do. Returns the job hash, None if throttled."""
        with self.lock:
            self._jobs = [job for job in self._jobs if job.is_alive()]
            if self.unfinished_jobs + len(self._jobs) >= 10:
                return None

            def run():
                self.stopping.wait(self.job_delay)
                if self.stopping.is_set():
                    return
                try:
                    work()
                except Exception as exc:    # jobs fail out of sight of the client
                    self.job_errors.append("%s: %s" % (type(exc).__name__, exc))
            job = threading.Thread(target=run, daemon=True)
            job.start()
            self._jobs.append(job)
        return uuid.uuid4().hex

    # -- master state -------------------------------------------------------
    @staticmethod
    def _now():
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def _touch(self, ids):
        with self.lock:
            for ds_id in ids:
                ds = self._datasets.get(ds_id)
                if ds:
                    ds.updated = self._now()
                    ds.due.append((time.monotonic() + self.state_delay, uuid.uuid4().hex))

    def master(self, ds_id):
        """The master state clients see right now."""
        with self.lock:
            ds = self._datasets[ds_id]
            while ds.due and ds.due[0][0] <= time.monotonic():
                new = ds.due.pop(0)[1]
                if ds.has_states:
                    ds.master = new
            return ds.master

    def settle(self):
        """Make every delayed master state visible now, instead of sleeping."""
        with self.lock:
            for ds in self._datasets.values():
                ds.due = [(0, value) for _, value in ds.due]

    def no_states(self, ds_id, master=None):
        """The dataset has no state tree: master is None or the text "None" for good."""
        ds = self._datasets[ds_id]
        ds.has_states, ds.master = False, master

    # -- what the HTTP side reads --------------------------------------------
    def dataset(self, project_id, ds_id):
        ds = self._datasets.get(ds_id)
        return ds if ds and ds.project_id == project_id else None

    def project_datasets(self, project_id):
        with self.lock:
            return [ds for ds in self._datasets.values() if ds.project_id == project_id]

    def describe(self, ds, base):
        """One entry of the dataset list."""
        geometry = ds.geometry
        box = ""
        if geometry:
            extent = self._run(
                "SELECT ST_XMin(e), ST_YMin(e), ST_XMax(e), ST_YMax(e) FROM (SELECT "
                "ST_Extent(ST_Transform(%s, 4326)) AS e FROM %s) s" % (
                    quote(geometry["name"]), ds.table))[0][0]
            if extent[0] is not None:
                box = "%r %r,%r %r" % extent
        text = next((c["name"] for c in ds.columns
                     if c["type"] == "string" and c["name"] != "amigo_id"), "amigo_id")
        url = "%s/projects/%d/datasets/%d" % (base, ds.project_id, ds.id)
        info = {
            "id": ds.id, "url": url, "name": ds.name, "type": "vector",
            "geo_type": GEO_TYPES.get(geometry["geometry_type"], "geometry") if geometry else None,
            "wkt_geo_type": geometry["geometry_type"] if geometry else None,
            "geometry_column": geometry["name"] if geometry else None,
            "master_state": self.master(ds.id), "schema_hash": ds.schema_hash,
            "read_only": False, "record_owner_updates_only": False, "visible": True,
            "boundingbox": box, "preview_image": url + "/preview.png",
            "last_updated": ds.updated, "table_name": ds.table, "display_field": text,
            "related_table_count": sum(
                g.dataset_id == ds.id for g in list(self._galleries.values())), "online_only": False,
        }
        info.update(ds.info)
        return info

    def relationships(self, ds):
        """What /relationships lists: links with other datasets, in both directions."""
        with self.lock:
            return [{"id": child.id * 1000 + i, "is_join": False, "primary_key": "amigo_id",
                     "primary_dataset_id": parent.id, "primary_dataset_name": parent.name,
                     "foreign_dataset_id": child.id, "foreign_dataset_name": child.name,
                     "foreign_key": col["name"], "orphans_allowed": col["nullable"]}
                    for child in self._datasets.values() for i, col in enumerate(child.columns)
                    for parent in [self._datasets.get(col.get("related_to"))]
                    if parent and ds in (parent, child)]

    def feature_count(self, ds):
        return self._run("SELECT count(*) FROM " + ds.table)[0][0][0]

    # -- faults -------------------------------------------------------------
    def fail_next(self, kind, n=1, match=None):
        """Make the next n requests fail; match is a regex searched in Request.text.

        500_before        500, nothing was done
        500_after_commit  the request is carried out, then 500
        drop_connection   the request is carried out, then the connection closes
        timeout           the request is carried out, then no answer comes
        429               throttled, nothing was done
        """
        if kind not in FAULTS:
            raise ValueError("unknown fault %r, use one of %s" % (kind, ", ".join(FAULTS)))
        with self.lock:
            self._faults.append(Fault(kind, n, re.compile(match or "", re.S)))

    def clear_faults(self):
        with self.lock:
            self._faults = []

    def take_fault(self, request):
        with self.lock:
            for fault in self._faults:
                if fault.n > 0 and fault.match.search(request.text):
                    fault.n -= 1
                    return fault.kind
        return ""
