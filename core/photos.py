"""The photo galleries of a checked-out dataset.

A gallery is a table on AmigoCloud: every photo has an id, the id of the row it
belongs to and a file. Its list is kept like a dataset, in a checkout of its own
next to that of the dataset, so photos are added and deleted like rows, also
offline. The files are in a folder with the same name:

    d5.gpkg                             the dataset
    d5_g7.gpkg                          the photos in its gallery 7
    d5_g7/<photo id>/<file name>        a file: to be sent, or opened in full size
    d5_g7/<photo id>/preview/<name>     a smaller picture to look at

AmigoCloud can add and delete photos, not change them. A photo is replaced by adding
the new one and then deleting the old one. (Sending a file for an id that exists does
change the row, but once the first file is in its final storage the server goes on
showing that one.)
"""
import hashlib
import ntpath
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from . import sync
from .errors import AmigoError, BadRequest, Cancelled, NotFound, is_unknown_outcome
from .schema import Column, Schema
from .store import Applied, Checkout, remove_files

ROW, FILE, KIND, DATE = "source_amigo_id", "filename", "mime_type", "datetime"
STALE_SECONDS = 24 * 3600       # files of photos that are gone are kept this long
NO_FILE = "The file of this photo is not on this computer. Discard the photo and add it again."
NO_ROW = ("The row this photo belongs to is not on AmigoCloud. Check in that row too, or "
          "discard the photo.")
NO_MOVE = ("A photo cannot be moved to another row. Discard this change, then delete the photo "
           "and add it to the other row.")
NO_GALLERY = "This photo gallery was deleted on AmigoCloud."


# -- where things are --------------------------------------------------------

def gallery_path(path, gallery):
    """``path``: the checkout file of the dataset."""
    return "%s_g%d.gpkg" % (os.path.splitext(path)[0], gallery)


def local(path):
    """{gallery id: checkout file} of the galleries on this computer."""
    path = Path(path)
    out = {}
    for file in sorted(path.parent.glob(path.stem + "_g*.gpkg")):
        number = file.stem[len(path.stem) + 2:]
        if number.isdigit():
            out[int(number)] = str(file)
    return out


def folder(gallery_file):
    """Where the files of a gallery are."""
    return os.path.splitext(gallery_file)[0]


def is_name(name):
    """Whether it is only the name of a file, on any system, and not a way to another
    folder or computer. Names come from other people."""
    return isinstance(name, str) and name not in ("", ".", "..") \
        and not re.search(r"[/\\\0]", name) and not ntpath.splitdrive(name)[0]


def split(file):
    """(checkout file of the gallery, photo id, file name) of a path in folder()."""
    rest, name = os.path.split(os.path.normpath(file))
    root, amigo_id = os.path.split(rest)
    if not name or not re.fullmatch("[0-9a-f]{32}", amigo_id):
        raise AmigoError(NO_FILE)
    return root + ".gpkg", amigo_id, name


def remove(gallery_file):
    remove_files(gallery_file)
    try:
        shutil.rmtree(folder(gallery_file))
    except FileNotFoundError:
        pass


def place_for(file):
    """Where to put a file the user picked for a photo, given its place by name. If the
    photo already has a file of that name, the new one gets another: else nobody could
    see that the photo was replaced."""
    gallery_file, amigo_id, name = split(file)
    taken = os.path.exists(file) or os.path.exists(_preview(file))
    try:
        with Checkout.open(gallery_file, patience=0.3) as checkout:
            taken = taken or (checkout.values(amigo_id) or {}).get(FILE) == name
    except AmigoError:
        pass            # busy: the files have to do
    stem, end = os.path.splitext(file)
    number = 2
    while taken:
        file = "%s_%d%s" % (stem, number, end)
        taken, number = os.path.exists(file) or os.path.exists(_preview(file)), number + 1
    return file


def _staged(gallery_file, amigo_id, name):
    """The file of a photo that was added here, or None. Only from the folder of the
    gallery: a name can come from AmigoCloud, and must not choose what is sent."""
    if not is_name(name):
        return None
    here = os.path.join(folder(gallery_file), amigo_id, name)
    return here if os.path.isfile(here) else None


def _digest(file):
    digest = hashlib.sha256()
    with open(file, "rb") as data:
        for part in iter(lambda: data.read(1 << 20), b""):
            digest.update(part)
    return digest.hexdigest()


def _schema(names, dataset):
    """What is kept of a gallery. AmigoCloud fills in the kind of file and the date."""
    columns = [
        Column("amigo_id", "string", max_length=32, editable=False, nullable=False),
        Column(ROW, "string", max_length=32, alias="Row", related_to=dataset, nullable=False),
        Column(FILE, "string", max_length=256, alias="Photo", nullable=False),
        Column(KIND, "string", max_length=129, alias="Kind", auto_populate=True),
        Column(DATE, "datetime", alias="Date", auto_populate=True)]
    return Schema([c for c in columns if c.name in names])


