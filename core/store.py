"""One checked-out dataset: a GeoPackage that remembers its own edits.

QGIS edits the ``data`` table like any other GeoPackage layer. Triggers inside
the file record what a row looked like before its first local change, so edits
are tracked whichever tool makes them (edit session, field calculator,
Processing, ogr2ogr), and also while the plugin is not running.

    data        the layer
    ac_meta     facts about the checkout ("state" is "filling" until complete)
    ac_ver      rows known to the server and the version we have of them
    ac_base     rows with a pending change, as they were before it
    ac_theirs   the server's side of an unresolved conflict
    ac_error    rows the server rejected, and why
    ac_orphans  pending edits that lost their column

A version that starts with "~" means "read this row again": something about it
is not known yet (a column was added, or we saved it and have not read the
result back). It is written in the same transaction as the cause, so a crash
cannot lose it.
"""
import json
import os
import re
import sqlite3
import struct
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from . import geometry as geom
from .errors import AmigoError, CheckoutBusy
from .schema import DatasetLink, Schema, diff_schema, to_local, values_equal

FORMAT_VERSION = 1
TRANSACTION_ROWS = 2000
GEOMETRY_COLUMN_TYPES = (
    "GEOMETRY", "POINT", "LINESTRING", "POLYGON", "MULTIPOINT", "MULTILINESTRING",
    "MULTIPOLYGON", "GEOMETRYCOLLECTION")
_TRACKING = ("ac_insert", "ac_update", "ac_keep_id", "ac_delete", "ac_names")

# Declared type of a column the user added in QGIS -> AmigoCloud type.
_LOCAL_TYPES = {
    "TEXT": "string", "BOOLEAN": "boolean", "TINYINT": "integer", "SMALLINT": "integer",
    "MEDIUMINT": "integer", "INT": "bigint", "INTEGER": "bigint", "FLOAT": "float",
    "DOUBLE": "float", "REAL": "float", "DATE": "date", "DATETIME": "datetime",
}
# A local column can become a server column of these types without losing values.
_FITS = {
    "string": ("string",), "boolean": ("boolean", "integer", "bigint"),
    "integer": ("integer", "bigint", "float"), "bigint": ("bigint",),
    "float": ("float",), "date": ("date", "datetime"), "datetime": ("datetime",),
}


# -- what the rest of the plugin sees ----------------------------------------

@dataclass
class FieldChange:
    """``label`` and ``names`` say what the layer's form shows for the column and
    for its values. ``writable`` False: AmigoCloud lets nobody change it."""
    column: str
    before: Any
    after: Any
    label: str = ""
    names: dict = field(default_factory=dict)
    writable: bool = True


@dataclass
class Change:
    """A pending change. ``op``: 'I' added, 'U' edited, 'D' deleted."""
    amigo_id: str
    op: str
    fields: List[FieldChange]
    geometry_changed: bool
    label: str
    error: str = ""             # why the server rejected it last time
    fid: Optional[int] = None   # row in the layer; None when deleted
    row: str = ""               # of a photo: the amigo_id of the row it belongs to

    @property
    def can_be_saved(self):
        return (self.op != "U" or self.geometry_changed
                or any(f.writable for f in self.fields))


@dataclass
class Counts:
    """added/edited/deleted can be checked in (rejected ones are among them).
    Rows in conflict are counted only in ``conflicts``."""
    added: int = 0
    edited: int = 0
    deleted: int = 0
    conflicts: int = 0
    rejected: int = 0
    orphans: int = 0

    @property
    def total(self):
        return self.added + self.edited + self.deleted


@dataclass
class ConflictField:
    column: str
    base: Any
    mine: Any
    theirs: Any
    is_geometry: bool = False
    label: str = ""             # as in FieldChange
    names: dict = field(default_factory=dict)


@dataclass
class Conflict:
    """``kind``: 'edited' (both edited), 'deleted_here' (deleted here, edited on
    AmigoCloud) or 'deleted_there' (edited here, deleted on AmigoCloud)."""
    amigo_id: str
    kind: str
    label: str
    fields: List[ConflictField]
    fid: Optional[int] = None


@dataclass
class Orphan:
    amigo_id: str
    column: str
    value: Any
    reason: str
    at: str


@dataclass
class LocalColumn:
    """A column the user added in QGIS. ``type`` is None if AmigoCloud has no
    matching type."""
    name: str
    type: Optional[str]
    max_length: Optional[int] = None


@dataclass
class Snapshot:
    """A pending row, frozen at the moment it is about to be sent."""
    amigo_id: str
    op: str
    ver: Optional[str]
    base: dict
    values: dict            # {} when deleted
    changed: List[str]      # columns that differ from base, geometry included


@dataclass
class Applied:
    added: int = 0
    changed: int = 0
    removed: int = 0
    merged: int = 0         # pending rows that also took changes from the server
    conflicts: List[str] = field(default_factory=list)

    def add(self, other):
        self.added += other.added
        self.changed += other.changed
        self.removed += other.removed
        self.merged += other.merged
        self.conflicts += other.conflicts


def checkout_path(root, host, project_id, dataset_id):
    folder = re.sub(r"[^A-Za-z0-9.-]", "_", host)
    return os.path.join(root, folder, "p%d" % int(project_id), "d%d.gpkg" % int(dataset_id))


def remove_files(path):
    """Delete a checkout file with its SQLite side files."""
    for suffix in ("-wal", "-shm", "-journal", ""):
        try:
            os.remove(str(path) + suffix)
        except FileNotFoundError:
            pass


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _q(name):
    return '"%s"' % name.replace('"', '""')


# -- taking turns with QGIS --------------------------------------------------

_turn = threading.Condition()
_open_files = {}    # path -> number of open connections of this module
_reserved = {}      # path -> the thread that wants no other connection now


def reserve(path, timeout=10.0):
    """Wait until no other thread has the checkout open, and keep it that way
    until release(). QGIS needs this while it enters or leaves edit mode; the
    description of Checkout says why. False: gave up waiting."""
    with _turn:
        _reserved[path] = threading.get_ident()
        return _turn.wait_for(lambda: not _open_files.get(path), timeout)


def release(path):
    with _turn:
        _reserved.pop(path, None)
        _turn.notify_all()


def _enter(path):
    with _turn:
        if not _turn.wait_for(lambda: _reserved.get(path) in (None, threading.get_ident()), 60):
            raise CheckoutBusy()
        _open_files[path] = _open_files.get(path, 0) + 1


def _leave(path):
    with _turn:
        _open_files[path] -= 1
        if not _open_files[path]:
            del _open_files[path]
        _turn.notify_all()


# -- the file ----------------------------------------------------------------

