"""Check out, get updates, check in.

Nothing here keeps a journal. Every step leaves the checkout in a state from
which a normal get_updates() finds out what is true on the server, so the
recovery after a crash or a lost connection is the ordinary code path:

* a row we added that is already on the server is taken over, not added twice;
* a row we deleted that is gone, or an edit the server already has, is done;
* a row whose version is marked "~" is read again.
"""
import json
import os
import time
from dataclasses import asdict, dataclass, field
from typing import List, Optional, Tuple

from . import sqlgen
from .errors import (AmigoError, BadRequest, Cancelled, CheckoutBusy, NetworkError,
                     PermissionDenied, RowError, ServerError, is_unknown_outcome)
from .reasons import explain
from .schema import DEFAULT, SchemaDiff, diff_schema, to_literal, to_local, values_equal
from .store import Applied, Checkout, Orphan, remove_files

PAGE_ROWS = 999             # one below the server's limit: a full page needs no second look
MIN_PAGE_ROWS = 50
ROWS_PER_ID_REQUEST = 80    # about how many ids fit in one URL
BATCH_ROWS = 200
BATCH_BYTES = 900_000
COLUMN_WAIT = 30            # seconds until a new column must have appeared


@dataclass
class RemoteStatus:
    schema_changed: bool = False
    added: int = 0
    changed: int = 0
    removed: int = 0

    def __bool__(self):
        return bool(self.schema_changed or self.added or self.changed or self.removed)


@dataclass
class UpdateResult:
    """All counts. ``conflicts`` are the ones found by this update; ``orphans``
    are edits that had to be set aside (see Checkout.orphans)."""
    added: int = 0
    changed: int = 0
    removed: int = 0
    merged: int = 0
    conflicts: int = 0
    schema: Optional[SchemaDiff] = None
    orphans: int = 0


@dataclass
class CheckinResult:
    """``unknown``: the connection broke before we could learn whether these were
    saved. ``not_sent``: still pending, nothing was sent for them. The next check
    in sorts out both. ``already_there``: the server had these changes before
    anything was sent. ``set_aside``: edits in columns that AmigoCloud lets nobody
    change. ``stopped``: the user cancelled after a part was sent."""
    added: int = 0
    edited: int = 0
    deleted: int = 0
    conflicts: List[str] = field(default_factory=list)
    rejected: List[Tuple[str, str]] = field(default_factory=list)
    unknown: List[str] = field(default_factory=list)
    not_sent: List[str] = field(default_factory=list)
    already_there: List[str] = field(default_factory=list)
    set_aside: List[Orphan] = field(default_factory=list)
    stopped: bool = False


def _quiet(done, total, text):
    pass


def _never():
    return False


def _check(cancelled):
    if cancelled():
        raise Cancelled()


class _Online:
    """The client, but the checkout file is closed during every request (the
    reason is in the description of store.Checkout)."""

    def __init__(self, client, checkout):
        self._client, self._checkout = client, checkout

    def __getattr__(self, name):
        method = getattr(self._client, name)

        def call(*args, **kwargs):
            self._checkout.close()
            return method(*args, **kwargs)
        return call


# -- check out ---------------------------------------------------------------

def check_out(client, info, path, bbox=None, progress=_quiet, cancelled=_never, project_name=""):
    """Download a dataset, or the part inside ``bbox`` (w, s, e, n), to ``path``.

    An interrupted download continues where it stopped. The file only becomes
    "ready" when it is complete. Returns the number of rows.
    """
    progress(0, 0, "Reading the dataset")
    info = client.dataset(info.id)
    schema = client.schema(info.id, info.geometry_column)
    bbox = tuple(float(v) for v in bbox) if bbox and schema.geometry else None
    permission = client.permission()
    checkout = _resume(path, info, schema, bbox)
    if checkout is None:
        checkout = Checkout.create(
            path, info, schema, srid=_srid(client, info.id, schema), bbox=bbox,
            host=client.connection.host, project_id=client.connection.project_id,
            project_name=project_name, permission=permission, schema_hash=info.schema_hash)
    client = _Online(client, checkout)
    with checkout:
        _sync_rows(client, checkout, progress, cancelled, "Downloading")
        # Rows can change while the pages come in, so look a second time.
        _sync_rows(client, checkout, _quiet, cancelled)
        checkout.finish_fill()
        checkout.finish_sync(master_state=info.master_state)
        return checkout.feature_count()


