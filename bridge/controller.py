"""The one object the panel and its dialogs talk to.

Everything slow runs in a Job (a QGIS task). Jobs receive plain values and hand
plain values back; layers, widgets and signals stay in the main thread.
"""
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from typing import List, Optional

from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCsException,
    QgsFeatureRequest, QgsProject)
from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QPixmap

from . import layers, pictures
from ._compat import api, errors, links, photos, store, sync
from .settings import ConnectionSettings
from .tasks import Job, friendly, log
from .transport import Network, QgisTransport

POLL_SECONDS = 30
# Datasets without history give no cheap sign of a change: look less often.
SLOW_POLL_SECONDS = 300
CONNECT_SECONDS = 15        # how long the first answer may take
TOGETHER = 3                # of several datasets, how many are checked out at the same time
NO_PROJECT = ""
_RANK = {"READ": 0, "COLLECT": 1, "EDIT": 2, "ADMIN": 3}
_TOKEN_LEVEL = {"R": "READ", "C": "COLLECT", "E": "EDIT", "A": "ADMIN"}

_BUSY = {
    "check_out": "Checking out", "open_layer": "Opening", "get_updates": "Getting updates",
    "check_in": "Checking in", "resolve": "Saving your choice", "discard": "Discarding changes",
    "remove_checkout": "Removing", "push_column": "Adding the column",
}
_FAILED = {
    "check_out": "Could not check out", "open_layer": "Could not open",
    "get_updates": "Could not get updates", "check_in": "Could not check in",
    "resolve": "Could not save your choice", "discard": "Could not discard the changes",
    "remove_checkout": "Could not remove the copy", "push_column": "Could not add the column",
}
# These can be stopped half-way. The others are over before anyone could.
_STOPPABLE = ("check_out", "get_updates", "check_in", "push_column")
_NO_AREA = "The area of the map could not be read. Zoom to the place you need and try again."
# Problems that say nothing about the dataset, and pass.
_PASSING = (errors.NetworkError, errors.ServerError, errors.Throttled, errors.CheckoutBusy)


@dataclass
class DatasetRow:
    """What the panel shows for one dataset."""
    id: int
    name: str
    geo: str = "table"                      # point, line, polygon or table
    feature_count: Optional[int] = None
    checked_out: bool = False
    area_only: bool = False
    can_edit: bool = False
    read_only_reason: str = ""
    pending: store.Counts = field(default_factory=store.Counts)
    remote: tuple = (0, 0, 0)               # added, changed, removed by others
    schema_changed: bool = False
    local_columns: List[str] = field(default_factory=list)
    busy: Optional[str] = None
    progress: int = 0
    error: str = ""
    synced_at: Optional[str] = None
    last_updated: str = ""
    thumbnail: Optional[QPixmap] = None
    checked_at: Optional[datetime] = None   # when it was last compared with AmigoCloud
    linked: List[str] = field(default_factory=list)     # datasets to check out with this one
    deletes_in: List[str] = field(default_factory=list)     # ... that lose rows with this one
    can_cancel: bool = False                # the running operation can be stopped
    stopping: bool = False                  # ... and the user asked for that
    kept_columns: List[str] = field(default_factory=list)   # local, by the user's choice


@dataclass
class LocalCopy:
    """What a worker read from one checkout file."""
    path: str
    meta: dict
    schema: object
    counts: store.Counts
    local_columns: List[str]
    links: list = field(default_factory=list)
    galleries: dict = field(default_factory=dict)       # id -> LocalCopy of its photos

    @property
    def ready(self):
        return self.meta.get("state") == "ready"

    @property
    def pending(self):
        """Changes to the rows and to their photos."""
        total = replace(self.counts)
        for gallery in self.galleries.values():
            for name in vars(total):
                setattr(total, name, getattr(total, name) + getattr(gallery.counts, name))
        return total


@dataclass
class Several:
    """Datasets checked out in one go. All lists hold dataset ids."""
    waiting: list = field(default_factory=list)     # (id, area or None)
    running: list = field(default_factory=list)
    done: list = field(default_factory=list)
    empty: list = field(default_factory=list)       # done, but no row in the area
    failed: list = field(default_factory=list)      # the reason is on their cards
    stopped: list = field(default_factory=list)     # by the user, or not begun
    problem: str = ""                               # why the rest was not begun


@dataclass
class _Operation:
    job: Job
    kind: str
    text: str
    locked: list                            # (layer, was read-only, was in edit mode)
    progress: int = -1
    stopping: bool = False


def read_local(path):
    """Worker side: the state of one checkout. Raises if it can't be read."""
    with store.Checkout.open(path) as checkout:
        meta = checkout.meta
        if meta.get("state") != "ready":
            return LocalCopy(path, meta, checkout.schema, store.Counts(), [])
        copy = LocalCopy(path, meta, checkout.schema, checkout.counts(),
                         [column.name for column in checkout.local_columns()],
                         checkout.links())
    for number, file in photos.local(path).items():
        gallery = read_local(file)
        if gallery.ready:
            copy.galleries[number] = gallery
    return copy