class Checkout:
    """Use as a context manager. One instance per thread.

    Do not keep the file open while waiting for something else. If a connection
    is still there when QGIS leaves edit mode, the file stays in WAL mode, and
    then another program that opens it can undo what was saved: GDAL drops this
    process's file locks whenever it looks at the file. close() may be called at
    any time; the next use opens the file again. reserve() keeps connections away
    while QGIS changes modes.
    """

    def __init__(self, path, patience=5):
        """``patience``: seconds to wait for another program that uses the file."""
        self.path = str(path)
        self._patience = patience
        self._conn = None
        self._db        # fail now if the file is not there

    @property
    def _db(self):
        if self._conn is None:
            uri = Path(self.path).absolute().as_uri() + "?mode=rw"
            _enter(self.path)
            try:
                self._conn = sqlite3.connect(uri, uri=True, timeout=self._patience,
                                             isolation_level=None)
            except BaseException as exc:
                _leave(self.path)
                if isinstance(exc, sqlite3.OperationalError):
                    raise AmigoError("The checkout file is missing or cannot be opened.") from None
                raise
            geom.register_sqlite_functions(self._conn)
        return self._conn

    @classmethod
    def create(cls, path, info, schema, srid=4326, bbox=None, host="", project_id=0,
               project_name="", permission="", schema_hash=None, gallery_id=None):
        """A new, empty checkout in state "filling". ``bbox``: (w, s, e, n) or None."""
        names = [c.name.lower() for c in schema.data_columns] + ["amigo_id", "_fid"]
        if schema.geometry:
            names.append(schema.geometry.name.lower())
        if len(set(names)) != len(names):
            raise AmigoError("This dataset has columns whose names differ only in upper and "
                             "lower case. A local copy cannot hold both.")
        if os.path.exists(path):
            raise AmigoError("This dataset is already checked out.")
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # Built under another name, so a file at ``path`` always has its tables.
        part = str(path) + ".part"
        remove_files(part)
        open(part, "wb").close()
        self = cls(part)
        try:
            self._build(schema, int(srid or 0), info)
            self.set_meta(
                format=FORMAT_VERSION, host=host, project_id=project_id,
                project_name=project_name, dataset_id=info.id, dataset_name=info.name,
                gallery_id=gallery_id,      # see photos.py
                geo_type=getattr(info, "geo_type", None) or "",
                display_field=getattr(info, "display_field", None) or "",
                read_only=int(bool(getattr(info, "read_only", False))),
                schema=schema.to_json(), schema_hash=schema_hash, master_state=None,
                srid=int(srid or 0), bbox=json.dumps(list(bbox)) if bbox else None,
                permission=permission, applying=0, checked_out_at=now(), synced_at=None,
                state="filling")
            self.close()
            os.replace(part, path)
        except BaseException:
            self.close()
            remove_files(part)
            raise
        return cls.open(path)

    @classmethod
    def open(cls, path, patience=5):
        self = cls(path, patience)
        try:
            version = self.meta.get("format")
            if version is None:
                raise AmigoError("This file is not an AmigoCloud checkout.")
            if version > FORMAT_VERSION:
                raise AmigoError("This checkout was made by a newer version of the plugin.")
            self._load_schema()
            if self.meta["state"] == "ready":
                self._repair()
        except sqlite3.DatabaseError as exc:
            self.close()
            if _is_busy(exc):
                raise CheckoutBusy() from None
            if isinstance(exc, sqlite3.OperationalError) and "no such table" not in str(exc):
                raise AmigoError("The checkout file could not be read (%s)." % exc) from None
            raise AmigoError("This file is not an AmigoCloud checkout.") from None
        except BaseException:
            self.close()
            raise
        return self

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            _leave(self.path)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- meta

    @property
    def meta(self):
        """All facts as a dict, read fresh from the file."""
        out = dict(self._db.execute("SELECT k, v FROM ac_meta"))
        if out.get("bbox"):
            out["bbox"] = tuple(json.loads(out["bbox"]))
        return out

    def set_meta(self, **values):
        with self._transaction(applying=False):
            self._set_meta(**values)

    def _set_meta(self, **values):
        self._db.executemany("INSERT OR REPLACE INTO ac_meta VALUES (?, ?)", values.items())

    def _load_schema(self):
        meta = self.meta
        self.schema = Schema.from_json(meta["schema"])
        self._display = meta["display_field"]
        self._cols = list(self.schema.data_columns)
        if self.schema.geometry:
            self._cols.append(self.schema.geometry)
        self._geom = self.schema.geometry_column
        self._names = [c.name for c in self._cols]
        self._list = "".join(", " + _q(n) for n in self._names)
        self._shown = {c.name: (c.label, c.names) for c in self._cols}

    # -- transactions

    @contextmanager
    def _transaction(self, applying=True):
        """A short write transaction. With ``applying`` the edit triggers rest;
        the flag never leaves the transaction, so QGIS edits stay tracked."""
        db = self._db
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if _is_busy(exc):
                raise CheckoutBusy() from None
            raise
        try:
            if applying:
                db.execute("UPDATE ac_meta SET v = 1 WHERE k = 'applying'")
            yield
            if applying:
                db.execute("UPDATE ac_meta SET v = 0 WHERE k = 'applying'")
            db.execute("COMMIT")
        except BaseException as exc:
            if db.in_transaction:
                db.execute("ROLLBACK")
            if isinstance(exc, sqlite3.OperationalError) and _is_busy(exc):
                raise CheckoutBusy() from None
            raise

    # -- building the GeoPackage

    def _build(self, schema, srid, info):
        db = self._db
        db.execute("PRAGMA application_id = 0x47504B47")     # "GPKG"
        db.execute("PRAGMA user_version = 10300")
        with self._transaction(applying=False):
            for statement in _GEOPACKAGE_TABLES:
                db.execute(statement)
            db.executemany("INSERT INTO gpkg_spatial_ref_sys VALUES (?,?,?,?,?,?)", _SRS)
            db.execute("INSERT INTO gpkg_contents (table_name, data_type, identifier) "
                       "VALUES ('data', 'attributes', ?)", (info.name,))
            columns = "".join(", %s %s" % (_q(c.name), c.gpkg_type) for c in schema.data_columns)
            db.execute('CREATE TABLE data (_fid INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL, '
                       'amigo_id TEXT%s)' % columns)
            # Not UNIQUE: pasting a copy must reach the trigger that gives it a new id.
            db.execute("CREATE INDEX ac_data_id ON data (amigo_id)")
            db.execute("CREATE TABLE ac_meta (k TEXT PRIMARY KEY, v BLOB)")
            db.execute("CREATE TABLE ac_ver (amigo_id TEXT PRIMARY KEY, ver TEXT) WITHOUT ROWID")
            # Control columns have a prefix so they cannot clash with dataset columns.
            db.execute("CREATE TABLE ac_base (amigo_id TEXT PRIMARY KEY, _ac_op TEXT%s)" % columns)
            db.execute("CREATE TABLE ac_theirs (amigo_id TEXT PRIMARY KEY, _ac_ver TEXT, "
                       "_ac_gone INTEGER%s)" % columns)
            db.execute("CREATE TABLE ac_error (amigo_id TEXT PRIMARY KEY, message TEXT)")
            db.execute('CREATE TABLE ac_orphans (amigo_id TEXT, "column" TEXT, value BLOB, '
                       "reason TEXT, at TEXT)")
            if schema.geometry:
                self._add_geometry(schema.geometry, srid)

    def _add_geometry(self, col, srid):
        """Add the geometry column to all tables and register it."""
        db = self._db
        kind = re.sub(r"\s*(ZM|Z|M)$", "", col.gpkg_type)
        if kind not in GEOMETRY_COLUMN_TYPES:
            kind = "GEOMETRY"
        for table in ("data", "ac_base", "ac_theirs"):
            db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, _q(col.name), kind))
        if srid not in (4326, 3857, 0, -1):
            # GDAL looks the definition up by its EPSG code.
            db.execute("INSERT OR IGNORE INTO gpkg_spatial_ref_sys VALUES (?,?,?,?,?,?)",
                       ("EPSG:%d" % srid, srid, "EPSG", srid, "undefined", None))
        db.execute("UPDATE gpkg_contents SET data_type = 'features', srs_id = ?", (srid,))
        db.execute("INSERT INTO gpkg_geometry_columns VALUES ('data', ?, ?, ?, 0, 0)",
                   (col.name, kind, srid))

    def _add_rtree(self):
        """Spatial index with the triggers of GeoPackage 1.3."""
        if not self._geom:
            return
        db, name = self._db, self._geom
        words = {"t": _q("rtree_data_" + name), "c": _q(name), "i": '"_fid"'}
        db.execute("CREATE VIRTUAL TABLE %(t)s USING rtree(id, minx, maxx, miny, maxy)" % words)
        db.execute("INSERT INTO %(t)s SELECT %(i)s, ST_MinX(%(c)s), ST_MaxX(%(c)s), "
                   "ST_MinY(%(c)s), ST_MaxY(%(c)s) FROM data "
                   "WHERE %(c)s NOT NULL AND NOT ST_IsEmpty(%(c)s)" % words)
        for suffix, body in _RTREE_TRIGGERS:
            words["n"] = _q("rtree_data_%s_%s" % (name, suffix))
            db.execute(("CREATE TRIGGER %(n)s " + body) % words)
        db.execute("INSERT INTO gpkg_extensions VALUES ('data', ?, 'gpkg_rtree_index', "
                   "'http://www.geopackage.org/spec120/#extension_rtree', 'write-only')", (name,))

    def _drop_geometry(self, name):
        db = self._db
        for suffix, _ in _RTREE_TRIGGERS:
            db.execute("DROP TRIGGER IF EXISTS " + _q("rtree_data_%s_%s" % (name, suffix)))
        db.execute("DROP TABLE IF EXISTS " + _q("rtree_data_" + name))
        db.execute("DELETE FROM gpkg_extensions WHERE column_name = ?", (name,))
        db.execute("DELETE FROM gpkg_geometry_columns")
        db.execute("UPDATE gpkg_contents SET data_type = 'attributes', srs_id = NULL, "
                   "min_x = NULL, min_y = NULL, max_x = NULL, max_y = NULL")

    def _note_shapes(self, shapes):
        """Keep the registered geometry type true to what is stored. A shape
        with heights in a layer declared flat would lose them when edited."""
        row = self._db.execute(
            "SELECT geometry_type_name, z, m FROM gpkg_geometry_columns").fetchone()
        if not row:
            return
        kind, z, m = row
        for code in shapes:
            dims, base = divmod(code, 1000)
            z, m = z or int(dims in (1, 3)), m or int(dims in (2, 3))
            if base in (5, 6) and kind == GEOMETRY_COLUMN_TYPES[base - 3]:
                kind = GEOMETRY_COLUMN_TYPES[base]
            elif base == 4 and kind == "POINT":
                kind = "MULTIPOINT"
        if (kind, z, m) != row:
            self._db.execute("UPDATE gpkg_geometry_columns SET geometry_type_name = ?, "
                             "z = ?, m = ?", (kind, z, m))

    # -- tracking triggers. They also run inside QGIS, so only built-in functions.

    def _create_triggers(self):
        db = self._db
        idle = "(SELECT v FROM ac_meta WHERE k = 'applying') = 0"
        rest = "UPDATE ac_meta SET v = 1 WHERE k = 'applying';"
        wake = "UPDATE ac_meta SET v = 0 WHERE k = 'applying';"
        cols = [_q(n) for n in self._names]
        names = "".join(", " + c for c in cols)
        old = "".join(", OLD." + c for c in cols)
        new_id = "(SELECT amigo_id FROM data WHERE _fid = NEW._fid)"
        # Not INSERT OR IGNORE: an outer statement with OR REPLACE overrides that.
        known = "EXISTS (SELECT 1 FROM ac_base WHERE amigo_id = %s)"
        db.execute("""CREATE TRIGGER ac_insert AFTER INSERT ON data WHEN %s BEGIN
            %s
            UPDATE data SET amigo_id = lower(hex(randomblob(16))) WHERE _fid = NEW._fid AND (
                amigo_id IS NULL OR length(amigo_id) <> 32 OR amigo_id GLOB '*[^0-9a-f]*'
                OR EXISTS (SELECT 1 FROM data d
                           WHERE d.amigo_id = NEW.amigo_id AND d._fid <> NEW._fid));
            %s
            UPDATE ac_base SET _ac_op = 'U' WHERE amigo_id = %s AND _ac_op = 'D';
            INSERT INTO ac_base (amigo_id, _ac_op) SELECT %s, 'I' WHERE NOT %s;
            END""" % (idle, rest, wake, new_id, new_id, known % new_id))
        if cols:
            differs = " OR ".join("OLD.%s IS NOT NEW.%s" % (c, c) for c in cols)
            db.execute("""CREATE TRIGGER ac_update AFTER UPDATE OF %s ON data
                WHEN %s AND (%s) BEGIN
                INSERT INTO ac_base (amigo_id, _ac_op%s)
                    SELECT OLD.amigo_id, 'U'%s WHERE NOT %s;
                END""" % (", ".join(cols), idle, differs, names, old, known % "OLD.amigo_id"))
            # Never fires. SQLite rewrites the names in it when somebody renames
            # a column in QGIS, which tells _repair() what the old name was.
            db.execute("CREATE TRIGGER ac_names AFTER UPDATE OF %s ON data WHEN 0 "
                       "BEGIN SELECT 1; END" % ", ".join(cols))
        db.execute("""CREATE TRIGGER ac_keep_id AFTER UPDATE OF amigo_id ON data
            WHEN %s AND OLD.amigo_id IS NOT NEW.amigo_id BEGIN
            %s
            UPDATE data SET amigo_id = OLD.amigo_id WHERE _fid = NEW._fid;
            %s
            END""" % (idle, rest, wake))
        db.execute("""CREATE TRIGGER ac_delete AFTER DELETE ON data WHEN %s BEGIN
            DELETE FROM ac_error WHERE amigo_id = OLD.amigo_id;
            INSERT INTO ac_base (amigo_id, _ac_op%s) SELECT OLD.amigo_id, 'D'%s WHERE NOT %s;
            DELETE FROM ac_base WHERE amigo_id = OLD.amigo_id AND _ac_op = 'I';
            UPDATE ac_base SET _ac_op = 'D' WHERE amigo_id = OLD.amigo_id;
            END""" % (idle, names, old, known % "OLD.amigo_id"))

    def _drop_triggers(self):
        for name in _TRACKING:
            self._db.execute("DROP TRIGGER IF EXISTS " + name)

    def _repair(self):
        """Undo column renames made in QGIS (AmigoCloud cannot rename columns)
        and put back missing triggers."""
        have = dict(self._db.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"))
        wanted = [n for n in _TRACKING if self._names or n not in ("ac_update", "ac_names")]
        renamed = []
        if self._names and "ac_names" in have:
            listed = have["ac_names"].split(" OF ", 1)[1].rsplit(" ON ", 1)[0]
            found = [n.replace('""', '"') for n in re.findall(r'"((?:[^"]|"")*)"', listed)]
            if len(found) == len(self._names):
                renamed = [(a, b) for a, b in zip(found, self._names) if a != b]
        if not renamed and all(n in have for n in wanted):
            return
        with self._transaction():
            self._drop_triggers()
            for index, (current, _) in enumerate(renamed):      # two steps, for swaps
                self._db.execute("ALTER TABLE data RENAME COLUMN %s TO _ac_tmp%d" % (
                    _q(current), index))
            for index, (_, wanted_name) in enumerate(renamed):
                self._db.execute("ALTER TABLE data RENAME COLUMN _ac_tmp%d TO %s" % (
                    index, _q(wanted_name)))
            self._create_triggers()

    # -- filling

    def finish_fill(self):
        """The first download is complete: index it and start tracking edits."""
        with self._transaction():
            self._add_rtree()
            self._create_triggers()
            self._set_meta(state="ready")

    def finish_sync(self, **meta):
        """Bookkeeping after server changes were applied."""
        with self._transaction(applying=False):
            if self._geom:
                box = self._db.execute(
                    "SELECT min(minx), min(miny), max(maxx), max(maxy) FROM "
                    + _q("rtree_data_" + self._geom)).fetchone()
                self._db.execute("UPDATE gpkg_contents SET min_x = ?, min_y = ?, max_x = ?, "
                                 "max_y = ?", box)
            self._db.execute("UPDATE gpkg_contents SET last_change = "
                             "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')")
            self._set_meta(synced_at=now(), **meta)
            if not self.needs_reading():
                self._set_meta(new_columns=None)

    # -- reading rows

    def _rows(self, table, ids, extra=()):
        """{amigo_id: ({column: value}, *extra columns)} for the given ids."""
        lead = "".join(", " + e for e in extra)
        count = 1 + len(extra)
        out = {}
        for part in _chunks(list(ids), 500):
            query = "SELECT amigo_id%s%s FROM %s WHERE amigo_id IN (%s)" % (
                lead, self._list, table, ",".join("?" * len(part)))
            for row in self._db.execute(query, part):
                out[row[0]] = (dict(zip(self._names, row[count:])),) + tuple(row[1:count])
        return out

    def versions(self):
        """{amigo_id: version} for every row known to the server."""
        return dict(self._db.execute("SELECT amigo_id, ver FROM ac_ver"))

    def needs_reading(self):
        """True if some rows have to be read again (see the module text)."""
        return bool(self._db.execute(
            "SELECT EXISTS (SELECT 1 FROM ac_ver WHERE ver LIKE '~%')").fetchone()[0])

    def added_ids(self):
        return [r[0] for r in self._db.execute(
            "SELECT amigo_id FROM ac_base WHERE _ac_op = 'I' ORDER BY rowid")]

    def values(self, amigo_id):
        """{column: value} of a row of the layer, or None."""
        return self._rows("data", [amigo_id]).get(amigo_id, (None,))[0]

    def feature_count(self):
        return self._db.execute("SELECT count(*) FROM data").fetchone()[0]

    # -- pending changes

    def _equal(self, col, a, b):
        return a is b or (type(a) is type(b) and a == b) or values_equal(col, a, b)

    def _changed(self, before, after):
        return [c.name for c in self._cols
                if not self._equal(c, before[c.name], after[c.name])]

    def _pending(self, ids=None):
        """(id, op, fid, base, mine, error) of rows with a real change and no
        conflict, in the order the changes were first made."""
        base = "".join(", b." + _q(n) for n in self._names)
        mine = "".join(", d." + _q(n) for n in self._names)
        size = len(self._names)
        query = ("SELECT b.amigo_id, b._ac_op, d._fid, e.message%s%s FROM ac_base b "
                 "LEFT JOIN data d ON d.amigo_id = b.amigo_id "
                 "LEFT JOIN ac_error e ON e.amigo_id = b.amigo_id "
                 "WHERE NOT EXISTS (SELECT 1 FROM ac_theirs t WHERE t.amigo_id = b.amigo_id) "
                 % (base, mine))
        if ids is None:
            cursors = [self._db.execute(query + "ORDER BY b.rowid")]
        else:
            cursors = [self._db.execute(query + "AND b.amigo_id IN (%s) ORDER BY b.rowid"
                                        % ",".join("?" * len(part)), part)
                       for part in _chunks(list(ids), 500)]
        for cursor in cursors:
            for row in cursor:
                before = dict(zip(self._names, row[4:4 + size]))
                after = dict(zip(self._names, row[4 + size:]))
                changed = [] if row[1] == "D" else self._changed(before, after)
                if row[1] == "U" and not changed:
                    continue
                yield row[0], row[1], row[2], before, after, changed, row[3] or ""

    def _label(self, values, fid, amigo_id):
        value = values.get(self._display)
        if value not in (None, "") and not isinstance(value, bytes):
            return str(value)
        return "Row %d" % fid if fid is not None else "Row " + amigo_id[:8]

    def labels(self, ids):
        """{amigo_id: what people call the row}, also for rows deleted here."""
        out = {}
        for table, extra in (("ac_base", ()), ("data", ("_fid",))):
            for amigo_id, (values, *fid) in self._rows(table, ids, extra).items():
                out[amigo_id] = self._label(values, fid[0] if fid else None, amigo_id)
        return out

    def links(self):
        """The links with other datasets, as note_links() left them."""
        return [DatasetLink(**link) for link in json.loads(self.meta.get("links") or "[]")]

    def pending_ids(self, ids=None):
        return [row[0] for row in self._pending(ids)]

    def pending(self):
        """Net changes that can be checked in. An edit that was put back to its
        original value is not listed; rows in conflict are in conflicts()."""
        out = []
        writable = {c.name: c.writable for c in self._cols}
        for amigo_id, op, fid, before, after, changed, error in self._pending():
            if op == "D":
                fields = [FieldChange(c.name, before[c.name], None, *self._shown[c.name])
                          for c in self.schema.data_columns if before[c.name] is not None]
            else:
                fields = [FieldChange(n, before[n], after[n], *self._shown[n], writable[n])
                          for n in changed if n != self._geom]
            out.append(Change(amigo_id, op, fields, self._geom in changed,
                              self._label(before if op == "D" else after, fid, amigo_id),
                              error, fid))
        return out

    def counts(self):
        out = Counts()
        for _, op, _, _, _, _, error in self._pending():
            if op == "I":
                out.added += 1
            elif op == "U":
                out.edited += 1
            else:
                out.deleted += 1
            out.rejected += bool(error)
        out.conflicts, out.orphans = self._db.execute(
            "SELECT (SELECT count(*) FROM ac_theirs), (SELECT count(*) FROM ac_orphans)"
        ).fetchone()
        return out

    def snapshot(self, ids=None):
        """Pending rows as they are now, ready to send."""
        versions = self.versions()
        return [Snapshot(i, op, versions.get(i), before, {} if op == "D" else after, changed)
                for i, op, _, before, after, changed, _ in self._pending(ids)]

    def set_error(self, amigo_id, message):
        with self._transaction(applying=False):
            self._db.execute("INSERT OR REPLACE INTO ac_error VALUES (?, ?)", (amigo_id, message))

    def clear_errors(self, ids):
        with self._transaction(applying=False):
            self._db.executemany("DELETE FROM ac_error WHERE amigo_id = ?", [(i,) for i in ids])

    def set_aside_unwritable(self, ids=None):
        """Edits to columns the server fills or does not let anyone change can
        never be saved. Move them to ac_orphans and restore the column."""
        with self._transaction():
            for amigo_id, op, _, before, after, changed, _ in list(self._pending(ids)):
                fixed = {}
                for col in self._cols:
                    if col.name not in changed or col.writable or not _is_kept(col, op):
                        continue
                    self._orphan(amigo_id, col, after[col.name],
                                 "This column cannot be edited on AmigoCloud.")
                    fixed[col.name] = before[col.name]
                self._write("data", amigo_id, fixed)
                if op == "U" and len(fixed) == len(changed):
                    self._forget(amigo_id)

    def _orphan(self, amigo_id, col, value, reason):
        if col.type == "geometry" and value is not None:
            value = geom.gpkg_to_ewkb_hex(value, self.meta["srid"])
        self._db.execute("INSERT INTO ac_orphans VALUES (?,?,?,?,?)",
                         (amigo_id, col.name, value, reason, now()))

    def orphans(self):
        """Oldest first."""
        return [Orphan(*row) for row in self._db.execute(
            "SELECT * FROM ac_orphans ORDER BY rowid")]

    # -- small writes, only inside a transaction

    def _write(self, table, amigo_id, values):
        if values:
            self._db.execute("UPDATE %s SET %s WHERE amigo_id = ?" % (
                table, ", ".join(_q(n) + " = ?" for n in values)),
                list(values.values()) + [amigo_id])

    def _insert(self, table, lead, values):
        """``lead``: (amigo_id, control columns...) in table order."""
        control = {"data": (), "ac_base": ("_ac_op",), "ac_theirs": ("_ac_ver", "_ac_gone")}
        names = ("amigo_id",) + control[table]
        self._db.execute("INSERT OR REPLACE INTO %s (%s%s) VALUES (%s)" % (
            table, ", ".join(names), self._list, ",".join("?" * (len(names) + len(self._names)))),
            list(lead) + [values.get(n) for n in self._names])

    def _set_version(self, amigo_id, ver):
        self._db.execute("INSERT OR REPLACE INTO ac_ver VALUES (?, ?)", (amigo_id, ver))

    def _forget(self, amigo_id, tables=("ac_base", "ac_theirs", "ac_error")):
        for table in tables:
            self._db.execute("DELETE FROM %s WHERE amigo_id = ?" % table, (amigo_id,))

    # -- the server's changes

    def apply_remote(self, rows, gone_ids=(), prefer_mine=False):
        """Bring in rows read from the server and drop rows that are gone.

        ``rows`` are API rows with amigo_id, _v and all columns. Pending edits
        are merged column by column and never overwritten: what cannot be
        merged goes to ac_theirs. With ``prefer_mine`` the local value wins
        instead, in rows that still are as our own check-in left them.
        """
        total = Applied()
        for part in _chunks(list(rows), TRANSACTION_ROWS):
            with self._transaction():
                total.add(self._apply_rows(part, prefer_mine))
        for part in _chunks(list(gone_ids), TRANSACTION_ROWS):
            with self._transaction():
                total.add(self._apply_gone(part))
        return total

    def _apply_rows(self, rows, prefer_mine):
        done = Applied()
        if any(name not in rows[0] for name in self._names):
            raise AmigoError("The columns of this dataset changed on AmigoCloud. "
                             "Get updates again.", code="columns_changed")
        ids = [r["amigo_id"] for r in rows]
        mine, base = self._rows("data", ids), self._rows("ac_base", ids, ("_ac_op",))
        known = {}
        for part in _chunks(ids, 500):
            known.update(self._db.execute("SELECT * FROM ac_ver WHERE amigo_id IN (%s)"
                                          % ",".join("?" * len(part)), part))
        unread = set(json.loads(self.meta.get("new_columns") or "[]"))
        shapes, fresh = set(), []
        for row in rows:
            amigo_id, ver = row["amigo_id"], row["_v"]
            theirs = {c.name: to_local(c, row[c.name]) for c in self._cols}
            if self._geom and theirs[self._geom] is not None:
                shapes.add(_shape_code(theirs[self._geom]))
            new = unread if (known.get(amigo_id) or "").startswith("~") else ()
            if amigo_id in base:
                ours = prefer_mine and known.get(amigo_id) == "~" + ver
                self._merge(amigo_id, ver, theirs, base[amigo_id], mine.get(amigo_id),
                            ours, new, done)
                continue
            if amigo_id in mine:
                current = mine[amigo_id][0]
                differs = {n: v for n, v in theirs.items()
                           if type(v) is not type(current[n]) or v != current[n]}
                self._write("data", amigo_id, differs)
                done.changed += any(n not in new for n in differs)
            else:
                fresh.append([amigo_id] + list(theirs.values()))
                done.added += 1
            self._set_version(amigo_id, ver)
        if fresh:
            self._db.executemany("INSERT INTO data (amigo_id%s) VALUES (%s)" % (
                self._list, ",".join("?" * (len(self._names) + 1))), fresh)
        self._note_shapes(shapes)
        return done

    def _merge(self, amigo_id, ver, theirs, base_row, mine_row, prefer_mine, new, done):
        """Three-way merge of one row that has a pending change. ``new``: columns
        whose original value we never had, so they cannot count as changed."""
        base, op = base_row
        self._set_version(amigo_id, ver)
        if mine_row is None:                                    # deleted here
            conflict = not prefer_mine and any(
                not c.auto_update and c.name not in new
                and not self._equal(c, base[c.name], theirs[c.name])
                for c in self._cols)
            if not conflict:
                self._insert("ac_base", (amigo_id, "D"), theirs)
        else:
            mine, conflict = mine_row[0], False
            take, rebase = {}, {}
            for col in self._cols:
                name = col.name
                if self._equal(col, theirs[name], base[name]):
                    continue
                if self._equal(col, theirs[name], mine[name]):
                    rebase[name] = theirs[name]
                elif self._equal(col, mine[name], base[name]):
                    take[name] = rebase[name] = theirs[name]
                elif not col.writable:
                    if _is_kept(col, op):
                        self._orphan(amigo_id, col, mine[name],
                                     "This column cannot be edited on AmigoCloud.")
                    take[name] = rebase[name] = theirs[name]
                elif prefer_mine:
                    rebase[name] = theirs[name]
                else:
                    conflict = True
            self._write("data", amigo_id, take)
            self._write("ac_base", amigo_id, rebase)
            # The server has the row, so a row we thought was new is an edit now.
            self._db.execute("UPDATE ac_base SET _ac_op = 'U' WHERE amigo_id = ?", (amigo_id,))
            base.update(rebase)
            mine.update(take)
        if conflict:
            self._insert("ac_theirs", (amigo_id, ver, 0), theirs)
            done.conflicts.append(amigo_id)
            return
        self._forget(amigo_id, ("ac_theirs",))
        if mine_row is not None:
            if self._changed(base, mine):
                done.merged += bool(take)
            else:
                self._forget(amigo_id)
                done.changed += bool(take)

    def _apply_gone(self, ids):
        done = Applied()
        base, mine = self._rows("ac_base", ids, ("_ac_op",)), self._rows("data", ids)
        for amigo_id in ids:
            self._db.execute("DELETE FROM ac_ver WHERE amigo_id = ?", (amigo_id,))
            before, op = base.get(amigo_id, (None, None))
            if op == "I":
                continue
            if op == "U" and self._changed(before, mine[amigo_id][0]):
                self._insert("ac_theirs", (amigo_id, None, 1), {})
                done.conflicts.append(amigo_id)
                continue
            self._forget(amigo_id)
            if amigo_id in mine:
                self._db.execute("DELETE FROM data WHERE amigo_id = ?", (amigo_id,))
                done.removed += 1
        return done

    # -- after a check-in

    def mark_sent(self, sent, versions):
        """The server accepted these snapshots. What was sent becomes the base,
        so anything the user changed since then stays pending. ``versions``:
        {amigo_id: version} from the server; the rows still have to be read back
        with finish_push()."""
        for part in _chunks(list(sent), TRANSACTION_ROWS):
            with self._transaction():
                here = self._rows("data", [s.amigo_id for s in part])
                for snap in part:
                    amigo_id, present = snap.amigo_id, snap.amigo_id in here
                    self._forget(amigo_id)
                    if snap.op == "D":
                        self._db.execute("DELETE FROM ac_ver WHERE amigo_id = ?", (amigo_id,))
                        if present:         # put back while the deletion was on its way
                            self._insert("ac_base", (amigo_id, "I"), {})
                        continue
                    self._set_version(amigo_id, "~" + (versions.get(amigo_id) or ""))
                    if not present or self._changed(snap.values, here[amigo_id][0]):
                        self._insert("ac_base", (amigo_id, "U" if present else "D"), snap.values)

    def finish_push(self, rows, gone_ids=()):
        """Take the server's own version of rows that were just saved (defaults,
        normalised values), keeping newer local edits pending."""
        return self.apply_remote(rows, gone_ids, prefer_mine=True)

    # -- conflicts

    def conflicts(self):
        out = []
        theirs = {r[0]: r[1] for r in self._db.execute(
            "SELECT amigo_id, _ac_gone FROM ac_theirs ORDER BY rowid")}
        sides = self._rows("ac_theirs", theirs)
        base, mine = self._rows("ac_base", theirs), self._rows("data", theirs, ("_fid",))
        for amigo_id, gone in theirs.items():
            before, server = base[amigo_id][0], sides[amigo_id][0]
            here, fid = mine.get(amigo_id, (None, None))
            if gone:
                kind, names = "deleted_there", self._changed(before, here) if here else []
            elif here is None:
                kind, names = "deleted_here", self._changed(before, server)
            else:
                kind, names = "edited", self._conflicting(before, here, server)
            empty = dict.fromkeys(self._names)
            out.append(Conflict(
                amigo_id, kind, self._label(here or before, fid, amigo_id),
                [ConflictField(n, before[n], (here or empty)[n], (empty if gone else server)[n],
                               n == self._geom, *self._shown[n]) for n in names], fid))
        return out

    def _conflicting(self, base, mine, theirs):
        mine_changed, theirs_changed = self._changed(base, mine), self._changed(base, theirs)
        differ = self._changed(mine, theirs)
        return [n for n in differ if n in mine_changed and n in theirs_changed]

    def resolve(self, amigo_id, choices):
        """``choices``: "mine", "theirs" or {column: "mine"|"theirs"}. Columns in
        conflict that a dict leaves out stay in conflict."""
        with self._transaction():
            self._resolve(amigo_id, choices)

    def _resolve(self, amigo_id, choices):
        found = self._rows("ac_theirs", [amigo_id], ("_ac_ver", "_ac_gone")).get(amigo_id)
        if not found:
            return
        theirs, _, gone = found
        base = self._rows("ac_base", [amigo_id])[amigo_id][0]
        mine = self._rows("data", [amigo_id]).get(amigo_id, (None,))[0]
        if isinstance(choices, dict) and (gone or mine is None):
            # A deleted row has no columns to choose from: one answer for the row.
            answers = set(choices.values())
            if len(answers) != 1:
                raise AmigoError("Choose your version or AmigoCloud's for the whole row.")
            choices = answers.pop()
        if choices == "theirs":
            self._forget(amigo_id)
            if gone:
                self._db.execute("DELETE FROM data WHERE amigo_id = ?", (amigo_id,))
            elif mine is None:
                self._insert("data", (amigo_id,), theirs)
            else:
                self._write("data", amigo_id, theirs)
            return
        if choices == "mine":
            self._forget(amigo_id, ("ac_theirs", "ac_error"))
            if gone:
                if mine is None:
                    self._forget(amigo_id)
                else:
                    self._insert("ac_base", (amigo_id, "I"), {})
            else:
                self._insert("ac_base", (amigo_id, "D" if mine is None else "U"), theirs)
                if mine is not None and not self._changed(theirs, mine):
                    self._forget(amigo_id)
            return
        in_conflict = self._conflicting(base, mine, theirs)
        for name in in_conflict:
            answer = choices.get(name)
            if answer == "theirs":
                self._write("data", amigo_id, {name: theirs[name]})
                mine[name] = theirs[name]
            if answer:
                self._write("ac_base", amigo_id, {name: theirs[name]})
                base[name] = theirs[name]
        if not self._conflicting(base, mine, theirs):
            self._forget(amigo_id, ("ac_theirs",))
            if not self._changed(base, mine):
                self._forget(amigo_id)

    def settle(self):
        """Look at open conflicts again: the user may have edited them away. And
        read rows again that SQL with OR REPLACE took away without a trace."""
        with self._transaction():
            self._db.execute(
                "UPDATE ac_ver SET ver = '~' || ver WHERE ver NOT LIKE '~%' AND (NOT EXISTS "
                "(SELECT 1 FROM data d WHERE d.amigo_id = ac_ver.amigo_id UNION ALL "
                "SELECT 1 FROM ac_base b WHERE b.amigo_id = ac_ver.amigo_id) OR EXISTS "
                "(SELECT 1 FROM ac_base b WHERE b.amigo_id = ac_ver.amigo_id AND _ac_op = 'I'))")
            for amigo_id, ver, gone in self._db.execute(
                    "SELECT amigo_id, _ac_ver, _ac_gone FROM ac_theirs").fetchall():
                if gone:
                    self._forget(amigo_id, ("ac_theirs",))
                    self._apply_gone([amigo_id])
                    continue
                base = self._rows("ac_base", [amigo_id], ("_ac_op",))[amigo_id]
                known = self._db.execute("SELECT ver FROM ac_ver WHERE amigo_id = ?",
                                         (amigo_id,)).fetchone()
                self._merge(amigo_id, ver, self._rows("ac_theirs", [amigo_id])[amigo_id][0], base,
                            self._rows("data", [amigo_id]).get(amigo_id), False, (), Applied())
                self._set_version(amigo_id, known[0])

    def discard(self, ids=None):
        """Throw away local changes: rows go back to the server's version."""
        if ids is None:
            ids = [r[0] for r in self._db.execute("SELECT amigo_id FROM ac_base")]
        for part in _chunks(list(ids), TRANSACTION_ROWS):
            with self._transaction():
                base = self._rows("ac_base", part, ("_ac_op",))
                theirs, mine = self._rows("ac_theirs", part), self._rows("data", part)
                for amigo_id, (before, op) in base.items():
                    if amigo_id in theirs:
                        self._resolve(amigo_id, "theirs")
                        continue
                    self._forget(amigo_id)
                    if op == "I":
                        self._db.execute("DELETE FROM data WHERE amigo_id = ?", (amigo_id,))
                    elif amigo_id in mine:
                        self._write("data", amigo_id, before)
                    else:
                        self._insert("data", (amigo_id,), before)

    # -- columns

    def _declared(self):
        """{column name: declared type} of the layer."""
        return {r[1]: (r[2] or "").upper() for r in self._db.execute("PRAGMA table_info(data)")}

    def local_columns(self):
        """Columns the user added in QGIS that AmigoCloud does not have."""
        known = {n.lower() for n in self._names} | {"_fid", "amigo_id"}
        out = []
        for name, declared in self._declared().items():
            if name.lower() in known:
                continue
            match = re.match(r"(\w+)(?:\s*\((\d+)\))?", declared)
            kind = _LOCAL_TYPES.get(match.group(1)) if match else None
            length = int(match.group(2)) if match and match.group(2) and kind == "string" else None
            out.append(LocalColumn(name, kind, length))
        return out

    def migrate(self, new_schema, schema_hash=None, srid=None):
        """Follow the server's columns, in one transaction.

        Pending edits in columns that are gone (or changed type) move to
        ac_orphans. Every row is marked to be read again, even if the columns
        look the same: one can have been removed and added again, without its
        values. get_updates() does the reading, also after a crash.
        Returns (SchemaDiff, number of edits set aside).
        """
        diff = diff_schema(self.schema, new_schema)
        db = self._db
        lost = [(c, "The column was removed on AmigoCloud.") for c in diff.removed]
        lost += [(old, "The column changed its type on AmigoCloud.") for old, _ in diff.retyped]
        gained = diff.added + [new for _, new in diff.retyped]
        count = db.execute("SELECT count(*) FROM ac_orphans").fetchone()[0]
        locals_ = {c.name.lower(): c for c in self.local_columns()}
        try:
            with self._transaction():
                if diff.structural or diff.changed_meta:
                    self._drop_triggers()
                if srid is not None:
                    self._set_meta(srid=srid)
                self._orphan_edits(lost)
                # SQLite does not drop a column that has an index.
                indexes = self._drop_indexes() if diff.structural or diff.changed_meta else []
                for col, _ in lost:
                    if col.type == "geometry":
                        self._drop_geometry(col.name)
                    for table in ("data", "ac_base", "ac_theirs"):
                        db.execute("ALTER TABLE %s DROP COLUMN %s" % (table, _q(col.name)))
                adopted = [col for col in gained
                           if self._gain_column(col, locals_.get(col.name.lower()))]
                for old, new in diff.changed_meta:
                    if old.gpkg_type != new.gpkg_type and new.type != "geometry":
                        db.execute("ALTER TABLE data RENAME COLUMN %s TO _ac_tmp" % _q(old.name))
                        self._take_values("_ac_tmp", new)
                self._create_indexes(indexes)
                self._set_meta(schema=new_schema.to_json())
                if schema_hash is not None:
                    self._set_meta(schema_hash=schema_hash)
                self._load_schema()
                if diff.structural or diff.changed_meta:
                    self._create_triggers()
                if self._geom and self.schema.geometry in gained:
                    self._add_rtree()
                for col in adopted:
                    self._track_adopted(col)
                if gained:
                    unread = json.loads(self.meta.get("new_columns") or "[]")
                    self._set_meta(new_columns=json.dumps(unread + [c.name for c in gained]))
                db.execute("UPDATE ac_ver SET ver = '~' || ver WHERE ver NOT LIKE '~%'")
                if lost:
                    self._prune()
        except BaseException:
            self._load_schema()
            raise
        return diff, db.execute("SELECT count(*) FROM ac_orphans").fetchone()[0] - count

    def _drop_indexes(self):
        """Take away the indexes the user added. Returns [(sql, columns)]."""
        db, out = self._db, []
        for name, sql in db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'data' "
                "AND sql NOT NULL AND name <> 'ac_data_id'").fetchall():
            out.append((sql, [r[2] for r in db.execute("PRAGMA index_info(%s)" % _q(name))]))
            db.execute("DROP INDEX " + _q(name))
        return out

    def _create_indexes(self, indexes):
        for sql, columns in indexes:
            if set(columns) <= set(self._declared()):
                try:
                    self._db.execute(sql)
                except sqlite3.Error:
                    pass        # it only made searching faster

    def _orphan_edits(self, lost):
        if not lost:
            return
        ids = [r[0] for r in self._db.execute("SELECT amigo_id FROM ac_base WHERE _ac_op <> 'D'")]
        for part in _chunks(ids, TRANSACTION_ROWS):
            base = self._rows("ac_base", part, ("_ac_op",))
            mine = self._rows("data", part)
            for amigo_id, (before, op) in base.items():
                after = mine[amigo_id][0]
                for col, reason in lost:
                    if _is_kept(col, op) and not self._equal(
                            col, before[col.name], after[col.name]):
                        self._orphan(amigo_id, col, after[col.name], reason)

    def _gain_column(self, col, local):
        """Add a server column. True if it took over a column of the user's."""
        db = self._db
        if col.type == "geometry":
            if local:
                self._rename_away(local.name)
            self._add_geometry(col, self.meta["srid"])
            return False
        for table in ("ac_base", "ac_theirs"):
            db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, _q(col.name), col.gpkg_type))
        if local and col.type in _FITS.get(local.type, ()):
            db.execute("ALTER TABLE data RENAME COLUMN %s TO _ac_tmp" % _q(local.name))
            self._take_values("_ac_tmp", col)
            return True
        if local:
            self._rename_away(local.name)
        db.execute("ALTER TABLE data ADD COLUMN %s %s" % (_q(col.name), col.gpkg_type))
        return False

    def _take_values(self, source, col):
        """Move the values of a column into a new one declared for ``col``."""
        db, name = self._db, _q(col.name)
        db.execute("ALTER TABLE data ADD COLUMN %s %s" % (name, col.gpkg_type))
        db.execute("UPDATE data SET %s = %s WHERE %s IS NOT NULL" % (name, source, source))
        db.execute("ALTER TABLE data DROP COLUMN " + source)

    def _rename_away(self, name):
        """A new server column needs the name of an unrelated local one."""
        taken = {n.lower() for n in self._declared()}
        new = name + "_local"
        while new.lower() in taken:
            new += "_"
        self._db.execute("ALTER TABLE data RENAME COLUMN %s TO %s" % (_q(name), _q(new)))

    def _track_adopted(self, col):
        """Values the user had in a local column are edits of the new one."""
        others = "".join(", " + _q(n) for n in self._names if n != col.name)
        self._db.execute("INSERT INTO ac_base (amigo_id, _ac_op%s) SELECT amigo_id, 'U'%s "
                         "FROM data d WHERE %s IS NOT NULL AND NOT EXISTS "
                         "(SELECT 1 FROM ac_base b WHERE b.amigo_id = d.amigo_id)"
                         % (others, others, _q(col.name)))

    def _prune(self):
        """Forget rows whose only pending edits were in columns that are gone."""
        ids = [r[0] for r in self._db.execute("SELECT amigo_id FROM ac_base WHERE _ac_op = 'U'")]
        in_conflict = {r[0] for r in self._db.execute("SELECT amigo_id FROM ac_theirs")}
        for part in _chunks([i for i in ids if i not in in_conflict], TRANSACTION_ROWS):
            base, mine = self._rows("ac_base", part), self._rows("data", part)
            for amigo_id, (before,) in base.items():
                if not self._changed(before, mine[amigo_id][0]):
                    self._forget(amigo_id)