def _resume(path, info, schema, bbox):
    """The unfinished checkout at ``path`` if it can be continued, else None."""
    if not os.path.exists(path):
        return None
    checkout = Checkout.open(path)
    meta = checkout.meta
    if meta["state"] == "ready":
        checkout.close()
        raise AmigoError("This dataset is already checked out.")
    if (meta["dataset_id"] == info.id and checkout.schema == schema and meta["bbox"] == bbox):
        return checkout
    checkout.close()
    remove_files(path)      # never opened by the user, so there is nothing to lose
    return None


def _srid(client, ds, schema):
    if not schema.geometry:
        return 4326
    return int(client.select(sqlgen.srid(ds, schema.geometry))[0]["srid"] or 0)


# -- what changed on the server ----------------------------------------------

def remote_changes(client, checkout, progress=_quiet, cancelled=_never):
    """What get_updates() would bring. Does not download rows."""
    client, meta = _Online(client, checkout), checkout.meta
    info = client.dataset(meta["dataset_id"])
    status = RemoteStatus(schema_changed=_new_columns(client, checkout, info) is not None)
    if (not status.schema_changed and info.master_state is not None
            and info.master_state == meta["master_state"] and not checkout.needs_reading()):
        return status
    known = checkout.versions()
    stale, gone, _ = _difference(client, checkout, known, cancelled)
    status.added = sum(1 for i in stale if i not in known)
    status.changed = len(stale) - status.added
    status.removed = len(gone)
    if not status:
        try:
            checkout.set_meta(master_state=info.master_state)   # the cheap test works next time
        except CheckoutBusy:
            pass
    return status


def _new_columns(client, checkout, info):
    """The server's Schema if its columns changed since the last update, else None.
    The hash decides: a column that was removed and added again looks the same."""
    known = checkout.meta["schema_hash"]
    if info.schema_hash is not None and info.schema_hash == known:
        return None
    schema = client.schema(info.id, info.geometry_column)
    if diff_schema(checkout.schema, schema) or None not in (known, info.schema_hash):
        return schema
    checkout.set_meta(schema_hash=info.schema_hash)
    return None


def _source(checkout):
    """What sqlgen reads this checkout from."""
    meta = checkout.meta
    if meta.get("gallery_id"):
        return sqlgen.Gallery(meta["gallery_id"], meta["dataset_id"],
                              tuple(c.name for c in checkout.schema.data_columns))
    return meta["dataset_id"]


def _area(checkout):
    meta = checkout.meta
    return {"geom": checkout.schema.geometry, "bbox": meta["bbox"], "srid": meta["srid"]}


def _manifest(client, checkout, cancelled):
    """{amigo_id: version} of the rows on the server (inside the area)."""
    ds, area = _source(checkout), _area(checkout)
    out, after = {}, None
    while True:
        _check(cancelled)
        row = client.select(sqlgen.manifest(ds, after, sqlgen.MANIFEST_PAGE, **area))[0]
        items = [item.split(" ") for item in row["m"].split(",")] if row["m"] else []
        if len(items) != int(row["n"]):
            # Rows missing here would be taken for deleted ones.
            raise ServerError("AmigoCloud sent an incomplete list of rows.")
        out.update(items)
        if len(items) < sqlgen.MANIFEST_PAGE:
            return out
        after = items[-1][0]


def _difference(client, checkout, known, cancelled):
    """(ids to read, ids that are gone, number of rows on the server)."""
    remote = _manifest(client, checkout, cancelled)
    if checkout.meta["bbox"]:
        # Not in the area is not the same as deleted: ask for those by id.
        ds = checkout.meta["dataset_id"]
        outside = sorted((set(known) | set(checkout.added_ids())) - set(remote))
        for part in sqlgen.chunk_ids(outside, lambda ids: sqlgen.versions(ds, ids)):
            _check(cancelled)
            remote.update((r["amigo_id"], r["_v"])
                          for r in client.select(sqlgen.versions(ds, part)))
    stale = sorted(i for i, ver in remote.items() if known.get(i) != ver)
    return stale, [i for i in known if i not in remote], len(remote)


