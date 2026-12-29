"""Dataset columns: types, value conversion, and comparing two versions.

"Local form" is how a value is stored in the checkout GeoPackage:

    boolean      0 / 1
    integers     int
    float        float (NaN and infinity become NULL)
    string       str
    date         YYYY-MM-DD
    time         HH:MM:SS[.ffffff]
    datetime     YYYY-MM-DDTHH:MM:SS.sssZ (UTC, milliseconds)
    arrays       JSON text
    geometry     GeoPackage blob
"""
import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, List, Optional

from . import geometry as geom
from .errors import RowError

DEFAULT = "DEFAULT"     # SQL keyword: let the server fill the value

ARRAY_TYPES = ("integer_array", "string_array", "float_array", "datetime_array")
PG_TYPES = {
    "boolean": "bool", "integer": "int4", "bigint": "int8", "float": "float8",
    "string": "text", "date": "date", "time": "time", "datetime": "timestamp",
    "geometry": "geometry",
}
_GPKG_TYPES = {
    "boolean": "BOOLEAN", "integer": "MEDIUMINT", "bigint": "INTEGER",
    "float": "REAL", "date": "DATE", "datetime": "DATETIME",
}
_SUPPORTED = set(PG_TYPES) | set(ARRAY_TYPES)
_RESERVED = ("_fid", "_v")      # names this plugin needs for itself
_INT_RANGE = {"integer": 2 ** 31, "bigint": 2 ** 63}


@dataclass
class Column:
    name: str
    type: str
    nullable: bool = True
    default: Any = None
    auto_populate: bool = False
    auto_update: bool = False
    editable: bool = True
    visible: bool = True
    max_length: Optional[int] = None
    geometry_type: Optional[str] = None
    alias: Optional[str] = None
    choices: Optional[list] = None      # [{"code": .., "value": ..}]
    custom_type: Optional[str] = None
    related_to: Optional[int] = None    # id of the dataset whose amigo_id it holds
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_api(cls, item):
        def flag(key, missing):
            value = item.get(key)
            return missing if value is None else bool(value)

        length, related = item.get("max_length"), str(item.get("related_to") or "")
        return cls(
            name=item["name"], type=item.get("type") or "<not supported>",
            nullable=flag("nullable", True), default=item.get("default"),
            auto_populate=flag("auto_populate", False),
            auto_update=flag("auto_update", False),
            editable=flag("editable", True), visible=flag("visible", True),
            max_length=int(length) if length else None,
            geometry_type=item.get("geometry_type") or None,
            alias=item.get("alias") or None, choices=item.get("choices") or None,
            custom_type=item.get("custom_type") or None,
            related_to=int(related) if related.isdigit() else None, raw=dict(item))

    @property
    def label(self):
        return self.alias or self.name

    @property
    def names(self):
        """{local value: what people read instead of it}, for choices and yes/no."""
        if not self.choices:
            return {1: "Yes", 0: "No"} if self.type == "boolean" else {}
        out = {}
        for choice in self.choices:
            code = choice.get("code")
            if isinstance(code, (str, int, float)):
                out[to_local(self, code)] = str(choice.get("value"))
        return out

    @property
    def supported(self):
        return self.type in _SUPPORTED

    @property
    def writable(self):
        """True if a user may change this column's value."""
        return (self.editable and not self.auto_populate and not self.auto_update
                and self.type in PG_TYPES
                and not str(self.custom_type or "").startswith("signature"))

    @property
    def gpkg_type(self):
        """Column type in the GeoPackage (geometry: the geometry type name)."""
        if self.type == "geometry":
            return (self.geometry_type or "GEOMETRY").upper()
        if self.type == "string" and self.max_length:
            return "TEXT(%d)" % self.max_length
        return _GPKG_TYPES.get(self.type, "TEXT")

    @property
    def is_multi(self):
        return (self.geometry_type or "").upper().startswith("MULTI")


@dataclass
class DatasetLink:
    """Rows of ``child`` hold the amigo_id of a row of ``parent`` in ``column``.
    ``required``: deleting the parent row deletes them too, else it empties the column."""
    parent: int
    parent_name: str
    child: int
    child_name: str
    column: str
    required: bool = False

    @classmethod
    def from_api(cls, item):
        return cls(int(item["primary_dataset_id"]), str(item.get("primary_dataset_name") or ""),
                   int(item["foreign_dataset_id"]), str(item.get("foreign_dataset_name") or ""),
                   str(item["foreign_key"]), not item.get("orphans_allowed", True))