# -- get updates -------------------------------------------------------------

def update(client, path, progress=sync._quiet, cancelled=sync._never):
    """Bring in the lists of photos, also of galleries that are new. Returns what
    changed as store.Applied. Galleries deleted on AmigoCloud stay, see gone()."""
    with Checkout.open(path) as dataset:
        meta = dataset.meta
    have, total = local(path), Applied()
    for gallery in client.galleries(meta["dataset_id"]):
        sync._check(cancelled)
        progress(0, 0, "Getting the list of photos")
        file = have.get(gallery.id) or gallery_path(path, gallery.id)
        with _open(client, file, gallery, meta) as checkout:
            filling = checkout.meta["state"] != "ready"
            total.add(_sync(client, file, checkout, cancelled))
            if filling:
                _sync(client, file, checkout, cancelled)        # as in sync.check_out()
                checkout.finish_fill()
            checkout.finish_sync(
                master_state=gallery.master_state, dataset_name=gallery.name,
                read_only=meta["read_only"], permission=meta["permission"])
            known = set(checkout.versions()).union(checkout.added_ids())
        _tidy(folder(file), known)
    return total


def _open(client, file, gallery, meta):
    if os.path.exists(file):
        return Checkout.open(file)
    return Checkout.create(
        file, SimpleNamespace(id=meta["dataset_id"], name=gallery.name, display_field=FILE),
        _schema(client.gallery_columns(gallery.id), meta["dataset_id"]), host=meta["host"],
        project_id=meta["project_id"], project_name=meta["project_name"],
        permission=meta["permission"], gallery_id=gallery.id)


def _sync(client, file, checkout, cancelled):
    if checkout.meta["state"] == "ready":
        checkout.settle()
    added = set(checkout.added_ids())
    applied = sync._sync_rows(sync._Online(client, checkout), checkout, sync._quiet, cancelled)
    # There is nothing to choose from here: a photo that was deleted or replaced on this
    # computer still is to be. Of a new one that arrived, the server may have changed
    # the name.
    for clash in checkout.conflicts():
        mine = clash.kind == "deleted_here"
        if not mine and clash.amigo_id not in added and any(
                f.column == FILE for f in clash.fields):
            name = checkout.values(clash.amigo_id)[FILE]
            mine = _staged(file, clash.amigo_id, name) is not None
        checkout.resolve(clash.amigo_id, "mine" if mine else "theirs")
    applied.conflicts = []
    return applied


def _tidy(root, known):
    """Remove the files of photos that are gone. Not at once: a photo that is being
    added has its file before it has a row."""
    try:
        found = [entry for entry in os.scandir(root) if entry.name not in known]
        for entry in found:
            if time.time() - entry.stat().st_mtime > STALE_SECONDS:
                shutil.rmtree(entry.path, ignore_errors=True)
    except OSError:
        pass


def changes(client, path):
    """(added, changed, removed): what update() would bring."""
    out, have = [0, 0, 0], local(path)
    with Checkout.open(path) as dataset:
        ds = dataset.meta["dataset_id"]
    for gallery in client.galleries(ds):
        if gallery.id not in have:
            rows = client.select(sync.sqlgen.count(sync.sqlgen.Gallery(gallery.id, ds, ())))
            out[0] += int(rows[0]["n"])
            continue
        with Checkout.open(have[gallery.id]) as checkout:
            state = checkout.meta["master_state"]
            if gallery.master_state and gallery.master_state == state \
                    and not checkout.needs_reading():
                continue
            known = checkout.versions()
            stale, gone, _ = sync._difference(
                sync._Online(client, checkout), checkout, known, sync._never)
            added = sum(1 for i in stale if i not in known)
            for i, count in enumerate((added, len(stale) - added, len(gone))):
                out[i] += count
    return tuple(out)


def gone(client, path):
    """Checkout files of galleries that were deleted on AmigoCloud. Those with
    changes that were not checked in are not among them."""
    have = local(path)
    if not have:
        return []
    with Checkout.open(path) as dataset:
        there = {g.id for g in client.galleries(dataset.meta["dataset_id"])}
    out = []
    for number, file in have.items():
        if number not in there:
            with Checkout.open(file) as checkout:
                if not checkout.pending_ids():
                    out.append(file)
    return out


# -- local changes -----------------------------------------------------------

