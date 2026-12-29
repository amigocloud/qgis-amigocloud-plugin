"""Geometry conversion between AmigoCloud (hex EWKB) and GeoPackage blobs.

Both formats wrap well-known binary. EWKB marks Z, M and the SRID with high
bits of the type code; GeoPackage uses ISO codes (+1000 Z, +2000 M, +3000 ZM)
behind a small header. One walker reads either form in either byte order and
writes little-endian output, collecting the XY bounds on the way.
"""
import struct
import sys
from array import array

_EWKB_Z = 0x80000000
_EWKB_M = 0x40000000
_EWKB_SRID = 0x20000000

_POINT = 1
_LINES = (2, 8)            # LineString, CircularString
_POLYGONS = (3, 17)        # Polygon, Triangle
_COLLECTIONS = (4, 5, 6, 7, 9, 10, 11, 12, 15, 16)
_MULTI_OF = {1: 4, 2: 5, 3: 6}

_NAN = float("nan")
_NATIVE = "<" if sys.byteorder == "little" else ">"
_ENVELOPE_SIZE = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
_MAX_DEPTH = 64

_U32 = {"<": struct.Struct("<I"), ">": struct.Struct(">I")}
_POINTS = {(e, n): struct.Struct("%s%dd" % (e, n)) for e in "<>" for n in (2, 3, 4)}
_HEAD_LE = struct.Struct("<BI")


class _Walker:
    """Rewrites one WKB geometry as little-endian WKB."""

    def __init__(self, data, ewkb_out=False):
        self.data = data
        self.ewkb_out = ewkb_out
        self.out = []
        self.srid = 0
        self.kind = 0
        self.minx = self.miny = float("inf")
        self.maxx = self.maxy = float("-inf")

    def run(self, pos=0):
        try:
            self.kind, end = self._geometry(pos, 0)
        except (struct.error, IndexError) as exc:
            raise ValueError("Damaged geometry: %s" % exc)
        if end != len(self.data):
            raise ValueError("Damaged geometry: unexpected data at the end")
        return b"".join(self.out)

    @property
    def bounds(self):
        if self.minx > self.maxx or self.miny > self.maxy:
            return None
        return self.minx, self.miny, self.maxx, self.maxy

    def _geometry(self, pos, depth):
        if depth > _MAX_DEPTH:
            raise ValueError("Damaged geometry: nested too deeply")
        data = self.data
        order = data[pos]
        if order > 1:
            raise ValueError("Damaged geometry: bad byte order")
        endian = "<" if order else ">"
        u32 = _U32[endian].unpack_from
        code = u32(data, pos + 1)[0]
        pos += 5
        has_z = bool(code & _EWKB_Z)
        has_m = bool(code & _EWKB_M)
        if code & _EWKB_SRID:
            srid = _U32[endian].unpack_from(data, pos)[0]
            pos += 4
            if depth == 0:
                self.srid = srid
        dims, kind = divmod(code & 0x1FFFFFFF, 1000)
        if dims > 3:
            raise ValueError("Unknown geometry type %d" % code)
        has_z = has_z or dims in (1, 3)
        has_m = has_m or dims in (2, 3)
        size = 2 + has_z + has_m

        if self.ewkb_out:
            code = kind | (_EWKB_Z if has_z else 0) | (_EWKB_M if has_m else 0)
        else:
            code = kind + 1000 * has_z + 2000 * has_m
        self.out.append(_HEAD_LE.pack(1, code))

        if kind == _POINT:
            pos = self._point(pos, endian, size)
        elif kind in _LINES:
            pos = self._coords(pos, endian, size)
        elif kind in _POLYGONS:
            count = u32(data, pos)[0]
            self.out.append(_U32["<"].pack(count))
            pos += 4
            for _ in range(count):
                pos = self._coords(pos, endian, size)
        elif kind in _COLLECTIONS:
            count = u32(data, pos)[0]
            self.out.append(_U32["<"].pack(count))
            pos += 4
            for _ in range(count):
                _, pos = self._geometry(pos, depth + 1)
        else:
            raise ValueError("Unknown geometry type %d" % kind)
        return kind, pos

    def _point(self, pos, endian, size):
        values = _POINTS[endian, size].unpack_from(self.data, pos)
        # One fixed NaN pattern, so that empty points compare equal.
        values = [_NAN if v != v else v for v in values]
        self.out.append(_POINTS["<", size].pack(*values))
        x, y = values[0], values[1]
        if x == x and y == y:
            if x < self.minx:
                self.minx = x
            if x > self.maxx:
                self.maxx = x
            if y < self.miny:
                self.miny = y
            if y > self.maxy:
                self.maxy = y
        return pos + 8 * size

    def _coords(self, pos, endian, size):
        count = _U32[endian].unpack_from(self.data, pos)[0]
        pos += 4
        end = pos + 8 * size * count
        if end > len(self.data):
            raise ValueError("Damaged geometry: it ends too early")
        self.out.append(_U32["<"].pack(count))
        if not count:
            return end
        raw = self.data[pos:end]
        values = array("d")
        values.frombytes(raw)
        if endian != _NATIVE:
            values.byteswap()
        for start, low, high in ((0, "minx", "maxx"), (1, "miny", "maxy")):
            axis = values[start::size]
            lo, hi = min(axis), max(axis)
            if lo != lo or hi != hi:
                axis = [v for v in axis if v == v]
                if not axis:
                    continue
                lo, hi = min(axis), max(axis)
            if lo < getattr(self, low):
                setattr(self, low, lo)
            if hi > getattr(self, high):
                setattr(self, high, hi)
        if endian == ">":
            if _NATIVE == ">":
                values.byteswap()
            raw = values.tobytes()
        self.out.append(raw)
        return end