class Schema:
    """The columns of a dataset, in server order.

    ``columns``       every column the server listed
    ``data_columns``  supported attribute columns, without amigo_id
    ``geometry``      the geometry column or None
    ``ignored``       columns that are not checked out: extra geometry columns
                      and types the server itself does not support
    """

    def __init__(self, columns, geometry_column=None):
        self.columns: List[Column] = list(columns)
        shapes = [c for c in self.columns if c.type == "geometry"]
        named = [c for c in shapes if c.name == geometry_column]
        self.geometry: Optional[Column] = (named or shapes or [None])[0]
        self.geometry_column = self.geometry.name if self.geometry else None
        self.data_columns: List[Column] = []
        self.ignored: List[Column] = []
        for col in self.columns:
            if col is self.geometry or col.name == "amigo_id":
                continue
            if col.type == "geometry" or not col.supported or col.name in _RESERVED:
                self.ignored.append(col)
            else:
                self.data_columns.append(col)

    @classmethod
    def from_api(cls, items, geometry_column=None):
        return cls([Column.from_api(item) for item in items], geometry_column)

    def to_json(self):
        """A JSON string that from_json() turns back into an equal Schema."""
        return json.dumps({"geometry_column": self.geometry_column,
                           "columns": [_column_dict(c) for c in self.columns]})

    @classmethod
    def from_json(cls, text):
        data = json.loads(text)
        return cls.from_api(data["columns"], data["geometry_column"])

    def column(self, name):
        """The column called ``name``, or None."""
        for col in self.columns:
            if col.name == name:
                return col
        return None

    def __eq__(self, other):
        return (isinstance(other, Schema) and self.columns == other.columns
                and self.geometry_column == other.geometry_column)

    def __repr__(self):
        return "Schema(%s)" % ", ".join("%s %s" % (c.name, c.type) for c in self.columns)


_FIELDS = ("name", "type", "nullable", "default", "auto_populate", "auto_update",
           "editable", "visible", "max_length", "geometry_type", "alias", "choices",
           "custom_type", "related_to")


def _column_dict(col):
    out = dict(col.raw)
    out.update((name, getattr(col, name)) for name in _FIELDS)
    return out


# -- comparing two versions of a dataset's columns ---------------------------

@dataclass
class SchemaDiff:
    """added/removed: [Column]; retyped/changed_meta: [(old Column, new Column)]."""
    added: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    retyped: list = field(default_factory=list)
    changed_meta: list = field(default_factory=list)

    def __bool__(self):
        return bool(self.added or self.removed or self.retyped or self.changed_meta)

    @property
    def structural(self):
        """True if the local table itself has to change."""
        return bool(self.added or self.removed or self.retyped)


_META = ("nullable", "default", "alias", "choices", "max_length", "editable",
         "visible", "auto_populate", "auto_update", "custom_type", "related_to")


def diff_schema(old, new):
    """What changed between two Schema objects, for checked-out columns only."""
    def checked_out(schema):
        cols = list(schema.data_columns)
        if schema.geometry:
            cols.append(schema.geometry)
        return cols

    before = {c.name: c for c in checked_out(old)}
    after = {c.name: c for c in checked_out(new)}
    diff = SchemaDiff(
        added=[c for name, c in after.items() if name not in before],
        removed=[c for name, c in before.items() if name not in after])
    for name, was in before.items():
        now = after.get(name)
        if now is None:
            continue
        shape_changed = (was.geometry_type or "").upper() != (now.geometry_type or "").upper()
        if was.type != now.type or (was.type == "geometry" and shape_changed):
            diff.retyped.append((was, now))
        elif any(getattr(was, key) != getattr(now, key) for key in _META):
            diff.changed_meta.append((was, now))
    return diff


# -- values ------------------------------------------------------------------

_DATETIME = re.compile(
    r"\s*(\d{4,})[-/](\d{1,2})[-/](\d{1,2})"
    r"(?:[T ]\s*(\d{1,2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?"
    r"\s*(Z|UTC|[+-]\d{2}(?::?\d{2})?(?::?\d{2})?)?)?\s*", re.IGNORECASE)
_TIME = re.compile(r"\s*(\d{1,2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?\s*")


def _parse_datetime(text):
    """Any ISO form with any offset -> naive UTC datetime. ValueError if not one."""
    match = _DATETIME.fullmatch(str(text))
    if not match:
        raise ValueError("not a date and time")
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    value = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0),
                     int(second or 0), int(((fraction or "") + "000000")[:6]))
    if zone and zone[0] in "+-":
        digits = zone[1:].replace(":", "")
        shift = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0),
                          seconds=int(digits[4:6] or 0))
        value = value - shift if zone[0] == "+" else value + shift
    return value


def _datetime_local(text):
    value = _parse_datetime(text)
    return "%04d-%02d-%02dT%02d:%02d:%02d.%03dZ" % (
        value.year, value.month, value.day, value.hour, value.minute, value.second,
        value.microsecond // 1000)


def _date_local(text):
    match = _DATETIME.fullmatch(str(text))
    if not match:
        raise ValueError("not a date")
    return date(*(int(part) for part in match.groups()[:3])).isoformat()


def _time_local(text):
    match = _TIME.fullmatch(str(text))
    if not match:
        raise ValueError("not a time")
    hour, minute, second = (int(part or 0) for part in match.groups()[:3])
    if hour > 23 or minute > 59 or second > 59:
        raise ValueError("not a time")
    fraction = (match.group(4) or "")[:6].rstrip("0")
    return "%02d:%02d:%02d%s" % (hour, minute, second, "." + fraction if fraction else "")


def _boolean(value):
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "t", "true", "yes"):
            return 1
        if text in ("0", "f", "false", "no"):
            return 0
        raise ValueError("not yes or no")
    return int(bool(value))