# -- helpers -----------------------------------------------------------------

def _is_kept(col, op):
    """Is a local value in this column something the user typed? New and pasted
    rows carry leftovers in columns that the server fills."""
    return col.writable or not (op == "I" and (col.auto_populate or col.auto_update))


def _is_busy(exc):
    return "locked" in str(exc) or "busy" in str(exc)


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _shape_code(blob):
    """ISO WKB type code of a blob made by ewkb_hex_to_gpkg()."""
    start = 8 + (32 if blob[3] & 0x0E else 0)
    return struct.unpack_from("<I", blob, start + 1)[0]


_SRS = [
    ("Undefined Cartesian SRS", -1, "NONE", -1, "undefined",
     "undefined Cartesian coordinate reference system"),
    ("Undefined geographic SRS", 0, "NONE", 0, "undefined",
     "undefined geographic coordinate reference system"),
    ("WGS 84 geodetic", 4326, "EPSG", 4326,
     'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563,'
     'AUTHORITY["EPSG","7030"]],AUTHORITY["EPSG","6326"]],PRIMEM["Greenwich",0,'
     'AUTHORITY["EPSG","8901"]],UNIT["degree",0.0174532925199433,AUTHORITY["EPSG","9122"]],'
     'AXIS["Latitude",NORTH],AXIS["Longitude",EAST],AUTHORITY["EPSG","4326"]]',
     "longitude/latitude coordinates in decimal degrees on the WGS 84 spheroid"),
    ("WGS 84 / Pseudo-Mercator", 3857, "EPSG", 3857,
     'PROJCS["WGS 84 / Pseudo-Mercator",GEOGCS["WGS 84",DATUM["WGS_1984",'
     'SPHEROID["WGS 84",6378137,298.257223563,AUTHORITY["EPSG","7030"]],'
     'AUTHORITY["EPSG","6326"]],PRIMEM["Greenwich",0,AUTHORITY["EPSG","8901"]],'
     'UNIT["degree",0.0174532925199433,AUTHORITY["EPSG","9122"]],AUTHORITY["EPSG","4326"]],'
     'PROJECTION["Mercator_1SP"],PARAMETER["central_meridian",0],PARAMETER["scale_factor",1],'
     'PARAMETER["false_easting",0],PARAMETER["false_northing",0],UNIT["metre",1,'
     'AUTHORITY["EPSG","9001"]],AXIS["Easting",EAST],AXIS["Northing",NORTH],'
     'AUTHORITY["EPSG","3857"]]', None),
]