def pending(path):
    """Photos added, replaced or deleted here, as store.Change."""
    out = []
    for file in local(path).values():
        with Checkout.open(file, patience=0.3) as checkout:
            if checkout.meta["state"] != "ready":
                continue
            snaps = {s.amigo_id: s for s in checkout.snapshot()}
            found = checkout.pending()
        for change in found:
            snap = snaps.get(change.amigo_id)
            if snap is None:
                continue        # saved in this very moment
            values = snap.values if change.op == "I" else snap.base
            if change.op == "U":
                values = snap.values
            change.row = values[ROW] or ""
            change.label = values[FILE] or "Photo without a file"
            change.fields = [f for f in change.fields if change.op == "U" and f.column in
                             (ROW, FILE)]
            for field in change.fields:     # see NO_MOVE; another file can go anywhere
                field.writable = any(f.column == FILE for f in change.fields)
            out.append(change)
    if out:
        with Checkout.open(path, patience=0.3) as dataset:
            names = dataset.labels({c.row for c in out if c.row})
        for change in out:
            if change.row in names:
                change.label = "%s (%s)" % (change.label, names[change.row])
            for field in change.fields:
                if field.column == ROW:
                    field.names = names
    return out


def discard(path, ids=None):
    """Like Checkout.discard(). New photos go with the new row they belong to."""
    with Checkout.open(path) as dataset:
        for file in local(path).values():
            with Checkout.open(file) as checkout:
                if ids is None:
                    checkout.discard()
                    continue
                lost = [s.amigo_id for s in checkout.snapshot() if s.op == "I"
                        and s.values[ROW] in ids and dataset.values(s.values[ROW]) is None]
                checkout.discard(checkout.pending_ids(ids) + lost)


# -- check in ----------------------------------------------------------------

def check_in(client, path, ids, result, progress=sync._quiet, cancelled=sync._never,
             describe=lambda file: {}):
    """Send added, replaced and deleted photos (all, or the given ids). Comes after the
    check-in of the dataset, whose sync.CheckinResult it adds to: a photo needs its row.

    ``describe(file)``: {"datetime": .., "location": ..} of a picture, if known.
    """
    files = {}
    for number, file in local(path).items():
        with Checkout.open(file) as checkout:
            waiting = checkout.pending_ids(ids)
        if waiting:
            files[number] = (file, waiting)
    if not files:
        return result
    if result.stopped:
        result.not_sent += [i for _, waiting in files.values() for i in waiting]
        return result
    with Checkout.open(path) as dataset:
        ds, rows = dataset.meta["dataset_id"], set(dataset.versions())
    total = sum(len(waiting) for _, waiting in files.values())
    job = _CheckIn(client, rows, result, progress, cancelled, describe, total)
    try:
        there = {g.id for g in client.galleries(ds)}
        for number, (file, waiting) in files.items():
            with Checkout.open(file) as checkout:
                job.run(number, file, checkout, waiting, number in there)
    except AmigoError as error:
        if not isinstance(error, Cancelled) and not is_unknown_outcome(error):
            raise
        result.stopped = isinstance(error, Cancelled)
    told = job.told.union(result.unknown)
    result.not_sent += [i for _, waiting in files.values() for i in waiting if i not in told]
    if result.stopped and not any((
            result.added, result.edited, result.deleted, result.conflicts, result.rejected,
            result.unknown, result.already_there, result.set_aside)):
        raise Cancelled()
    return result