def _integer(value):
    if isinstance(value, str):
        return int(value)
    number = int(value)
    if number != value:
        raise ValueError("not a whole number")
    return number


def _float(value):
    number = float(value)
    return number if math.isfinite(number) else None


def _json(value):
    if isinstance(value, str):
        value = json.loads(value)
    return json.dumps(value, ensure_ascii=False)


_NORMALISE = {
    "boolean": _boolean, "integer": _integer, "bigint": _integer, "float": _float,
    "string": str, "date": _date_local, "time": _time_local, "datetime": _datetime_local,
}


def _normalise(col, value):
    """Local form of any accepted spelling of a value. ValueError if impossible."""
    if value is None:
        return None
    return _NORMALISE.get(col.type, _json)(value)


def to_local(col, api_value):
    """Value from the API -> local form.

    A value that has no local form (for example the date 'infinity') is kept as
    the server's text, so it is still visible and never silently lost.
    """
    if api_value is None:
        return None
    if col.type == "geometry":
        return geom.ewkb_hex_to_gpkg(api_value)
    try:
        return _normalise(col, api_value)
    except (ValueError, TypeError, OverflowError):
        return api_value if isinstance(api_value, (str, int, float)) else json.dumps(api_value)


def to_literal(col, local_value, srid=None):
    """Local value -> SQL literal with its cast, for example ``NULL::float8``.

    Geometry uses ``srid``, or the one in the blob when it is not given.
    Raises RowError, with a message for the user, if the value cannot be sent.
    """
    cast = PG_TYPES.get(col.type)
    if cast is None:
        raise RowError("Column '%s' cannot be changed from QGIS." % col.label, col.name)
    if local_value is None:
        return "NULL::" + cast
    try:
        if col.type == "geometry":
            blob = bytes(local_value)
            value = geom.gpkg_to_ewkb_hex(blob, srid or max(geom.srid_of(blob), 0) or 4326)
            if col.is_multi:
                value = geom.to_multi(value)
        else:
            value = _normalise(col, local_value)
    except (ValueError, TypeError, OverflowError):
        raise RowError("Column '%s': %s is not a valid %s." % (
            col.label, "this" if col.type == "geometry" else _short(local_value),
            _TYPE_WORDS.get(col.type, col.type)), col.name) from None
    if value is None:
        return "NULL::" + cast
    if col.type == "string":
        return quote_text(value, col) + "::text"
    limit = _INT_RANGE.get(col.type)
    if limit and not -limit <= value < limit:
        raise RowError("Column '%s': %d is too large." % (col.label, value), col.name)
    if col.type == "boolean":
        return "true::bool" if value else "false::bool"
    if col.type == "datetime":
        value = value[:-1].replace("T", " ")
    # Quoted, because -2147483648::int4 is read as -(2147483648::int4).
    return "'%s'::%s" % (repr(value) if col.type == "float" else value, cast)


_TYPE_WORDS = {
    "boolean": "yes/no value", "integer": "whole number", "bigint": "whole number",
    "float": "number", "date": "date", "time": "time", "datetime": "date and time",
    "geometry": "shape", "string": "text",
}


def _short(value):
    text = str(value)
    return "'%s'" % (text if len(text) <= 40 else text[:37] + "...")


def quote_text(text, col=None):
    """Text -> ASCII-only ``E'...'`` SQL string."""
    out = []
    for char in text:
        code = ord(char)
        if char == "'":
            out.append("''")
        elif char == "\\":
            out.append("\\\\")
        elif char == "\n":
            out.append("\\n")
        elif 32 <= code < 127:
            out.append(char)
        elif code == 0 or 0xD800 <= code <= 0xDFFF:
            raise RowError("%sthe text has a character that cannot be stored." % (
                "Column '%s': " % col.label if col else ""), col.name if col else "")
        else:
            out.append("\\u%04X" % code if code < 0x10000 else "\\U%08X" % code)
    return "E'%s'" % "".join(out)


def values_equal(col, a, b):
    """True if two local values mean the same thing on the server.

    Numbers are stored exactly but the API writes them with 15 significant
    digits (0.1+0.2 is read back as 0.3), so that is how they are compared.
    """
    if a is None or b is None:
        a, b = (None if _is_null(col, v) else v for v in (a, b))
        return a is None and b is None
    if col.type == "geometry":
        a, b = bytes(a), bytes(b)
        return a == b or (geom.canonical(a, col.is_multi) == geom.canonical(b, col.is_multi))
    try:
        a, b = _normalise(col, a), _normalise(col, b)
        if col.type == "float":
            return float("%.15g" % a) == float("%.15g" % b)
        return a == b
    except (ValueError, TypeError, OverflowError):
        return a == b


def _is_null(col, value):
    return value is None or (
        col.type == "float" and isinstance(value, float) and not math.isfinite(value))
