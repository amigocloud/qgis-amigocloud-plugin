"""SQL text for the AmigoCloud SQL endpoint. Pure functions, no I/O.

``cols`` are column names (or Column objects). ``rows`` are
``(amigo_id, version or None, [literals])`` with one literal per column, made
by ``schema.to_literal``. The row version is returned as ``_v``, see _VER.
Everything produced is ASCII. Bad ids, versions or numbers raise ValueError.
"""
import math
import re
from dataclasses import dataclass
from urllib.parse import quote_plus

from .schema import DEFAULT

MAX_PAGE = 1000             # the server returns at most this many rows
MANIFEST_PAGE = 50000
# The server refuses a GET line over 4094 bytes. The client keeps the encoded
# path + query under MAX_URL, which leaves this much for the encoded SQL.
MAX_URL = 3800
MAX_SQL = 3500

_ID = re.compile(r"[0-9a-f]{32}")
_VERSION = re.compile(r"[0-9]+|2\.[0-9a-f]{32}")
# The version of a row is xmin. PostgreSQL 9.3 sets the xmin of rows that have
# not changed for long to 2, so there the content has to tell two versions apart.
_VER = "CASE WHEN d.xmin::text='2' THEN '2.'||md5((d.*)::text) ELSE d.xmin::text END"


@dataclass(frozen=True)
class Gallery:
    """A photo gallery, for the reading functions instead of a dataset id.

    The server touches a photo again when it moves the file to its final storage,
    so here the version is made of the columns we keep. A photo can outlive its
    row; those are left out.
    """
    id: int
    dataset: int
    columns: tuple


def encoded_len(sql):
    """Length of ``sql`` inside a URL."""
    return len(quote_plus(sql))


def quote_ident(name):
    return '"%s"' % str(name).replace('"', '""')


def _name(col):
    return getattr(col, "name", col)


def _table(ds):
    return "gallery_%d" % ds.id if isinstance(ds, Gallery) else "dataset_%d" % int(ds)


def _ver(ds):
    if isinstance(ds, Gallery):
        return "md5(concat_ws('|',%s))" % ",".join("d." + quote_ident(c) for c in ds.columns)
    return _VER


def _id(amigo_id):
    if not isinstance(amigo_id, str) or not _ID.fullmatch(amigo_id):
        raise ValueError("Not a valid amigo_id: %r" % (amigo_id,))
    return "'%s'" % amigo_id


def _version(version):
    if not _VERSION.fullmatch(str(version)):
        raise ValueError("Not a valid row version: %r" % (version,))
    return "'%s'" % version


def _bbox(geom, bbox, srid):
    w, s, e, n = (float(v) for v in bbox)
    if not all(math.isfinite(v) for v in (w, s, e, n)):
        raise ValueError("Not a valid area: %r" % (bbox,))
    # A zoomed-out map can reach past the poles, where projections fail.
    top = 90.0 if int(srid) == 4326 else 89.9
    w, e = (max(-180.0, min(180.0, v)) for v in (w, e))
    s, n = (max(-top, min(top, v)) for v in (s, n))
    return "%s && ST_Transform(ST_MakeEnvelope(%r,%r,%r,%r,4326),%d)" % (
        quote_ident(_name(geom)), w, s, e, n, int(srid))


def _where(ds, after=None, geom=None, bbox=None, srid=None):
    tests = []
    if isinstance(ds, Gallery):
        tests.append("source_amigo_id IN (SELECT amigo_id FROM %s)" % _table(ds.dataset))
    if after:
        tests.append("amigo_id>%s" % _id(after))
    if bbox is not None:
        if not geom:
            raise ValueError("An area needs a geometry column")
        tests.append(_bbox(geom, bbox, srid))
    return " WHERE " + " AND ".join(tests) if tests else ""


def _select_list(ds, cols, geom):
    names = ["amigo_id"]
    for col in list(cols) + ([geom] if geom else []):
        if _name(col) not in names:
            names.append(_name(col))
    text = ",".join(quote_ident(name) for name in names)
    if not text.isascii() or encoded_len(text) > 2000:
        text = "*"          # too long for a URL: ask for every column
    return "%s,%s AS _v" % (text, _ver(ds))


# -- reads -------------------------------------------------------------------

def select_page(ds, cols, geom=None, after=None, limit=MAX_PAGE, bbox=None, srid=None):
    """Rows in amigo_id order, starting after the id ``after``."""
    return "SELECT %s FROM %s AS d%s ORDER BY amigo_id LIMIT %d" % (
        _select_list(ds, cols, geom), _table(ds), _where(ds, after, geom, bbox, srid), int(limit))