_GEOPACKAGE_TABLES = (
    "CREATE TABLE gpkg_spatial_ref_sys (srs_name TEXT NOT NULL, srs_id INTEGER NOT NULL "
    "PRIMARY KEY, organization TEXT NOT NULL, organization_coordsys_id INTEGER NOT NULL, "
    "definition TEXT NOT NULL, description TEXT)",
    "CREATE TABLE gpkg_contents (table_name TEXT NOT NULL PRIMARY KEY, data_type TEXT NOT NULL, "
    "identifier TEXT UNIQUE, description TEXT DEFAULT '', last_change DATETIME NOT NULL DEFAULT "
    "(strftime('%Y-%m-%dT%H:%M:%fZ','now')), min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, "
    "max_y DOUBLE, srs_id INTEGER, CONSTRAINT fk_gc_r_srs_id FOREIGN KEY (srs_id) REFERENCES "
    "gpkg_spatial_ref_sys(srs_id))",
    "CREATE TABLE gpkg_geometry_columns (table_name TEXT NOT NULL, column_name TEXT NOT NULL, "
    "geometry_type_name TEXT NOT NULL, srs_id INTEGER NOT NULL, z TINYINT NOT NULL, "
    "m TINYINT NOT NULL, CONSTRAINT pk_geom_cols PRIMARY KEY (table_name, column_name), "
    "CONSTRAINT uk_gc_table_name UNIQUE (table_name), CONSTRAINT fk_gc_tn FOREIGN KEY "
    "(table_name) REFERENCES gpkg_contents(table_name), CONSTRAINT fk_gc_srs FOREIGN KEY "
    "(srs_id) REFERENCES gpkg_spatial_ref_sys (srs_id))",
    "CREATE TABLE gpkg_extensions (table_name TEXT, column_name TEXT, extension_name TEXT "
    "NOT NULL, definition TEXT NOT NULL, scope TEXT NOT NULL, CONSTRAINT ge_tce UNIQUE "
    "(table_name, column_name, extension_name))",
)