def _header(blob):
    """(srs_id, envelope or None, empty flag, offset of the WKB)."""
    if len(blob) < 8 or blob[:2] != b"GP":
        raise ValueError("Not a GeoPackage geometry")
    flags = blob[3]
    endian = "<" if flags & 1 else ">"
    size = _ENVELOPE_SIZE.get((flags >> 1) & 7)
    if size is None or len(blob) < 8 + size:
        raise ValueError("Damaged GeoPackage geometry header")
    srs_id = struct.unpack_from(endian + "i", blob, 4)[0]
    box = None
    if size:
        minx, maxx, miny, maxy = struct.unpack_from(endian + "4d", blob, 8)
        if minx <= maxx and miny <= maxy:     # False for NaN too
            box = minx, miny, maxx, maxy
    return srs_id, box, bool(flags & 0x10), 8 + size


def _pack(wkb, bounds, srid):
    if bounds is None:
        return struct.pack("<2sBBi", b"GP", 0, 0x11, srid) + wkb
    minx, miny, maxx, maxy = bounds
    return struct.pack("<2sBBi4d", b"GP", 0, 0x03, srid, minx, maxx, miny, maxy) + wkb


def ewkb_hex_to_gpkg(hex):
    """Hex EWKB -> GeoPackage blob. None or "" -> None. ValueError if damaged."""
    if not hex:
        return None
    walker = _Walker(bytes.fromhex(hex))
    wkb = walker.run()
    return _pack(wkb, walker.bounds, walker.srid)


def gpkg_to_ewkb_hex(blob, srid):
    """GeoPackage blob -> upper-case hex EWKB with ``srid``. None -> None."""
    if blob is None:
        return None
    blob = bytes(blob)
    walker = _Walker(blob, ewkb_out=True)
    return _with_srid(walker.run(_header(blob)[3]), srid)


def _with_srid(ewkb, srid):
    if srid:
        code = _U32["<"].unpack_from(ewkb, 1)[0] | _EWKB_SRID
        ewkb = b"\x01" + struct.pack("<II", code, srid) + ewkb[5:]
    return ewkb.hex().upper()


def srid_of(blob):
    """The srs_id in the header of a GeoPackage blob."""
    return _header(bytes(blob))[0]


def envelope(blob):
    """(minx, miny, maxx, maxy), or None for NULL and empty geometry."""
    if blob is None:
        return None
    blob = bytes(blob)
    _, box, empty, start = _header(blob)
    if box is not None:
        return box
    if empty:
        return None
    walker = _Walker(blob)
    walker.run(start)
    return walker.bounds


def is_empty(blob):
    """True for NULL and for geometry without any coordinates."""
    return envelope(blob) is None


def _multi(wkb):
    """Wrap little-endian WKB/EWKB (no SRID) of a single part as a multi type."""
    code = _U32["<"].unpack_from(wkb, 1)[0]
    flags, plain = code & 0xE0000000, code & 0x1FFFFFFF
    dims, kind = divmod(plain, 1000)
    if kind not in _MULTI_OF:
        return wkb
    head = _HEAD_LE.pack(1, flags | (dims * 1000 + _MULTI_OF[kind]))
    return head + _U32["<"].pack(1) + wkb


def to_multi(ewkb_hex):
    """Point/LineString/Polygon -> the matching MULTI type; others unchanged.

    Points are wrapped too, so call it only when the column is a MULTI type.
    An empty single geometry becomes an empty multi geometry.
    """
    if not ewkb_hex:
        return None
    walker = _Walker(bytes.fromhex(ewkb_hex), ewkb_out=True)
    wkb = walker.run()
    if walker.kind in _MULTI_OF:
        wkb = _multi(wkb)
        if walker.bounds is None:
            wkb = wkb[:5] + _U32["<"].pack(0)
    return _with_srid(wkb, walker.srid)


def canonical(blob, multi=False):
    """Bytes that are equal when two GeoPackage geometries are equal.

    The header (SRID, envelope) and byte order do not matter. With ``multi`` a
    single part equals the same part inside a MULTI type.
    """
    if blob is None:
        return None
    blob = bytes(blob)
    walker = _Walker(blob)
    wkb = walker.run(_header(blob)[3])
    if multi and walker.kind in _MULTI_OF:
        wkb = _multi(wkb)
        if walker.bounds is None:
            wkb = wkb[:5] + _U32["<"].pack(0)
    return wkb


def register_sqlite_functions(conn):
    """Add the functions that GeoPackage R-tree triggers need to ``conn``."""
    def st_is_empty(blob):
        try:
            return None if blob is None else int(is_empty(blob))
        except (ValueError, TypeError):
            return None

    def corner(index):
        def func(blob):
            try:
                box = envelope(blob)
            except (ValueError, TypeError):
                return None
            return None if box is None else box[index]
        return func

    conn.create_function("ST_IsEmpty", 1, st_is_empty, deterministic=True)
    for name, index in (("ST_MinX", 0), ("ST_MinY", 1), ("ST_MaxX", 2), ("ST_MaxY", 3)):
        conn.create_function(name, 1, corner(index), deterministic=True)