def select_ids(ds, cols, geom, ids):
    """Full rows for some ids. Split long lists with chunk_ids()."""
    return "SELECT %s FROM %s AS d WHERE amigo_id IN (%s)" % (
        _select_list(ds, cols, geom), _table(ds), ",".join(_id(i) for i in ids))


def manifest(ds, after=None, limit=MANIFEST_PAGE, geom=None, bbox=None, srid=None):
    """One row: m = 'id version,id version,..' in id order (or null), n = count."""
    return ("SELECT string_agg(amigo_id||' '||_v, ',' ORDER BY amigo_id) AS m, count(*) AS n "
            "FROM (SELECT amigo_id, %s AS _v FROM %s AS d%s ORDER BY amigo_id LIMIT %d) s"
            % (_ver(ds), _table(ds), _where(ds, after, geom, bbox, srid), int(limit)))


def versions(ds, ids):
    return "SELECT amigo_id,%s AS _v FROM %s AS d WHERE amigo_id IN (%s)" % (
        _ver(ds), _table(ds), ",".join(_id(i) for i in ids))


def srid(ds, geom):
    return "SELECT Find_SRID('public','%s','%s') AS srid" % (
        _table(ds), str(_name(geom)).replace("'", "''"))


def count(ds, geom=None, bbox=None, srid=None):
    return "SELECT count(*) AS n FROM %s%s" % (_table(ds), _where(ds, None, geom, bbox, srid))


def chunk_ids(ids, fn, max_len=MAX_SQL):
    """Split ``ids`` into lists so that each ``fn(list)`` fits in a URL.

    ``fn`` builds the SQL, for example ``lambda part: versions(7, part)``.
    """
    ids = list(ids)
    if not ids:
        return []
    one = encoded_len(fn(ids[:1]))
    step = encoded_len(fn([ids[0], ids[0]])) - one      # ids all have the same length
    if one > max_len:
        raise ValueError("The request is too long even for one row")
    size = min(MAX_PAGE, 1 + (max_len - one) // step)
    return [ids[i:i + size] for i in range(0, len(ids), size)]


# -- writes ------------------------------------------------------------------
# They return only ids and versions: returning text can make a saved write
# look like a server error. A row that was just written is never frozen.

def insert_rows(ds, cols, rows):
    names = ["amigo_id"] + [_name(c) for c in cols]
    values = []
    for row in rows:
        _check(row, cols)
        values.append("(%s)" % ",".join([_id(row[0])] + list(row[2])))
    return "INSERT INTO %s (%s) VALUES %s RETURNING amigo_id, xmin::text AS _v" % (
        _table(ds), ",".join(quote_ident(n) for n in names), ",".join(_some(values)))


def update_rows(ds, cols, rows):
    """Update rows whose version still matches; only those are returned.

    A column whose literal is ``DEFAULT`` must have it in every row: it goes in
    the SET clause, because it is not allowed inside a VALUES list used as a table.
    """
    rows = list(rows)
    for row in rows:
        _check(row, cols)
    sets, sent = [], []
    for index, col in enumerate(cols):
        defaults = {row[2][index] == DEFAULT for row in rows}
        if defaults == {True}:
            sets.append("%s=DEFAULT" % quote_ident(_name(col)))
        elif defaults == {False}:
            sets.append("%s=v.c%d" % (quote_ident(_name(col)), len(sent)))
            sent.append(index)
        elif defaults:
            raise ValueError("DEFAULT must be used for a column in all rows or in none")
    values = [
        "(%s::text,%s::text%s)" % (
            _id(row[0]), _version(row[1]), "".join("," + row[2][i] for i in sent))
        for row in rows]
    return ("UPDATE %s AS d SET %s FROM (VALUES %s) AS v(id,ver%s) "
            "WHERE d.amigo_id=v.id AND %s=v.ver "
            "RETURNING d.amigo_id, d.xmin::text AS _v" % (
                _table(ds), ",".join(_some(sets)), ",".join(_some(values)),
                "".join(",c%d" % i for i in range(len(sent))), _VER))


def delete_rows(ds, rows):
    """Delete rows whose version still matches; only those are returned."""
    values = ["(%s::text,%s::text)" % (_id(row[0]), _version(row[1])) for row in rows]
    return ("DELETE FROM %s AS d USING (VALUES %s) AS v(id,ver) "
            "WHERE d.amigo_id=v.id AND %s=v.ver RETURNING d.amigo_id" % (
                _table(ds), ",".join(_some(values)), _VER))


def _check(row, cols):
    if len(row[2]) != len(cols):
        raise ValueError("Row %s has %d values for %d columns" % (row[0], len(row[2]), len(cols)))


def _some(parts):
    if not parts:
        raise ValueError("Nothing to write")
    return parts