# -- get updates -------------------------------------------------------------

def get_updates(client, checkout, progress=_quiet, cancelled=_never):
    """Follow the server's columns, then bring in its rows and merge them."""
    client = _Online(client, checkout)
    info = client.dataset(checkout.meta["dataset_id"])
    return _update(client, checkout, info, _new_columns(client, checkout, info),
                   progress, cancelled)


def _update(client, checkout, info, new_schema, progress, cancelled):
    result, aside = UpdateResult(), len(checkout.orphans())
    if new_schema is not None:
        progress(0, 0, "Updating the columns")
        srid = None
        if new_schema.geometry and not checkout.schema.geometry:
            srid = _srid(client, info.id, new_schema)
        result.schema, _ = checkout.migrate(new_schema, info.schema_hash, srid)
    checkout.settle()
    applied = _sync_rows(client, checkout, progress, cancelled, "Getting updates")
    result.added, result.changed = applied.added, applied.changed
    result.removed, result.merged = applied.removed, applied.merged
    result.conflicts = len(applied.conflicts)
    result.orphans = len(checkout.orphans()) - aside
    checkout.finish_sync(master_state=info.master_state, read_only=int(info.read_only),
                         display_field=info.display_field, dataset_name=info.name)
    return result


def _sync_rows(client, checkout, progress, cancelled, text=""):
    """Make the checkout match the server, keeping pending edits."""
    total, known = Applied(), checkout.versions()
    stale, gone, size = _difference(client, checkout, known, cancelled)
    progress(0, len(stale), text)
    if stale and len(stale) * PAGE_ROWS > size * ROWS_PER_ID_REQUEST:
        # Most rows changed: reading whole pages takes fewer requests.
        left, count = set(stale), len(stale)
        for rows in _pages(client, checkout, stale[0], cancelled):
            total.add(checkout.apply_remote(
                [r for r in rows if known.get(r["amigo_id"]) != r["_v"]]))
            left.difference_update(r["amigo_id"] for r in rows)
            progress(count - len(left), count, text)
        stale = sorted(left)        # moved out of the area, or deleted meanwhile
    for done, (rows, missing) in _by_id(client, checkout, stale, cancelled):
        total.add(checkout.apply_remote(rows, missing))
        progress(done, len(stale), text)
    total.add(checkout.apply_remote([], gone))
    return total