class _CheckIn:
    def __init__(self, client, rows, result, progress, cancelled, describe, total):
        self.client, self.rows, self.result = client, rows, result
        self.progress, self.cancelled, self.describe = progress, cancelled, describe
        self.total, self.done = total, 0
        self.told = set()       # what became of these is in the result

    def run(self, gallery, file, checkout, waiting, there):
        self.gallery, self.file, self.checkout = gallery, file, checkout
        self.online = sync._Online(self.client, checkout)
        checkout.clear_errors(waiting)
        if not there:
            for amigo_id in waiting:
                self._reject(amigo_id, NO_GALLERY)
            return
        _sync(self.client, file, checkout, self.cancelled)
        snaps = checkout.snapshot(waiting)
        for amigo_id in set(waiting) - {s.amigo_id for s in snaps}:
            self.told.add(amigo_id)
            self.result.already_there.append(amigo_id)
        # Deleted ones first: users also replace a photo by deleting it and adding another.
        for snap in sorted(snaps, key=lambda s: "DUI".index(s.op)):
            self._show(0, 1)
            sync._check(self.cancelled)
            if snap.op == "D":
                self._delete(snap)
            elif snap.op == "U" and FILE not in snap.changed:
                self._reject(snap.amigo_id, NO_MOVE)
            else:
                self._add(snap)
            self.done += 1
        checkout.finish_sync()

    def _show(self, sent, size):
        self.progress(int(100 * (self.done + sent / size)), 100 * self.total,
                      "Sending photo %d of %d" % (self.done + 1, self.total))

    def _reject(self, amigo_id, text):
        self.checkout.set_error(amigo_id, text)
        self.result.rejected.append((amigo_id, text))
        self.told.add(amigo_id)

    def _attempt(self, snap, send, amigo_id, there):
        """``send()`` until it is known what became of it. True if it worked: then the
        photo ``amigo_id`` is on the server, or is not (``there``)."""
        for again in (True, False):
            try:
                send()
                return True
            except AmigoError as error:
                if not is_unknown_outcome(error):
                    if not isinstance(error, (BadRequest, NotFound)):
                        raise           # not about this photo
                    self._reject(snap.amigo_id, (error.detail or error.message).split("\n")[0])
                    return False
                problem = error
            try:
                found = [r for _, (rows, _) in sync._by_id(
                    self.online, self.checkout, [amigo_id]) for r in rows]
            except AmigoError as error:
                self.told.add(snap.amigo_id)
                self.result.unknown.append(snap.amigo_id)
                raise error
            if bool(found) == there:
                return True
            if not again or self.cancelled():
                raise problem       # surely not saved: it stays in the list
        return False

    def _accept(self, snap):
        self.checkout.mark_sent([snap], {})
        self.told.add(snap.amigo_id)

    def _delete(self, snap):
        if self._gone(snap):
            self._accept(snap)
            self.result.deleted += 1

    def _gone(self, snap):
        def send():
            try:
                self.online.delete_photo(self.gallery, snap.amigo_id)
            except NotFound:
                pass            # somebody else was faster
        return self._attempt(snap, send, snap.amigo_id, False)

    def _add(self, snap):
        row, name = snap.values[ROW], snap.values[FILE]
        source = _staged(self.file, snap.amigo_id, name)
        if row not in self.rows:
            return self._reject(snap.amigo_id, NO_ROW)
        if source is None:
            return self._reject(snap.amigo_id, NO_FILE)
        if not os.path.getsize(source):
            return self._reject(snap.amigo_id, "The file of this photo is empty.")
        amigo_id, facts = snap.amigo_id, self.describe(source)
        if snap.op == "U":
            # Always the same id for the same file, so that trying again adds it only once.
            amigo_id = uuid.uuid5(uuid.UUID(snap.amigo_id), "%s %s" % (
                _digest(source), os.path.basename(name))).hex

        def send():
            self.online.add_photo(self.gallery, row, amigo_id, source,
                                  os.path.basename(name), facts, self._show)

        # A replacement can be there already, if the last check-in ended half-way.
        if self.checkout.values(amigo_id) is None or snap.op == "I":
            if not self._attempt(snap, send, amigo_id, True):
                return None
        if snap.op == "I":
            self._accept(snap)
            self.result.added += 1
        elif self._gone(snap):
            self.told.add(snap.amigo_id)
            self.result.edited += 1
            self.checkout.discard([snap.amigo_id])
            self.checkout.apply_remote([], [snap.amigo_id])
        else:
            return None
        try:
            for _, (rows, missing) in sync._by_id(self.online, self.checkout, [amigo_id]):
                self.checkout.finish_push(rows, missing)
                for found in rows:
                    self._keep(source, snap.amigo_id, amigo_id, found[FILE])
        except AmigoError as error:
            if not is_unknown_outcome(error):
                raise
            # Saved, only not read back; the next update() does that.
        return None

    def _keep(self, source, before, amigo_id, name):
        """The photo may have got another name or id: the file here follows."""
        root = folder(self.file)
        target = os.path.join(root, amigo_id, os.path.basename(name or ""))
        if os.path.dirname(source) == os.path.join(root, before) and name and source != target:
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.replace(source, target)
            except OSError:
                pass            # it is only downloaded again


# -- looking at photos -------------------------------------------------------

def at_hand(file, full=False):
    """The file to show for a path in folder(), if it is on this computer."""
    if os.path.isfile(file):
        return file
    preview = _preview(file)
    return preview if not full and os.path.isfile(preview) else None


def _preview(file):
    return os.path.join(os.path.dirname(file), "preview", os.path.basename(file))


def fetch(client, file, full=False):
    """Download a photo, or a smaller picture of it. Returns the file."""
    ready = at_hand(file, full)
    if ready:
        return ready
    gallery_file, amigo_id, name = split(file)
    with Checkout.open(gallery_file) as checkout:
        values, gallery = checkout.values(amigo_id), checkout.meta["gallery_id"]
        if values is None or amigo_id in checkout.added_ids():
            raise AmigoError(NO_FILE)
    data = client.photo(gallery, values[ROW], amigo_id, values[FILE], "" if full else "medium")
    target = file if full else _preview(file)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    part = "%s.%d.part" % (target, threading.get_ident())
    with open(part, "wb") as out:
        out.write(data)
    os.replace(part, target)
    return target