class Controller(QObject):
    connectionChanged = pyqtSignal()
    datasetsChanged = pyqtSignal()
    datasetChanged = pyqtSignal(int)
    progress = pyqtSignal(int, int, str)
    operationFinished = pyqtSignal(int, str, object)
    failed = pyqtSignal(int, str, str)
    # Several datasets were checked out in one go (Several). The signals above are not
    # sent for each of them.
    severalFinished = pyqtSignal(object)
    # Names of layers in a project just opened whose local copy is gone.
    layersMissing = pyqtSignal(list)

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self._iface = iface
        self._network = Network(self)
        self._settings = ConnectionSettings()
        self._badges = layers.Badges(iface.layerTreeView())
        self._pictures = pictures.Pictures(self._get_picture, self._open_photo, self)
        self._alive = True
        self._generation = 0        # goes up when the connection changes
        self._jobs = set()          # keeps the Python side of running tasks alive
        self._started = self._visible = False
        self._watched = {}          # layer id -> (layer, slot)
        self._dirty = set()
        self._writing = set()       # files a worker may still be changing
        self._held = set()          # files kept free while QGIS changes edit mode

        self.connection_state = "none"
        # Why the state is "error": "token" (not accepted, or not for this project),
        # "login" (wrong password, or the login has ended), "password" (QGIS did not
        # open what it had saved) or "offline".
        self.problem = ""
        self.project_name = NO_PROJECT
        self.identity_label = ""
        self.permission = ""
        self._connection = None
        self._unsaved = False       # a new connection, not stored yet
        self._projects = []
        self._reset_datasets()
        host, project_id = self._settings.saved()
        self._key = (host, project_id) if host and project_id else None

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(POLL_SECONDS * 1000)
        self._poll_timer.timeout.connect(self._poll)
        self._edit_timer = QTimer(self)
        self._edit_timer.setSingleShot(True)
        self._edit_timer.setInterval(100)
        self._edit_timer.timeout.connect(self._read_edited)

        self._relate_timer = QTimer(self)
        self._relate_timer.setSingleShot(True)
        self._relate_timer.setInterval(0)
        self._relate_timer.timeout.connect(layers.relate)

        project = QgsProject.instance()
        project.layersAdded.connect(self._on_layers_added)
        project.layersWillBeRemoved.connect(self._on_layers_removed)
        project.readProject.connect(self._on_project_read)
        if self._key and layers.find(*self._key):
            self._on_layers_added(layers.find(*self._key))
            self._scan()

    def _reset_datasets(self):
        self._infos = {}            # ds -> api.DatasetInfo
        self._local = {}            # ds -> LocalCopy
        self._details = {}          # ds -> (what it was read for, count, QPixmap)
        self._remote = {}           # ds -> (added, changed, removed, columns changed)
        self._photos = {}           # ds -> ((added, changed, removed), when compared)
        self._checked = {}          # ds -> (server state last compared, when)
        self._errors = {}
        self._passing = set()       # datasets whose error goes away with the next answer
        self._operations = {}
        self._several = None        # a Several while one is under way
        self._compared = {}         # ds -> when it was last compared with the server
        self.checked_at = None      # when the server last answered
        self._epoch = {}            # ds -> number of operations started or ended
        self._listed = False        # the server's list has arrived
        self._polling = False
        self._polled_at = 0.0

    # -- life ---------------------------------------------------------------

    def set_panel_visible(self, visible):
        """Connect when the panel is first shown; poll only while it is visible."""
        self._visible = bool(visible)
        if not visible:
            self._poll_timer.stop()
            return
        self._poll_timer.start()
        if not self._started:
            self._started = True
            # Not now: QGIS may be starting up, and this can ask for a password.
            QTimer.singleShot(0, self._connect_saved)
        elif time.monotonic() - self._polled_at > POLL_SECONDS:
            self._poll()

    def unload(self):
        """Stop everything. No signal is sent and no result is used after this."""
        self._alive = False
        self._generation += 1
        self._poll_timer.stop()
        self._edit_timer.stop()
        self._relate_timer.stop()
        for operation in self._operations.values():
            self._unlock(operation)
        self._operations = {}
        for job in list(self._jobs):
            job.cancel()
        self._network.close()
        project = QgsProject.instance()
        project.layersAdded.disconnect(self._on_layers_added)
        project.layersWillBeRemoved.disconnect(self._on_layers_removed)
        project.readProject.disconnect(self._on_project_read)
        for layer_id in list(self._watched):
            self._unwatch(layer_id)
        for path in list(self._held):
            self._let_go(path)
        self._pictures.close()
        self._badges.close()

    def _start(self, title, work, done, hidden=False, always=None, on_progress=None,
               on_partial=None):
        """Run a job; ``done(job)`` and the signals are dropped if the connection
        changes meanwhile, ``always()`` is not."""
        generation = self._generation

        def current():
            return self._alive and generation == self._generation

        def finish(job):
            self._jobs.discard(job)
            if always:
                always()
            if current():
                self._keep_login()
                done(job)

        job = Job(title, work, finish, hidden)
        if on_progress:
            job.progressed.connect(lambda *news: current() and on_progress(*news))
        if on_partial:
            job.partial.connect(lambda news: current() and on_partial(*news))
        self._jobs.add(job)
        QgsApplication.taskManager().addTask(job)       # it may start at once
        return job

    def _client(self, connection, job):
        return api.Client(connection, QgisTransport(self._network, job.feedback),
                          cancelled=job.cancelled)

    # -- connection ---------------------------------------------------------

    def connect_to(self, token_text, link_text):
        try:
            connection = links.parse_connection(token_text, link_text)
        except errors.AmigoError as exc:
            self.failed.emit(0, "Could not connect", exc.message)
            return
        self._projects = []
        self._unsaved = True
        self._open(connection, NO_PROJECT)

    def log_in(self, email, password):
        """Connect with an account. The password is only used to get the login."""
        host = self.login_host
        same = self._key and self._key[0] == host
        self._projects = []
        self._unsaved = True
        self._open(links.Connection(host, project_id=self._key[1] if same else None),
                   NO_PROJECT, sign_in=(email.strip(), password))

    @property
    def login_host(self):
        return self._settings.saved()[0] or links.DEFAULT_HOST

    @property
    def login_email(self):
        """Of the account in use, or of the one saved."""
        login = self._connection and self._connection.login
        return login.email if login else self._settings.email()

    @property
    def uses_token(self):
        """Connected, or last connected, with a token and not with an account."""
        if self._connection is not None:
            return bool(self._connection.token)
        return self._key is not None and not self._settings.email()

    def _keep_login(self):
        """A job may have renewed the login: store the new tokens."""
        login = self._connection and self._connection.login
        if login and login.changed and not self._unsaved:
            login.changed = False
            self._settings.save_renewed(self._connection)

    def disconnect_account(self):
        ended = self._connection
        self._drop_connection()
        self._settings.clear()
        self._connection = self._key = None
        self._projects = []
        self._unsaved = False
        self.project_name = NO_PROJECT
        self.connection_state = "none"
        self.connectionChanged.emit()
        self.datasetsChanged.emit()
        if ended is not None and ended.login:       # if this fails, it ends by itself
            self._start("Logging out of AmigoCloud", lambda job: api.log_out(
                ended, QgisTransport(self._network, job.feedback)), lambda job: None, hidden=True)

    def cancel_connect(self):
        """Give up connecting; go back to the saved connection if there is one."""
        self._drop_connection()
        self._connection = None
        self._projects = []
        self._unsaved = False
        host, project_id = self._settings.saved()
        self._key = (host, project_id) if host and project_id else None
        self.project_name = NO_PROJECT
        self.connection_state = "none"
        self.connectionChanged.emit()
        self._connect_saved()

    def project_link(self):
        """A link to the project that the connect form understands."""
        if not self._key:
            return ""
        scheme = "http" if self._key[0].startswith(("127.0.0.1", "localhost")) else "https"
        return "%s://%s/projects/%d" % ((scheme,) + self._key)

    @property
    def token_unprotected(self):
        """The old plugin's plain-text copy of the token is still on the disk."""
        return self._settings.unprotected

    def forget_old_token(self):
        self._settings.forget_old()

    def projects(self):
        """Projects of a user token, as far as known. Never waits."""
        return list(self._projects)

    def select_project(self, project_id):
        project = next((p for p in self._projects if p.id == project_id), None)
        if project is None or self._connection is None:
            return
        self._unsaved = True
        self._open(replace(self._connection, project_id=project_id), project.name)

    def refresh(self):
        if self.connection_state == "connecting":
            return
        if self._connection is None:
            self._connect_saved()
        elif self.connection_state == "error" and not self._listed:
            self._open(self._connection, self.project_name)
        else:
            self._errors.clear()
            self._scan()
            self._poll(asked=True)

    def _connect_saved(self):
        if not self._alive or self._connection is not None:
            return
        self.project_name = self._settings.project_name() if self._key else NO_PROJECT
        self._scan()        # what is on this computer can be shown without a connection
        try:
            connection = self._settings.load()
        except errors.AmigoError as exc:
            self._not_connected(exc)
            return
        if connection is None:
            self.project_name = NO_PROJECT
            self.connection_state = "none"
            self.connectionChanged.emit()
            return
        self._open(connection, self.project_name)

    def _drop_connection(self):
        """Forget everything that belongs to the current connection. Layers stay
        locked until the job that works on them has really ended."""
        self._generation += 1
        self._badges.clear()
        for layer_id in list(self._watched):
            self._unwatch(layer_id)
        self._reset_datasets()
        self.identity_label = self.permission = ""
        for job in list(self._jobs):
            job.cancel()        # one that has not begun ends right here

    def _open(self, connection, project_name, sign_in=None):
        """``sign_in``: (email, password) of an account that has no login yet."""
        self._drop_connection()
        self._connection = connection
        self._key = (connection.host, connection.project_id) if connection.project_id else None
        self.project_name = project_name
        self.connection_state = "connecting"
        self.connectionChanged.emit()
        self._scan(then_poll=True)
        known_projects = self._projects

        def work(job):
            mine = connection
            if sign_in:
                mine = replace(mine, login=api.log_in(
                    mine, *sign_in, QgisTransport(self._network, job.feedback)))
            client = self._client(mine, job)
            try:
                account = _account(client, known_projects)
            except errors.AuthError as exc:
                if not sign_in or exc.code != "project":
                    raise
                # Another account, without the project that was open: let it choose.
                mine = replace(mine, project_id=None)
                client = self._client(mine, job)
                account = _account(client, [])
            if not mine.project_id:
                return mine, account, []
            with _access(mine):
                return mine, account, client.datasets()

        self._start("Connecting to AmigoCloud", work, self._opened)

    def _opened(self, job):
        if job.error:
            self._not_connected(job.error)
            return
        self._connection, account, infos = job.result
        if not self._connection.project_id:
            self._key = None
        self.connection_state = "ready"
        if not self._take_account(*account):
            if not self._projects:
                self._not_connected(errors.AmigoError("This account has no projects yet."))
                return
            self.connectionChanged.emit()       # the panel asks for a project
            return
        self._take_infos(infos)
        self.connectionChanged.emit()
        self.datasetsChanged.emit()
        self._match_layers()
        self._fetch_details()
        if self._local:
            self._poll()    # else the scan does it when it is ready
        # Last, and outside this callback: QGIS may ask for the master password.
        QTimer.singleShot(0, self._remember)

    def _take_account(self, identity, projects, project, permission):
        """What _account() found out. False if no project is chosen yet."""
        self._projects = projects
        self.identity_label = identity.label if identity.kind == "user" else "Project token"
        if project is None:
            return False
        self.project_name = project.name
        level = _TOKEN_LEVEL.get(self._connection.token[:1].upper(), "ADMIN")
        self.permission = min(permission, level, key=lambda name: _RANK.get(name, 0))
        return True

    def _remember(self):
        if not self._alive or self._connection is None or self.connection_state != "ready":
            return
        if not self._unsaved:
            self._settings.save_project(self._connection.project_id, self.project_name)
            return
        self._unsaved = False
        if not self._settings.save(self._connection, self.project_name):
            what, again = (("login", "log in") if self._connection.login
                           else ("token", "paste it"))
            self.failed.emit(0, "Connected for this session only",
                             "The %s was not saved because QGIS has no master password to "
                             "protect it. You will need to %s again next time." % (what, again))

    def _not_connected(self, exc):
        if isinstance(exc, errors.Cancelled):
            exc = errors.AmigoError("The connection was cancelled.")
        self.connection_state, self.problem = "error", _problem(exc)
        if not self.project_name:
            self._connection = None
        self.connectionChanged.emit()
        self.datasetsChanged.emit()
        self.failed.emit(0, "Could not connect", exc.message)

    # -- what the panel shows -----------------------------------------------

    def datasets(self):
        found = set(self._infos) | {ds for ds, local in self._local.items() if local.ready}
        return [self._row(ds) for ds in found]

    def _row(self, ds):
        info, local = self._infos.get(ds), self._local.get(ds)
        mine = local if local and local.ready else None
        details = self._details.get(ds, (None, None, None))
        remote = self._remote.get(ds, (0, 0, 0, False))
        operation = self._operations.get(ds)
        waiting = self._is_waiting(ds)
        reason = self._read_only_reason(info, mine)
        error = self._errors.get(ds, "")
        if mine and self._listed and info is None and not error:
            error = "This dataset is no longer in the project on AmigoCloud"
        kept = self._settings.kept_columns(mine.path) if mine and mine.local_columns else []
        return DatasetRow(
            id=ds,
            name=info.name if info else mine.meta.get("dataset_name") or "Dataset %d" % ds,
            geo=_geo(info.wkt_geo_type or info.geo_type if info else mine.meta.get("geo_type")),
            feature_count=details[1],
            checked_out=mine is not None,
            area_only=bool(mine and mine.meta.get("bbox")),
            can_edit=not reason, read_only_reason=reason,
            pending=mine.pending if mine else store.Counts(),
            remote=tuple(map(sum, zip(remote[:3], self._photos.get(ds, ((0, 0, 0),))[0])))
            if mine else (0, 0, 0),
            schema_changed=bool(mine and remote[3]),
            local_columns=[n for n in mine.local_columns if n not in kept] if mine else [],
            busy=operation.text if operation else "Waiting" if waiting else None,
            progress=operation.progress if operation else 0,
            error=error,
            synced_at=mine.meta.get("synced_at") if mine else None,
            last_updated=info.last_updated if info else "",
            thumbnail=details[2],
            checked_at=self._compared.get(ds),
            linked=[self._infos[other].name for other in self._linked(ds)],
            deletes_in=self._deletes_in(ds, mine),
            can_cancel=waiting or bool(operation and operation.kind in _STOPPABLE),
            stopping=bool(operation and operation.stopping),
            kept_columns=list(kept))

    def _linked(self, ds):
        """Datasets linked with a local copy that are not on this computer themselves."""
        mine = self._local.get(ds)
        if mine is None or not mine.ready:
            return []
        found = {column.related_to for column in mine.schema.data_columns}
        for link in mine.links:
            found |= {link.parent, link.child}
        return sorted((other for other in found if other in self._infos
                       and other not in self._operations and not self._is_waiting(other)
                       and not (other in self._local and self._local[other].ready)),
                      key=lambda other: self._infos[other].name.casefold())

    def _deletes_in(self, ds, mine):
        """Names of the datasets where AmigoCloud deletes the rows linked to a deleted one."""
        found = {link.child: link.child_name for link in (mine.links if mine else ())
                 if link.required and link.parent == ds}
        for other, local in self._local.items():    # also when the links are not known yet
            if other in self._infos and local.ready and any(
                    c.related_to == ds and not c.nullable for c in local.schema.data_columns):
                found[other] = self._infos[other].name
        found.pop(ds, None)
        return sorted(found.values(), key=str.casefold)

    def _read_only_reason(self, info, mine):
        permission = self.permission or (mine.meta.get("permission") if mine else "") or ""
        if permission.upper() == "COLLECT":
            return ("Your access lets you add rows on AmigoCloud, but this plugin needs edit "
                    "access. You can view the dataset here.")
        if _RANK.get(permission.upper(), 3 if not permission else 0) < _RANK["EDIT"]:
            return "You can view this project, but not edit it."
        if info.read_only if info else mine and mine.meta.get("read_only"):
            return "This dataset is read-only on AmigoCloud."
        if info.owner_only if info else mine and mine.meta.get("owner_only"):
            return ("On AmigoCloud, only the person who added a row can change it. "
                    "Edit this dataset there.")
        return ""

    def _take_infos(self, infos):
        self._infos = {info.id: info for info in infos}
        self._listed = True
        self._polled_at = time.monotonic()
        self.checked_at = datetime.now(timezone.utc)
        self.problem = ""

    def _fetch_details(self):
        """Row counts and pictures, which the dataset list does not have."""
        connection = self._connection
        wanted = []
        for info in self._infos.values():
            stamp = (info.last_updated, info.master_state)
            if self._details.get(info.id, (None,))[0] != stamp:
                wanted.append((info.id, info.preview_image, stamp))
        if not wanted:
            return

        def work(job):
            client = self._client(connection, job)
            for ds, picture, stamp in wanted:
                count = image = None
                try:
                    count = client.dataset(ds).feature_count
                    image = client.image(picture) if picture else None
                except errors.Cancelled:
                    raise
                except errors.NetworkError:
                    return
                except errors.AmigoError:
                    pass        # a missing picture or count is not worth a message
                job.partial.emit((ds, stamp, count, image))

        self._start("Reading AmigoCloud datasets", work, lambda job: None, hidden=True,
                    on_partial=self._take_details)

    def _take_details(self, ds, stamp, count, image):
        if ds not in self._infos:
            return
        picture = QPixmap()
        if not image or not picture.loadFromData(image):
            picture = None
        self._details[ds] = (stamp, count, picture)
        self.datasetChanged.emit(ds)

    # -- local copies -------------------------------------------------------

    def _scan(self, then_poll=False):
        """Read every checkout of this project on this computer."""
        if not self._key or not self._alive:
            return
        files = layers.checkouts(*self._key)
        for ds in [ds for ds in self._local if ds not in files and ds not in self._operations]:
            del self._local[ds]     # somebody deleted the file
        if not files:
            return
        epochs = dict(self._epoch)

        def work(job):
            found, broken = {}, {}
            for ds, path in files.items():
                if job.cancelled():
                    raise errors.Cancelled()
                try:
                    found[ds] = read_local(path)
                except Exception as exc:
                    broken[ds] = friendly(exc).message
            return found, broken

        def done(job):
            if job.error:
                return
            found, broken = job.result
            for ds, local in found.items():
                if self._epoch.get(ds) == epochs.get(ds):
                    self._local[ds] = local
            self._errors.update(broken)
            self._match_layers()
            self.datasetsChanged.emit()
            if then_poll and self._listed:
                self._poll()

        self._start("Reading local copies", work, done, hidden=True)

    def _read_edited(self):
        """Edits were saved in QGIS: count the pending changes again."""
        for ds in sorted(self._dirty):
            local = self._local.get(ds)
            if ds in self._operations or local is None:
                continue        # the operation reads the file again when it ends
            if self._lost(ds):
                continue
            epoch = self._epoch.get(ds)

            def done(job, ds=ds, epoch=epoch):
                if job.error or self._epoch.get(ds) != epoch:
                    return
                self._local[ds] = job.result
                self._show_badges(ds)
                self.datasetChanged.emit(ds)

            self._start("Counting changes", lambda job, path=local.path: read_local(path),
                        done, hidden=True)
        self._dirty.clear()

    def _lost(self, ds):
        """True, and shown on the card, if somebody deleted a copy that is in use.
        QGIS keeps the file open and says that edits are saved when they are not."""
        if ds not in self._local or ds in self._operations or os.path.exists(self._path(ds)):
            return False
        self._errors[ds] = ("The copy on this computer was removed, perhaps in another QGIS "
                            "window. Edits saved since then could not be kept.")
        for layer in self._layers(ds):
            if not layer.isEditable():
                layer.setReadOnly(True)
        self.datasetChanged.emit(ds)
        return True

    def pending(self, ds):
        """A short read of the local file, so it answers at once. Raises AmigoError
        if the file cannot be read: that is not the same as no changes."""
        rows = self._name_links(ds, self._read(ds, lambda checkout: checkout.pending()),
                                ("before", "after"))
        if self._local.get(ds) is None or not self._local[ds].galleries:
            return rows
        try:
            return rows + photos.pending(self._local[ds].path)
        except Exception as exc:
            raise friendly(exc) from None

    def conflicts(self, ds):
        return self._name_links(ds, self._read(ds, lambda checkout: checkout.conflicts()),
                                ("base", "mine", "theirs"))

    def _name_links(self, ds, items, sides):
        """Show the name of a linked row, as the layer's form does, and not its id."""
        local = self._local.get(ds)
        parents = {c.name: c.related_to for c in local.schema.data_columns
                   if c.related_to} if items else {}
        for column, parent in parents.items():
            fields = [f for item in items for f in item.fields if f.column == column]
            ids = {getattr(f, side) for f in fields for side in sides} - {None, ""}
            names = {amigo_id: "Row %s" % str(amigo_id)[:8] for amigo_id in ids}
            try:
                names.update(self._read(parent, lambda checkout, ids=ids: checkout.labels(ids))
                             or {})
            except errors.AmigoError as exc:
                log(exc.message)        # only the names are missing
            for f in fields:
                f.names = names
        return items

    def _read(self, ds, question):
        local = self._local.get(ds)
        if local is None or not local.ready:
            return []
        try:
            # QGIS stands still meanwhile, so do not wait long for another program.
            with store.Checkout.open(local.path, patience=0.3) as checkout:
                return question(checkout)
        except Exception as exc:
            raise friendly(exc) from None

    # -- polling ------------------------------------------------------------

    def _poll(self, asked=False):
        """Ask the server what is new. Only flags it; nothing is applied."""
        if self._polling or self._connection is None or not self._connection.project_id \
                or self.connection_state == "connecting":
            return
        self._polling = True
        connection, epochs = self._connection, dict(self._epoch)
        copies = {ds: local.path for ds, local in self._local.items()
                  if local.ready and ds not in self._operations}
        checked, now = dict(self._checked), time.monotonic()
        # Photos have a state of their own, which takes one more question per dataset.
        photos_due = {ds for ds in copies if asked or ds not in self._photos
                      or now - self._photos[ds][1] >= SLOW_POLL_SECONDS}
        # Not known yet if there was no connection when the panel opened.
        account_missing, known_projects = not self.permission, self._projects

        def work(job):
            # Scripts that write straight to the file send no signal: look here too.
            local = {}
            for ds, path in copies.items():
                try:
                    local[ds] = read_local(path)
                except Exception as exc:
                    log(friendly(exc).message)
            client = self._client(connection, job)
            account = _account(client, known_projects) if account_missing else None
            with _access(connection):
                infos = client.datasets()
            found, same, pictures_found = {}, [], {}
            for info in infos:
                if info.id not in local:
                    continue
                if info.id in photos_due and (info.related_table_count
                                              or local[info.id].galleries):
                    try:
                        pictures_found[info.id] = photos.changes(client, copies[info.id])
                    except (errors.Cancelled, errors.NetworkError):
                        raise
                    except Exception as exc:
                        log(friendly(exc).message)
                state = (info.master_state, info.schema_hash)
                before, when = checked.get(info.id, (None, 0.0))
                if before == state and not asked and (
                        info.master_state or now - when < SLOW_POLL_SECONDS):
                    if info.master_state:
                        same.append(info.id)
                    continue
                try:
                    with store.Checkout.open(copies[info.id]) as checkout:
                        status = sync.remote_changes(client, checkout)
                    found[info.id] = (state, (_size(status.added), _size(status.changed),
                                              _size(status.removed), bool(status.schema_changed)))
                except (errors.Cancelled, errors.NetworkError):
                    raise
                except Exception as exc:    # one odd dataset must not hide the others
                    log(friendly(exc).message)
            return local, infos, found, same, account, pictures_found

        def done(job):
            self._polling = False
            if job.error:
                self._poll_failed(job.error, asked)
                return
            local, infos, found, same, account, pictures_found = job.result
            if account:
                self._take_account(*account)
            self._take_infos(infos)
            for ds in same + list(found):
                self._compared[ds] = self.checked_at
            for ds in self._passing:
                self._errors.pop(ds, None)
            self._passing.clear()
            for ds, copy in local.items():
                if self._epoch.get(ds) == epochs.get(ds) and ds not in self._dirty:
                    self._local[ds] = copy
                    self._show_badges(ds)
            for ds, (state, remote) in found.items():
                if self._epoch.get(ds) == epochs.get(ds):   # else: an operation knows better
                    self._remote[ds] = remote
                    self._checked[ds] = (state, now)
            for ds, remote in pictures_found.items():
                if self._epoch.get(ds) == epochs.get(ds):
                    self._photos[ds] = (remote, now)
            for ds in copies:
                self._lost(ds)
            if self.connection_state != "ready" or account:
                self.connection_state = "ready"
                self.connectionChanged.emit()
                self._match_layers()        # rights can be known only now
            self.datasetsChanged.emit()
            self._fetch_details()

        self._start("Checking AmigoCloud for updates", work, done, hidden=not asked)

    def _poll_failed(self, exc, asked):
        if isinstance(exc, errors.Cancelled):
            return
        problem = _problem(exc)
        news = (self.connection_state, self.problem) != ("error", problem)
        self._polled_at = time.monotonic()
        self.connection_state, self.problem = "error", problem
        if news:
            self.connectionChanged.emit()
        if news or asked:
            self.failed.emit(0, "Could not reach AmigoCloud" if problem == "offline"
                             else "Could not connect", exc.message)

    # -- operations on one dataset ------------------------------------------

    def cancel(self, ds):
        """Stop as soon as it is known what happened to a write on its way."""
        if self._is_waiting(ds):
            self._several.waiting = [one for one in self._several.waiting if one[0] != ds]
            self._several.stopped.append(ds)
            self.datasetChanged.emit(ds)
            return
        operation = self._operations.get(ds)
        if operation is None or operation.stopping or operation.kind not in _STOPPABLE:
            return
        operation.stopping = True
        operation.text = ("Stopping. Waiting for AmigoCloud to confirm what was sent"
                          if operation.kind == "check_in" else "Stopping")
        self.progress.emit(ds, operation.progress, operation.text)
        self.datasetChanged.emit(ds)
        operation.job.cancel()

    def _operate(self, ds, kind, work, after=None):
        """Run ``work(job)`` for one dataset while its layers are out of edit mode.

        ``after(job)`` runs in the main thread when it succeeded, before the
        panel hears about it. Returns False if it could not start.
        """
        path = self._path(ds)
        if ds in self._operations or path in self._writing:
            self.failed.emit(ds, _FAILED[kind], "Something is still running for this dataset. "
                                                "Wait until it is done.")
            return False
        if self.needs_save(ds):
            self.failed.emit(ds, _FAILED[kind], errors.LayerBeingEdited().message)
            return False

        def run(job):
            try:
                return work(job)
            finally:
                # Also after an error: part of the work may have been saved.
                if os.path.exists(path):
                    try:
                        job.local = read_local(path)
                    except Exception as exc:
                        log(friendly(exc).message)

        operation = _Operation(None, kind, _BUSY[kind], self._lock(ds))
        self._operations[ds] = operation
        self._writing.add(path)
        self._epoch[ds] = self._epoch.get(ds, 0) + 1
        self._errors.pop(ds, None)

        def ended():
            self._writing.discard(path)
            if self._alive and self._operations.get(ds) is not operation:
                # The connection was dropped meanwhile. Show what the job left.
                for layer in self._unlock(operation):
                    layers.reload_data(layer)
                QTimer.singleShot(0, self._scan)    # the next connection is known then

        operation.job = self._start(
            "AmigoCloud: %s %s" % (_BUSY[kind].lower(), self._row_name(ds)), run,
            lambda job: self._operated(ds, operation, after, job),
            always=ended,
            on_progress=partial(self._on_progress, ds, operation))
        self.datasetChanged.emit(ds)
        return True

    def _on_progress(self, ds, operation, percent, text):
        if self._operations.get(ds) is not operation:
            return
        operation.progress = percent
        if not operation.stopping:
            operation.text = text or operation.text
        self.progress.emit(ds, percent, operation.text)

    def _operated(self, ds, operation, after, job):
        del self._operations[ds]
        self._epoch[ds] += 1
        self._checked.pop(ds, None)     # compare again at the next check
        self._photos.pop(ds, None)
        self._dirty.discard(ds)
        before = self._local.get(ds)
        if job.local:
            self._local[ds] = job.local
        elif not os.path.exists(self._path(ds)):
            self._local.pop(ds, None)
        self._follow(ds)
        if before and before.ready and job.local and self._own_layers(ds):
            self._show_photos(ds, set(job.local.galleries) - set(before.galleries))
        self._unlock(operation)
        if job.error is None and after:
            try:
                after(job)
            except errors.AmigoError as exc:
                job.error = exc
        self._show_badges(ds)

        kind, exc = operation.kind, job.error
        if exc is not None and not isinstance(exc, errors.Cancelled):
            self._errors[ds] = exc.message
            if isinstance(exc, _PASSING):
                self._passing.add(ds)
            if exc.code == "columns_changed":
                self._errors.pop(ds)    # the card offers "Get updates" instead
                self._remote[ds] = tuple(self._remote.get(ds, (0, 0, 0))[:3]) + (True,)
        elif exc is None and kind in _STOPPABLE:
            self._compared[ds] = datetime.now(timezone.utc)
        self.datasetChanged.emit(ds)
        if self._several and ds in self._several.running:
            self._one_of_several(ds, exc, job.result)
        elif exc is None:
            self.operationFinished.emit(ds, kind, job.result)
        elif isinstance(exc, errors.Cancelled):
            self.operationFinished.emit(ds, kind, None)
        else:
            self.failed.emit(ds, _FAILED[kind], exc.message)

    def check_out(self, ds, extent_only=False):
        info = self._infos.get(ds)
        if info is None or self._connection is None:
            self.failed.emit(ds, _FAILED["check_out"], "Connect to AmigoCloud first.")
            return
        local = self._local.get(ds)
        if local and local.ready:
            self.open_layer(ds)
            return
        bbox = self._map_area() if extent_only and info.geometry_column else None
        if extent_only and info.geometry_column and bbox is None:
            self.failed.emit(ds, _FAILED["check_out"], _NO_AREA)
            return
        self._check_out(ds, bbox)

    def _check_out(self, ds, bbox, into_view=True):
        """``into_view``: move the map to the new layer and make it the active one."""
        info, connection = self._infos[ds], self._connection
        path, project_name = self._path(ds), self.project_name

        def work(job):
            client = self._client(connection, job)
            count = sync.check_out(client, info, path, bbox=bbox, progress=job.progress_to,
                                   cancelled=job.cancelled, project_name=project_name)
            try:
                style = client.style(ds)
            except errors.AmigoError:
                style = []      # only looks; QGIS picks a colour
            with store.Checkout.open(path) as checkout:
                checkout.set_meta(style=json.dumps(style), owner_only=int(info.owner_only))
                sync.note_links(client, checkout)
            try:
                photos.update(client, path, job.progress_to, job.cancelled)
            except errors.AmigoError as exc:
                log(exc.message)        # the card offers the rest as an update
            return count

        def after(job):
            self._remote.pop(ds, None)
            self._show_layer(ds, into_view)

        return self._operate(ds, "check_out", work, after)

    def check_out_linked(self, ds):
        """Check out the datasets linked with this one that are not here yet."""
        linked = self._linked(ds)
        if len(linked) == 1:
            self.check_out(linked[0])
        else:
            self.check_out_several(linked)

    def check_out_several(self, ids, extent_only=False):
        """Check out some datasets in one go, a few at a time: AmigoCloud limits how much
        one user may ask for at once. More can be added while the first are under way."""
        ids = [ds for ds in dict.fromkeys(ids)
               if ds in self._infos and ds not in self._operations
               and not self._is_waiting(ds)
               and not (ds in self._local and self._local[ds].ready)]
        if self._connection is None or not ids:
            return
        area = self._map_area() if extent_only else None    # the same for all of them
        if extent_only and area is None:
            self.failed.emit(0, _FAILED["check_out"], _NO_AREA)
            return
        if self._several is None:
            self._several = Several()
        self._several.waiting += [
            (ds, area if self._infos[ds].geometry_column else None) for ds in ids]
        for ds in ids:
            self._errors.pop(ds, None)
        self._next_of_several()
        for ds in ids:
            self.datasetChanged.emit(ds)

    def _is_waiting(self, ds):
        return bool(self._several) and any(one[0] == ds for one in self._several.waiting)

    def _next_of_several(self):
        several = self._several
        while several.waiting and len(several.running) < TOGETHER:
            ds, bbox = several.waiting.pop(0)
            if ds not in self._infos:       # deleted on AmigoCloud meanwhile
                several.stopped.append(ds)
                continue
            several.running.append(ds)
            # The map goes to the first one and then stays where it is.
            if not self._check_out(ds, bbox, into_view=len(several.running) == 1
                                   and not several.done):
                several.running.remove(ds)
                several.failed.append(ds)
        if not several.running and not several.waiting:
            self._several = None
            self.severalFinished.emit(several)

    def _one_of_several(self, ds, exc, count):
        several = self._several
        several.running.remove(ds)
        if exc is None:
            several.done.append(ds)
            if not count and self._row(ds).area_only:
                several.empty.append(ds)
        elif isinstance(exc, errors.Cancelled):
            several.stopped.append(ds)
        else:
            several.failed.append(ds)
            if isinstance(exc, (errors.NetworkError, errors.AuthError)):
                # The rest would fail in the same way, one after the other.
                several.problem = exc.message
                several.stopped += [one[0] for one in several.waiting]
                left, several.waiting = several.waiting, []
                for other, _ in left:
                    self.datasetChanged.emit(other)
        self._next_of_several()

    def open_layer(self, ds):
        try:
            self._show_layer(ds)
        except errors.AmigoError as exc:
            self.failed.emit(ds, _FAILED["open_layer"], exc.message)

    def get_updates(self, ds):
        path, gone = self._path(ds), []

        def work(job, client, checkout):
            result = sync.get_updates(client, checkout, progress=job.progress_to,
                                      cancelled=job.cancelled)
            sync.note_links(client, checkout)
            checkout.close()        # see _Online in core/sync.py
            pictures_done = photos.update(client, path, job.progress_to, job.cancelled)
            for name in ("added", "changed", "removed"):
                setattr(result, name, getattr(result, name) + getattr(pictures_done, name))
            gone.extend(photos.gone(client, path))
            return result

        def after(job):
            self._remote[ds] = (0, 0, 0, False)
            self._drop_galleries(ds, gone)

        self._online(ds, "get_updates", work, after)

    def check_in(self, ds, ids=None):
        ids = None if ids is None else list(ids)

        path = self._path(ds)

        def work(job, client, checkout):
            result = sync.check_in(client, checkout, ids, progress=job.progress_to,
                                   cancelled=job.cancelled)
            checkout.close()
            return photos.check_in(client, path, ids, result, job.progress_to, job.cancelled,
                                   pictures.describe)

        def after(job):
            self._remote[ds] = (0, 0, 0, False)

        self._online(ds, "check_in", work, after)

    def push_column(self, ds, name):
        def work(job, client, checkout):
            return sync.push_column(client, checkout, name, progress=job.progress_to,
                                    cancelled=job.cancelled)

        self._online(ds, "push_column", work, lambda job: self._remote.pop(ds, None))

    def keep_column_local(self, ds, name):
        self._settings.keep_column(self._path(ds), name)
        self.datasetChanged.emit(ds)

    def resolve(self, ds, amigo_id, choices):
        path = self._path(ds)

        def work(job):
            with store.Checkout.open(path) as checkout:
                sync.resolve(checkout, amigo_id, choices)
            return amigo_id

        self._operate(ds, "resolve", work)

    def discard(self, ds, ids=None):
        path = self._path(ds)
        ids = None if ids is None else list(ids)

        def work(job):
            with store.Checkout.open(path) as checkout:
                checkout.discard(ids)
            photos.discard(path, ids)

        self._operate(ds, "discard", work)

    def remove_checkout(self, ds):
        """Delete the local copy and its layers, with any changes in it."""
        path = self._path(ds)
        if ds in self._operations or path in self._writing:
            self.failed.emit(ds, _FAILED["remove_checkout"],
                             "Something is still running for this dataset. Wait until it is done.")
            return
        for layer in self._layers(ds):
            if layer.isEditable():
                layer.rollBack()
        QgsProject.instance().removeMapLayers([layer.id() for layer in self._layers(ds)])

        def work(job):
            for attempt in range(20):       # Windows: QGIS may still be closing the file
                try:
                    for file in photos.local(path).values():
                        photos.remove(file)
                    store.remove_files(path)
                    return
                except PermissionError:
                    time.sleep(0.25)
            raise errors.AmigoError("The file is still in use. Close other programs that use it "
                                    "and try again.")

        def after(job):
            self._settings.forget_columns(path)
            self._remote.pop(ds, None)

        self._operate(ds, "remove_checkout", work, after)

    def _online(self, ds, kind, work, after=None):
        """An operation that needs both the server and the local copy."""
        connection, path = self._connection, self._path(ds)
        local = self._local.get(ds)
        if connection is None or local is None or not local.ready:
            self.failed.emit(ds, _FAILED[kind], "Connect to AmigoCloud first."
                             if connection is None else "Check out the dataset first.")
            return

        def run(job):
            with store.Checkout.open(path) as checkout:
                return work(job, self._client(connection, job), checkout)

        self._operate(ds, kind, run, after)

    # -- layers -------------------------------------------------------------

    def _path(self, ds):
        return layers.checkout_path(self._key[0], self._key[1], ds) if self._key else ""

    def _layers(self, ds):
        return layers.find(*self._key, ds) if self._key else []

    def _own_layers(self, ds):
        """Those of the dataset itself, without its photos."""
        return [layer for layer in self._layers(ds) if layers.gallery(layer) is None]

    def _row_name(self, ds):
        info, local = self._infos.get(ds), self._local.get(ds)
        return info.name if info else local.meta.get("dataset_name") if local else str(ds)

    def needs_save(self, ds):
        return any(layer.isEditable() and layer.isModified() for layer in self._layers(ds))

    def save_edits(self, ds):
        """Save the layer's edits and stay in edit mode."""
        for layer in self._layers(ds):
            if layer.isEditable() and layer.isModified() and not layer.commitChanges(False):
                return False, "\n".join(layer.commitErrors()) or "QGIS could not save the edits."
        return True, ""

    def _lock(self, ds):
        """Leave edit mode and stay out of it while the file is being changed."""
        locked = []
        for layer in self._layers(ds):
            editing = layer.isEditable()
            if editing:
                layer.rollBack()        # nothing to lose: needs_save() was False
            locked.append((layer, layer.readOnly(), editing))
            layer.setReadOnly(True)
        return locked

    def _unlock(self, operation):
        """Returns the layers, without those that were closed meanwhile."""
        here, freed = list(QgsProject.instance().mapLayers().values()), []
        for layer, read_only, editing in operation.locked:
            if any(layer is one for one in here):
                layer.setReadOnly(read_only)
                if editing and not read_only:
                    layer.startEditing()
                freed.append(layer)
        operation.locked = []
        return freed

    def _follow(self, ds):
        """Show new rows and columns in the open layers of a dataset."""
        local = self._local.get(ds)
        if local is None or not local.ready:
            return
        for layer in self._layers(ds):
            if layer.isEditable():
                continue
            if not layer.isValid():
                layers.reopen(layer, layers.file_of(layer))
            if layers.gallery(layer) is not None:
                layers.reload_data(layer)
            elif not layers.follow_columns(layer, local.schema):
                layers.reload_data(layer)
        layers.relate()

    def _match_layers(self):
        """Layers of this project that were already open: columns, rights, badge."""
        layers.adopt()
        for ds, local in self._local.items():
            if not local.ready or ds in self._operations or local.path in self._writing:
                continue
            can_edit = not self._read_only_reason(self._infos.get(ds), local)
            for layer in self._layers(ds):
                self._watch(layer)
                if layer.isEditable():
                    continue
                if not layer.isValid():
                    layers.reopen(layer, layers.file_of(layer))
                if layers.gallery(layer) is None:
                    layers.follow_columns(layer, local.schema)
                else:
                    layers.show_pictures(layer)
                layer.setReadOnly(not can_edit)
            self._show_badges(ds)
        layers.relate()

    def _show_layer(self, ds, into_view=True):
        """Bring the dataset's layer into view, adding it if needed."""
        local = self._local.get(ds)
        if local is None or not local.ready:
            raise errors.AmigoError("Check out the dataset first.")
        self._match_layers()
        layer = next((one for one in self._own_layers(ds) if one.isValid()), None)
        fresh = layer is None
        if fresh:
            row = self._row(ds)
            try:
                style = json.loads(local.meta.get("style") or "[]")
            except ValueError:
                style = []
            alone = not QgsProject.instance().mapLayers()
            layer = layers.load(
                local.path, row.name, self._key[0], self._key[1], ds, self.project_name,
                local.schema, row.can_edit, style, local.meta.get("display_field") or "")
            if layer is None:
                raise errors.AmigoError("QGIS could not open the local copy.")
            layers.relate()
            self._show_badges(ds)
        self._show_photos(ds, local.galleries)
        node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
        if node is not None:
            node.setItemVisibilityCheckedParentRecursive(True)
        if not into_view:
            return
        self._iface.setActiveLayer(layer)
        self._bring_into_view(layer, always=fresh and alone)

    def _show_photos(self, ds, wanted):
        """Add the layers of these galleries. The form of a row then lists its photos."""
        local, new = self._local[ds], False
        here = {layers.gallery(layer) for layer in self._layers(ds) if layer.isValid()}
        row = self._row(ds)
        for number in sorted(set(wanted) - here):
            gallery = local.galleries[number]
            layer = layers.load(
                gallery.path, "%s (%s)" % (gallery.meta.get("dataset_name") or "Photos", row.name),
                self._key[0], self._key[1], ds, self.project_name, gallery.schema, row.can_edit,
                display_field=photos.FILE, gallery_id=number)
            if layer is None:
                raise errors.AmigoError("QGIS could not open the list of photos.")
            new = True
        if new:
            layers.relate()
            self._show_badges(ds)

    def _drop_galleries(self, ds, files):
        """These were deleted on AmigoCloud and have nothing that was not checked in."""
        for file in files:
            QgsProject.instance().removeMapLayers([
                layer.id() for layer in self._layers(ds) if layers.file_of(layer) == file])
            try:
                photos.remove(file)
            except OSError:
                continue        # still open somewhere: next time
            self._local[ds].galleries = {
                number: one for number, one in self._local[ds].galleries.items()
                if one.path != file}

    def _get_picture(self, file, done, full=False):
        """Get a photo; ends with done(file or "", problem)."""
        connection = self._connection
        if connection is None or self.connection_state == "connecting":
            QTimer.singleShot(0, partial(done, "", "Open the AmigoCloud panel to connect. Then "
                                                   "the photo can be downloaded."))
            return
        if not self._key or os.path.realpath(os.path.dirname(self._path(0))) != os.path.realpath(
                os.path.dirname(os.path.dirname(os.path.dirname(file)))):
            QTimer.singleShot(0, partial(done, "", "This photo belongs to another AmigoCloud "
                                                   "project. Switch to it in the panel."))
            return
        self._start(
            "Loading a photo", lambda job: photos.fetch(self._client(connection, job), file, full),
            lambda job: done(job.result or "", job.error.message if job.error else ""),
            hidden=not full)

    def _open_photo(self, file):
        def done(ready, problem):
            if ready:
                pictures.open_file(ready)
            else:
                self.failed.emit(0, "Could not open the photo", problem)

        ready = photos.at_hand(file, full=True)
        if ready:
            done(ready, "")
        else:
            self._get_picture(file, done, full=True)

    def _bring_into_view(self, layer, always):
        canvas = self._iface.mapCanvas()
        if not layer.isSpatial() or not layer.featureCount():
            return
        try:
            box = canvas.mapSettings().layerExtentToOutputExtent(layer, layer.extent())
        except QgsCsException:
            return
        if always and not canvas.mapSettings().destinationCrs().isValid():
            canvas.setDestinationCrs(layer.crs())
            box = layer.extent()
        if not box.isFinite() or (not always and canvas.extent().intersects(box)):
            return
        if box.width() == 0 and box.height() == 0:
            canvas.setCenter(box.center())
        else:
            box.scale(1.1)
            canvas.setExtent(box)
        canvas.refresh()

    def zoom_to(self, ds, amigo_id):
        try:
            if not any(layer.isValid() for layer in self._own_layers(ds)):
                self._show_layer(ds)
        except errors.AmigoError as exc:
            self.failed.emit(ds, _FAILED["open_layer"], exc.message)
            return
        layer = next(one for one in self._own_layers(ds) if one.isValid())
        request = QgsFeatureRequest().setFilterExpression(
            "\"amigo_id\" = '%s'" % str(amigo_id).replace("'", "''"))
        ids = [feature.id() for feature in layer.getFeatures(request) if feature.hasGeometry()]
        if ids:
            canvas = self._iface.mapCanvas()
            canvas.zoomToFeatureIds(layer, ids)
            canvas.flashFeatureIds(layer, ids)

    def _map_area(self):
        """What the map shows, as (w, s, e, n) in degrees; None if there is no such area."""
        settings = self._iface.mapCanvas().mapSettings()
        box, crs = settings.visibleExtent(), settings.destinationCrs()
        if box.isEmpty() or not crs.isValid():
            return None
        degrees = QgsCoordinateReferenceSystem("EPSG:4326")
        try:
            box = QgsCoordinateTransform(crs, degrees, QgsProject.instance()) \
                .transformBoundingBox(box)
        except QgsCsException:
            return None
        west, south = max(box.xMinimum(), -180.0), max(box.yMinimum(), -90.0)
        east, north = min(box.xMaximum(), 180.0), min(box.yMaximum(), 90.0)
        return (west, south, east, north) if west < east and south < north else None

    # -- signals from QGIS --------------------------------------------------

    def _watch(self, layer):
        if layer.id() in self._watched:
            return
        slot = partial(self._on_edited, layers.identity(layer)[2])
        layer.afterCommitChanges.connect(slot)
        layer.dataChanged.connect(slot)     # scripts that write past the edit session
        hold = partial(self._hold, layers.file_of(layer))
        for signal in (layer.beforeEditingStarted, layer.beforeCommitChanges,
                       layer.beforeRollBack):
            signal.connect(hold)
        self._watched[layer.id()] = (layer, slot, hold)

    def _unwatch(self, layer_id):
        layer, slot, hold = self._watched.pop(layer_id, (None, None, None))
        if layer is not None:
            try:
                layer.afterCommitChanges.disconnect(slot)
                layer.dataChanged.disconnect(slot)
                layer.beforeEditingStarted.disconnect(hold)
                layer.beforeCommitChanges.disconnect(hold)
                layer.beforeRollBack.disconnect(hold)
            except (RuntimeError, TypeError):
                pass        # the layer is already gone

    def _hold(self, path, *_):
        """QGIS is about to change edit mode, and must have the file to itself or a
        save can be lost. It is done before this event ends, but gives no signal."""
        if path not in self._held:
            self._held.add(path)
            QTimer.singleShot(0, partial(self._let_go, path))
            if not store.reserve(path):
                log("A background check did not finish in time.")

    def _let_go(self, path):
        self._held.discard(path)
        store.release(path)

    def _on_edited(self, ds):
        if ds not in self._operations:
            self._dirty.add(ds)
            self._edit_timer.start()

    def _show_badges(self, ds):
        local = self._local.get(ds)
        for layer in self._layers(ds):
            number = layers.gallery(layer)
            shown = local if number is None else local and local.galleries.get(number)
            self._badges.show(layer, shown.counts.total + shown.counts.conflicts
                              if shown and shown.ready else 0)

    def _on_layers_added(self, added):
        for layer in added:
            if self._key and layers.is_checkout(layer) \
                    and layers.identity(layer)[:2] == self._key:
                self._watch(layer)
                self._show_badges(layers.identity(layer)[2])
        self._relate_timer.start()      # not now: a project may be half read

    def _on_layers_removed(self, layer_ids):
        layers.relate(going=layer_ids)
        for layer_id in layer_ids:
            self._unwatch(layer_id)
            self._badges.remove(layer_id)

    def _on_project_read(self, *_):
        """Reconnect the layers of a project file with the copies on this computer."""
        missing = layers.adopt()
        for layer in QgsProject.instance().mapLayers().values():
            if not layers.is_checkout(layer):
                continue
            path = layers.file_of(layer)
            if os.path.exists(path):
                if not layer.isValid():
                    layers.reopen(layer, path)
            elif not layer.isValid():
                missing.append(layer.name())
        layers.relate()
        self._relate_timer.start()      # QGIS reads the relations of the file after this
        if missing:
            self.layersMissing.emit(missing)
        self._scan()