def _pages(client, checkout, first, cancelled):
    """Pages of rows in id order from ``first`` on, smaller when they fail."""
    ds, schema, area = _source(checkout), checkout.schema, _area(checkout)
    after = "%032x" % (int(first, 16) - 1) if int(first, 16) else None
    size = PAGE_ROWS
    while True:
        _check(cancelled)
        try:
            rows = client.select(sqlgen.select_page(
                ds, schema.data_columns, after=after, limit=size, **area))
        except (NetworkError, ServerError):
            if size <= MIN_PAGE_ROWS:
                raise
            size = max(MIN_PAGE_ROWS, size // 2)
            continue
        if rows:
            after = rows[-1]["amigo_id"]
            yield rows
        if len(rows) < size:
            return


def _by_id(client, checkout, ids, cancelled=_never):
    """Yield (number done, (rows, ids that do not exist))."""
    ds, schema = _source(checkout), checkout.schema

    def query(part):
        return sqlgen.select_ids(ds, schema.data_columns, schema.geometry, part)

    done = 0
    for part in sqlgen.chunk_ids(ids, query):
        _check(cancelled)
        rows = client.select(query(part))
        found = {r["amigo_id"] for r in rows}
        done += len(part)
        yield done, (rows, [i for i in part if i not in found])


def note_links(client, checkout):
    """Remember which datasets this one is linked with. Nothing depends on it."""
    try:
        found = client.links(checkout.meta["dataset_id"])
    except Cancelled:
        raise
    except AmigoError:
        return
    checkout.set_meta(links=json.dumps([asdict(link) for link in found]))


# -- conflicts ---------------------------------------------------------------

def resolve(checkout, amigo_id, choices):
    """Settle one conflict. ``choices``: "mine", "theirs" or {column: which}."""
    answers = choices.values() if isinstance(choices, dict) else [choices]
    if not set(answers) <= {"mine", "theirs"}:
        raise ValueError("Choices are 'mine' or 'theirs'")
    checkout.resolve(amigo_id, choices)


# -- check in ----------------------------------------------------------------

def check_in(client, checkout, ids=None, progress=_quiet, cancelled=_never):
    """Send pending changes (all, or the given ids) to AmigoCloud.

    Raises Cancelled only if nothing was sent; after that the result says what was.
    """
    client = _Online(client, checkout)
    progress(0, 0, "Checking for updates")
    info = client.dataset(checkout.meta["dataset_id"])
    permission = client.permission()
    checkout.set_meta(permission=permission, read_only=int(info.read_only))
    if permission not in ("EDIT", "ADMIN"):
        raise PermissionDenied("Your access to this project does not include editing.")
    if info.read_only:
        raise PermissionDenied("This dataset is read-only on AmigoCloud.")
    if _new_columns(client, checkout, info) is not None:
        raise AmigoError("The columns of this dataset changed on AmigoCloud. "
                         "Get updates first, then check in.", code="columns_changed")
    asked, aside = checkout.pending_ids(ids), len(checkout.orphans())
    _update(client, checkout, info, None, _quiet, cancelled)
    return _CheckIn(client, checkout, progress, cancelled).run(ids, asked, aside)


@dataclass
class _Row:
    snap: object            # store.Snapshot
    literals: list


@dataclass
class _Batch:
    op: str
    cols: list
    rows: List[_Row]


class _Unreachable(Exception):
    """The connection is gone, or the user cancelled: stop sending."""


class _CheckIn:
    def __init__(self, client, checkout, progress, cancelled):
        self.client, self.checkout = client, checkout
        self.progress, self.cancelled = progress, cancelled
        self.ds, self.srid = checkout.meta["dataset_id"], checkout.meta["srid"]
        self.columns = {c.name: c for c in checkout.schema.data_columns}
        if checkout.schema.geometry:
            self.columns[checkout.schema.geometry.name] = checkout.schema.geometry
        self.auto_update = [c for c in checkout.schema.data_columns if c.auto_update]
        self.result = CheckinResult()
        self.saved = set()

    def run(self, ids, asked, aside):
        """``asked``: ids that were pending before the update that came first.
        ``aside``: number of edits that had been set aside before it."""
        checkout, result = self.checkout, self.result
        chosen = None if ids is None else set(ids)
        result.conflicts = [c.amigo_id for c in checkout.conflicts()
                            if chosen is None or c.amigo_id in chosen]
        checkout.set_aside_unwritable(ids)
        snaps = checkout.snapshot(ids)
        checkout.clear_errors([s.amigo_id for s in snaps])
        total, done = len(snaps), 0
        try:
            for batch in self._batches(snaps):
                self.progress(done, total, "Checking in")
                _check(self.cancelled)
                self._send(batch, retry=True)
                done += len(batch.rows)
        except _Unreachable:
            pass
        except Cancelled:
            result.stopped = True
        self.progress(done, total, "Checking in")
        checkout.finish_sync()

        result.set_aside = checkout.orphans()[aside:]
        told = {o.amigo_id for o in result.set_aside}.union(
            self.saved, result.conflicts, result.unknown, (i for i, _ in result.rejected))
        waiting = set(checkout.pending_ids(ids))
        for amigo_id in dict.fromkeys(asked + [s.amigo_id for s in snaps]):
            if amigo_id not in told:
                (result.not_sent if amigo_id in waiting else result.already_there).append(amigo_id)
        if result.stopped and not (self.saved or result.rejected or result.unknown
                                   or result.already_there or result.set_aside):
            raise Cancelled()
        return result

    # -- building the statements

    def _batches(self, snaps):
        """Deletes, then updates, then inserts; rows with the same columns together."""
        groups = {}
        for snap in snaps:
            cols = []
            if snap.op != "D":
                cols = [self.columns[n] for n in snap.changed if self.columns[n].writable]
                if snap.op == "U":
                    cols += self.auto_update
            key = ("DUI".index(snap.op), tuple(c.name for c in cols))
            try:
                literals = [DEFAULT if c in self.auto_update
                            else to_literal(c, snap.values[c.name], self.srid) for c in cols]
            except RowError as error:
                self._reject(snap, error)
                continue
            groups.setdefault(key, (snap.op, cols, []))[2].append(_Row(snap, literals))
        out = []
        for key in sorted(groups, key=lambda k: k[0]):
            op, cols, rows = groups[key]
            batch, size = [], 0
            for row in rows:
                length = 100 + sum(len(json.dumps(text)) for text in row.literals)
                if batch and (len(batch) == BATCH_ROWS or size + length > BATCH_BYTES):
                    out.append(_Batch(op, cols, batch))
                    batch, size = [], 0
                batch.append(row)
                size += length
            out.append(_Batch(op, cols, batch))
        return out

    def _sql(self, batch):
        rows = [(r.snap.amigo_id, None if batch.op == "I" else r.snap.ver, r.literals)
                for r in batch.rows]
        if batch.op == "D":
            return sqlgen.delete_rows(self.ds, rows)
        make = sqlgen.insert_rows if batch.op == "I" else sqlgen.update_rows
        return make(self.ds, batch.cols, rows)

    # -- sending

    def _send(self, batch, retry):
        try:
            answer = self.client.write(self._sql(batch))
        except BadRequest as error:
            if len(batch.rows) > 1:         # find the bad rows, save the good ones
                half = len(batch.rows) // 2
                self._send(_Batch(batch.op, batch.cols, batch.rows[:half]), retry)
                self._send(_Batch(batch.op, batch.cols, batch.rows[half:]), retry)
            elif batch.op == "I":           # perhaps it is there already
                self._look(batch, retry, error)
            else:
                self._reject(batch.rows[0].snap, error)
            return
        except AmigoError as error:
            if not is_unknown_outcome(error):
                raise
            self._look(batch, retry, error)
            return
        versions = {row["amigo_id"]: row.get("_v") for row in answer}
        self._accept([r for r in batch.rows if r.snap.amigo_id in versions], versions)
        missing = [r for r in batch.rows if r.snap.amigo_id not in versions]
        if missing:
            self._look(_Batch(batch.op, batch.cols, missing), retry, None)

    def _look(self, batch, retry, error):
        """The server did not confirm these rows: read them and decide.
        ``error``: BadRequest, an unknown outcome, or None (version moved)."""
        server = {}
        try:
            for _, (rows, _) in _by_id(self.client, self.checkout,
                                       [r.snap.amigo_id for r in batch.rows]):
                server.update((r["amigo_id"], r) for r in rows)
        except AmigoError as problem:
            stopped = isinstance(problem, Cancelled)
            if not stopped and not is_unknown_outcome(problem):
                raise
            if not (stopped and isinstance(error, BadRequest)):     # else: surely not saved
                self.result.unknown += [r.snap.amigo_id for r in batch.rows]
            self.result.stopped = stopped
            raise _Unreachable() from None
        saved, moved, gone, again = [], [], [], []
        for row in batch.rows:
            snap, theirs = row.snap, server.get(row.snap.amigo_id)
            if self._is_saved(batch, row, theirs):
                saved.append(row)
            elif theirs is None and batch.op == "U":
                gone.append(snap.amigo_id)
            elif theirs is not None and theirs["_v"] != snap.ver:
                moved.append(theirs)
            elif isinstance(error, BadRequest):
                self._reject(snap, error)
            elif retry:
                again.append(snap.amigo_id)
            elif error is None:
                self._reject(snap, AmigoError("AmigoCloud did not save this change."))
            else:
                self.result.unknown.append(snap.amigo_id)
        self._accept(saved, {i: r["_v"] for i, r in server.items()}, server)
        if moved or gone:
            clashes = self._note_conflicts(self.checkout.apply_remote(moved, gone))
            if retry:                       # else it keeps changing: leave it for next time
                again += [r["amigo_id"] for r in moved if r["amigo_id"] not in clashes]
        if again:
            for part in self._batches(self.checkout.snapshot(again)):
                self._send(part, retry=False)

    def _note_conflicts(self, applied):
        self.result.conflicts += [i for i in applied.conflicts if i not in self.result.conflicts]
        return applied.conflicts

    def _is_saved(self, batch, row, theirs):
        """Does the server have what this row was meant to become?"""
        if batch.op == "D":
            return theirs is None
        if theirs is None or theirs["_v"] == row.snap.ver:
            return False
        return all(values_equal(c, to_local(c, theirs[c.name]), row.snap.values[c.name])
                   for c in batch.cols if c not in self.auto_update)

    def _accept(self, rows, versions, server=None):
        """These rows are saved. Note that first, then take the server's copy."""
        if not rows:
            return
        snaps = [r.snap for r in rows]
        self.checkout.mark_sent(snaps, versions)
        self.saved.update(s.amigo_id for s in snaps)
        op, count = snaps[0].op, len(snaps)
        if op == "D":
            self.result.deleted += count
            return
        if op == "I":
            self.result.added += count
        else:
            self.result.edited += count
        ids = [s.amigo_id for s in snaps]
        if server is not None:
            self._note_conflicts(self.checkout.finish_push([server[i] for i in ids]))
            return
        try:
            for _, (found, gone) in _by_id(self.client, self.checkout, ids):
                self._note_conflicts(self.checkout.finish_push(found, gone))
        except AmigoError as error:
            if not is_unknown_outcome(error):
                raise
            # Saved, only not read back; the next get_updates() does that.

    def _reject(self, snap, error):
        text = (error.detail or error.message).strip().split("\n")[0]
        if text.startswith("ERROR:"):
            text = text[6:].strip()
        names = {link.parent: link.parent_name for link in self.checkout.links()}
        text = explain(text, self.columns.values(), snap.values, names)
        self.checkout.set_error(snap.amigo_id, text)
        self.result.rejected.append((snap.amigo_id, text))


# -- columns -----------------------------------------------------------------

def push_column(client, checkout, name, progress=_quiet, cancelled=_never, sleep=time.sleep):
    """Add a column the user made in QGIS to AmigoCloud. Its values become
    pending edits. Returns the UpdateResult of the get_updates() that adopts it."""
    column = next((c for c in checkout.local_columns() if c.name == name), None)
    if column is None:
        raise AmigoError("There is no column '%s' that exists only in your copy." % name)
    if column.type is None:
        raise AmigoError("AmigoCloud has no column type that fits '%s'." % name)
    client = _Online(client, checkout)
    if client.permission() != "ADMIN":
        raise PermissionDenied("Only a project administrator can add columns.")
    ds, wanted = checkout.meta["dataset_id"], name.lower()

    def server_columns():
        info = client.dataset(ds)
        schema = client.schema(ds, info.geometry_column)
        return info, schema, schema.column(wanted) is not None

    progress(0, 0, "Adding the column to AmigoCloud")
    info, schema, there = server_columns()
    if not there:
        request = {"name": wanted, "type": column.type, "nullable": True}
        if column.max_length:
            request["max_length"] = column.max_length
        try:
            client.add_column(ds, request)
        except AmigoError as error:
            if not is_unknown_outcome(error):
                raise
        waited = 0
        while not there:
            if waited >= COLUMN_WAIT:
                raise AmigoError("AmigoCloud is still adding the column. "
                                 "Get updates in a few minutes.")
            _check(cancelled)
            sleep(1)
            waited += 1
            info, schema, there = server_columns()
    return _update(client, checkout, info, schema, progress, cancelled)