_SHAPE = "ST_MinX(NEW.%(c)s), ST_MaxX(NEW.%(c)s), ST_MinY(NEW.%(c)s), ST_MaxY(NEW.%(c)s)"
_RTREE_TRIGGERS = (
    ("insert", "AFTER INSERT ON data WHEN (NEW.%(c)s NOT NULL AND NOT ST_IsEmpty(NEW.%(c)s)) "
     "BEGIN INSERT OR REPLACE INTO %(t)s VALUES (NEW.%(i)s, " + _SHAPE + "); END"),
    ("update1", "AFTER UPDATE OF %(c)s ON data WHEN OLD.%(i)s = NEW.%(i)s AND "
     "(NEW.%(c)s NOTNULL AND NOT ST_IsEmpty(NEW.%(c)s)) BEGIN "
     "INSERT OR REPLACE INTO %(t)s VALUES (NEW.%(i)s, " + _SHAPE + "); END"),
    ("update2", "AFTER UPDATE OF %(c)s ON data WHEN OLD.%(i)s = NEW.%(i)s AND "
     "(NEW.%(c)s ISNULL OR ST_IsEmpty(NEW.%(c)s)) BEGIN DELETE FROM %(t)s WHERE "
     "id = OLD.%(i)s; END"),
    ("update3", "AFTER UPDATE ON data WHEN OLD.%(i)s != NEW.%(i)s AND "
     "(NEW.%(c)s NOTNULL AND NOT ST_IsEmpty(NEW.%(c)s)) BEGIN DELETE FROM %(t)s WHERE "
     "id = OLD.%(i)s; INSERT OR REPLACE INTO %(t)s VALUES (NEW.%(i)s, " + _SHAPE + "); END"),
    ("update4", "AFTER UPDATE ON data WHEN OLD.%(i)s != NEW.%(i)s AND "
     "(NEW.%(c)s ISNULL OR ST_IsEmpty(NEW.%(c)s)) BEGIN DELETE FROM %(t)s WHERE "
     "id IN (OLD.%(i)s, NEW.%(i)s); END"),
    ("delete", "AFTER DELETE ON data WHEN OLD.%(c)s NOT NULL BEGIN DELETE FROM %(t)s WHERE "
     "id = OLD.%(i)s; END"),
)