# -- helpers ------------------------------------------------------------------

@contextmanager
def _access(connection):
    """Say what is wrong when the server refuses the whole project."""
    try:
        yield
    except (errors.PermissionDenied, errors.NotFound):
        text = ("Your account does not have access to project %d. Ask its administrator to add "
                "you, or switch to another project." if connection.login else
                "This token does not give access to project %d. Check the project link, or ask "
                "for a token for this project.")
        raise errors.AuthError(text % (connection.project_id or 0), code="project") from None


def _account(client, projects):
    """Worker side: (identity, projects, project or None, permission)."""
    project_id = client.connection.project_id
    client.read_timeout, usual = CONNECT_SECONDS, client.read_timeout
    with _access(client.connection):
        identity = client.whoami()
        client.read_timeout = usual
        if identity.kind == "user" and not projects:
            projects = client.projects()
        if not project_id:
            return identity, projects, None, ""
        return identity, projects, client.project(), client.permission()


def _problem(exc):
    if isinstance(exc, errors.AuthError):
        return exc.code if exc.code in ("password", "login") else "token"
    return "offline"


def _size(value):
    return value if isinstance(value, int) else len(value)


def _geo(kind):
    kind = (kind or "").upper()
    for word, geo in (("POINT", "point"), ("LINE", "line"), ("POLYGON", "polygon")):
        if word in kind:
            return geo
    return "table"
