"""Client for the AmigoCloud REST API.

An API token travels in every URL, so nothing here puts a URL, or an exception
raised by the HTTP library, into an error that leaves this module. The token of
a login goes in a header instead, and only to our own host.
"""
import hashlib
import http.client
import json
import os
import socket
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Dict, Optional
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit

from .errors import (AmigoError, AuthError, BadRequest, Cancelled, NetworkError, NotFound,
                     PermissionDenied, ServerError, Throttled)
from .login import CLIENT_ID, Login
from .schema import DatasetLink, Schema
from .sqlgen import MAX_PAGE, MAX_URL

READ_ATTEMPTS = 3
BACKOFF = (0.5, 1.5)        # seconds before the 2nd and 3rd attempt
READ_TIMEOUT = 60
WRITE_TIMEOUT = 120
LOGIN_TIMEOUT = 15
CHUNK = 4 * 1024 * 1024      # AmigoCloud takes at most 20 MB in one request
LOGIN_ENDED = "Your AmigoCloud login has ended. Log in again."


@dataclass
class Response:
    status: int
    body: bytes = field(default=b"", repr=False)
    headers: Dict[str, str] = field(default_factory=dict, repr=False)


class Transport:
    """How requests are sent. Raises NetworkError when there is no response."""

    def request(self, method, url, body, headers, timeout):
        raise NotImplementedError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class UrllibTransport(Transport):
    """Standard-library transport, for tests and use outside QGIS."""

    def __init__(self):
        self._opener = urllib.request.build_opener(_NoRedirect)

    def request(self, method, url, body, headers, timeout):
        response = None
        timed_out = False
        try:
            # AmigoCloud refuses Python's default User-Agent.
            headers = {"User-Agent": "amigocloud-qgis", **headers}
            request = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                reply = self._opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as error:     # 3xx, 4xx and 5xx
                reply = error
            with reply:
                response = Response(reply.status, reply.read(), dict(reply.headers))
        except (OSError, http.client.HTTPException, ValueError) as error:
            timed_out = isinstance(getattr(error, "reason", error),
                                   (TimeoutError, socket.timeout))  # differ before 3.10
        # Raised here, not above: the original error can contain the URL.
        if response is None:
            raise NetworkError("AmigoCloud took too long to answer." if timed_out else "")
        return response


@dataclass
class Identity:
    kind: str           # "user" or "project"
    label: str
    email: str = ""


@dataclass
class ProjectInfo:
    id: int
    name: str
    preview_image: str = ""
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class DatasetInfo:
    id: int
    name: str
    geo_type: str = ""
    wkt_geo_type: str = ""
    geometry_column: Optional[str] = None
    master_state: Optional[str] = None
    schema_hash: Optional[str] = None
    read_only: bool = False
    owner_only: bool = False            # only the creator of a row may change it
    bbox: Optional[tuple] = None        # (w, s, e, n) in EPSG:4326
    last_updated: str = ""
    type: str = "vector"
    visible: bool = True
    online_only: bool = False
    preview_image: str = ""
    table_name: str = ""
    display_field: str = ""
    related_table_count: int = 0
    feature_count: Optional[int] = None     # only from Client.dataset()
    raw: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_api(cls, item):
        def text(key):
            return str(item.get(key) or "")

        return cls(
            id=int(item["id"]), name=text("name"), type=text("type") or "vector",
            geo_type=text("geo_type"), wkt_geo_type=text("wkt_geo_type"),
            geometry_column=item.get("geometry_column") or None,
            master_state=_state(item.get("master_state")),
            schema_hash=item.get("schema_hash") or None,
            read_only=bool(item.get("read_only")),
            owner_only=bool(item.get("record_owner_updates_only")),
            visible=item.get("visible") is not False,
            online_only=bool(item.get("online_only")),
            bbox=_parse_bbox(item.get("boundingbox")),
            preview_image=text("preview_image"), last_updated=text("last_updated"),
            table_name=text("table_name"), display_field=text("display_field"),
            related_table_count=int(item.get("related_table_count") or 0),
            feature_count=item.get("feature_count"), raw=dict(item))


@dataclass
class GalleryInfo:
    """Photos that belong to the rows of a dataset."""
    id: int
    name: str
    master_state: Optional[str] = None

    @classmethod
    def from_api(cls, item):
        return cls(int(item["id"]), str(item.get("name") or ""), _state(item.get("master_state")))


def _state(value):
    """A dataset without history has the master state null or "None"."""
    return None if value in (None, "", "None") else str(value)


def _parse_bbox(text):
    """'w s,e n' -> (w, s, e, n); None if missing or not understood."""
    try:
        w, s, e, n = (float(part) for part in str(text or "").replace(",", " ").split())
    except ValueError:
        return None
    return w, s, e, n


def log_in(connection, email, password, transport):
    """Exchange email and password for a Login."""
    try:
        answer = _oauth(connection, transport, "access_token", {
            "grant_type": "password", "username": email, "password": password})
    except AuthError as error:
        if error.code == "invalid_grant":
            raise AuthError("AmigoCloud did not accept this email and password.",
                            code="login", status=error.status) from None
        raise
    return Login.from_answer(email, answer)


def log_out(connection, transport):
    """End the login on AmigoCloud: its tokens stop working everywhere."""
    _oauth(connection, transport, "revoke_token",
           [("token", connection.login.refresh), ("token_type_hint", "refresh_token")])


def _oauth(connection, transport, action, fields):
    """One request about the login itself. Returns the answer as a dict."""
    response = transport.request(
        "POST", "%s/oauth2/%s" % (connection.base_url, action),
        urlencode(dict(fields, client_id=CLIENT_ID)).encode("ascii"),
        {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
        LOGIN_TIMEOUT)
    try:
        answer = json.loads(response.body.decode("utf-8"))
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    if response.status in (400, 401) and answer.get("error"):
        code = str(answer["error"])
        raise AuthError(LOGIN_ENDED if code == "invalid_grant" else
                        "This AmigoCloud server does not accept logins from QGIS. "
                        "Use a token instead.", code=code, status=response.status)
    if not 200 <= response.status < 300:
        raise _error(response)
    if action == "access_token" and not answer.get("access_token"):
        raise ServerError("AmigoCloud sent an answer that could not be read.")
    return answer


class Client:
    """One connection. Methods block; call them from a worker thread.

    Reads are tried up to three times. Writes are sent once: after an error for
    which errors.is_unknown_outcome() is true, the write may have been saved.
    """

    def __init__(self, connection, transport, cancelled=lambda: False, sleep=time.sleep):
        self.connection = connection
        self.transport = transport
        self.cancelled = cancelled
        self.read_timeout = READ_TIMEOUT
        self._sleep = sleep

    def __repr__(self):
        return "Client(%r)" % self.connection

    # -- account and project -------------------------------------------------

    def whoami(self):
        """Who the token belongs to. Project tokens have no user."""
        try:
            me = self._get("/me")
        except AuthError as error:
            if error.code != "project_token_limit":
                raise
            me = None
        if me is None:
            if not self.connection.project_id:
                raise AmigoError("This token works for one project only. "
                                 "Paste the link to that project too.")
            return Identity("project", self.project().name)
        name = " ".join(str(me.get(k) or "") for k in ("first_name", "last_name")).strip()
        email = me.get("email") or ""
        return Identity("user", name or email or "AmigoCloud user", email)

    def projects(self):
        """All projects of a user token."""
        return [_project(item) for item in self._pages("/me/projects")]

    def project(self):
        return _project(self._get(self._path("")))

    def permission(self):
        """"READ", "COLLECT", "EDIT" or "ADMIN"."""
        return str(self._get(self._path("/my_permission_level"))["permission_level"]).upper()

    # -- datasets ------------------------------------------------------------

    def datasets(self):
        """Datasets a user can check out: vector and visible."""
        infos = [DatasetInfo.from_api(item)
                 for item in self._pages(self._path("/datasets"), {"summary": ""})]
        return [info for info in infos if info.type == "vector" and info.visible]

    def dataset(self, id):
        """One dataset, with its feature_count."""
        return DatasetInfo.from_api(self._get(self._path("/datasets/%d" % id)))

    def schema(self, id, geometry_column=None):
        data = self._get(self._path("/datasets/%d/schema" % id))
        return Schema.from_api(data["schema"], geometry_column)

    def master(self, id):
        """Hash of the newest state; None if the dataset has no history."""
        return _state(self._get(self._path("/datasets/%d/states/master" % id)).get("master"))

    def style(self, id):
        return self._get(self._path("/datasets/%d/style" % id)).get("style") or []

    def links(self, id):
        """Links with other datasets, in both directions."""
        return [DatasetLink.from_api(item)
                for item in self._pages(self._path("/datasets/%d/relationships" % id))]

    def image(self, url):
        """Bytes of a preview image. The token is only sent to our own host."""
        base = self.connection.base_url
        url = urljoin(base, url)
        for _ in range(4):
            url = quote(url, safe="%/:=&?~#+!$,;'@()*[]")       # names with accents
            ours = urlsplit(url)[:2] == urlsplit(base)[:2]
            if ours:
                parts = urlsplit(url)
                url = self._url(parts.path, _params(parts.query), base=url)
            elif urlsplit(url).scheme != "https":
                break
            response = self._read(url, accept="*/*", ours=ours)
            target = _header(response, "location")
            if not 300 <= response.status < 400 or not target:
                return self._checked(response).body
            url = urljoin(url, target)
        raise ServerError("The preview image could not be loaded.")

    def add_column(self, ds, column_dict):
        """Ask for a new column; returns the job id. Watch schema() for it."""
        table = "dataset_%d" % ds
        change = {"type": "DDL", "action": "ADD COLUMN", "entity": table, "parent": None,
                  "data": [{"new": dict({"nullable": True}, **column_dict)}]}
        return self._post(self._path("/datasets/%d/submit_change" % ds),
                          {"change": json.dumps(change)}).get("job")

    # -- photos --------------------------------------------------------------

    def galleries(self, id):
        """The photo galleries of a dataset."""
        return [GalleryInfo.from_api(item)
                for item in self._pages(self._path("/datasets/%d/related_tables" % id))
                if item.get("type") == "gallery"]

    def gallery_columns(self, gallery):
        """Names of the columns: older galleries have fewer."""
        return [c["name"] for c in self._get("/related_tables/%d/schema" % gallery)["schema"]]

    def photo(self, gallery, row, amigo_id, filename, size=""):
        """Bytes of a photo. ``size``: "medium" for a smaller picture; that of a file
        that is not a picture is a symbol."""
        return self.image("%s/related_tables/%d/files/%s/%s/%s%s" % (
            self.connection.base_url, gallery, row, amigo_id, quote(filename, safe=""),
            "?%s=" % size if size else ""))

    def add_photo(self, gallery, row, amigo_id, path, filename, facts=None, sent=None):
        """Send a file in parts. Returns the name AmigoCloud gave it.

        Nothing is saved before the last request. After an unknown outcome look for
        ``amigo_id``: sending it again would store the file twice.
        """
        whole, upload, done = os.path.getsize(path), None, 0
        root, digest = "/related_tables/%d/chunked_upload" % gallery, \
            hashlib.md5(usedforsecurity=False)
        with open(path, "rb") as file:
            while done < whole:
                part = file.read(CHUNK)
                if not part:
                    raise AmigoError("The file changed while it was being sent.")
                digest.update(part)
                upload = self._post_form(
                    root, {"upload_id": upload} if upload else {}, part,
                    {"Content-Range": "bytes %d-%d/%d" % (done, done + len(part) - 1, whole)}
                )["upload_id"]
                done += len(part)
                if sent:
                    sent(done, whole)
        return self._post_form(root + "/complete", dict(
            facts or {}, upload_id=upload, md5=digest.hexdigest(), source_amigo_id=row,
            amigo_id=amigo_id, filename=filename)).get("filename") or filename

    def delete_photo(self, gallery, amigo_id):
        """Raises NotFound if it was gone already."""
        self._check_cancelled()
        self._json(self._send(
            "DELETE", self._url("/related_tables/%d/entries" % gallery, {"amigo_id": amigo_id}),
            None, {"Accept": "application/json"}, WRITE_TIMEOUT))

    # -- SQL -----------------------------------------------------------------

    def select(self, sql):
        """All rows of a SELECT, as dicts.

        The server returns 1000 rows at most. More are fetched by offset, so a
        query that can return more needs an ORDER BY.
        """
        rows = []
        while True:
            page = self._get(self._path("/sql"),
                             {"query": sql, "limit": MAX_PAGE, "offset": len(rows)})
            data = page["data"]
            rows.extend(data)
            if len(data) < MAX_PAGE or not page.get("next"):
                return rows

    def write(self, sql):
        """Run one INSERT, UPDATE or DELETE; returns its RETURNING rows."""
        return self._post(self._path("/sql"), {"query": sql, "limit": MAX_PAGE}).get("data") or []

    # -- requests ------------------------------------------------------------

    def _path(self, rest):
        if not self.connection.project_id:
            raise AmigoError("Choose a project first.")
        return "/projects/%d%s" % (self.connection.project_id, rest)

    def _url(self, path, params=None, base=None):
        base = base or self.connection.base_url + path
        params = dict(params or {})
        if self.connection.token:
            params["token"] = self.connection.token
        query = urlencode(params)
        parts = urlsplit(base)
        return "%s://%s%s?%s" % (parts.scheme, parts.netloc, parts.path, query)

    def _get(self, path, params=None):
        url = self._url(path, params)
        if len(url) - len(url.split("/api/v1", 1)[0]) > MAX_URL:
            raise AmigoError("The request is too long for AmigoCloud.")
        return self._json(self._read(url))

    def _pages(self, path, params=None):
        """Items of every page. ``next`` links hold the token, so only their
        path and parameters are used, on our own host."""
        root = urlsplit(self.connection.base_url).path
        items, seen = [], set()
        while True:
            page = self._get(path, params)
            items.extend(page.get("results") or [])
            if not page.get("next"):
                return items
            link = urlsplit(page["next"])
            path, params = link.path, _params(link.query)
            if path.startswith(root):
                path = path[len(root):]
            key = (path, tuple(sorted(params.items())))
            if key in seen:
                raise ServerError("AmigoCloud sent the same page of the list twice.")
            seen.add(key)

    def _send(self, method, url, body, headers, timeout, ours=True):
        login = self.connection.login
        if login is None or not ours:
            return self.transport.request(method, url, body, headers, timeout)

        def send(access):
            return self.transport.request(
                method, url, body, dict(headers, Authorization="Bearer " + access), timeout)

        access = login.current(self._renewal)
        response = send(access)
        if response.status == 401:      # refused before anything was done: safe to repeat
            response = send(login.renew(access, self._renewal))
        return response

    def _renewal(self, refresh):
        try:
            return _oauth(self.connection, self.transport, "access_token",
                          {"grant_type": "refresh_token", "refresh_token": refresh})
        except AuthError as error:
            raise AuthError(error.message, code="login", status=error.status) from None

    def _read(self, url, accept="application/json", ours=True):
        """GET with retries. Returns any response below 500."""
        for attempt in range(READ_ATTEMPTS):
            if attempt:
                self._wait(BACKOFF[attempt - 1])
            self._check_cancelled()
            try:
                response = self._send(
                    "GET", url, None, {"Accept": accept}, self.read_timeout, ours)
                if not _is_server_error(response.status):
                    return response
                problem = _error(response)
            except NetworkError as error:
                problem = error
        raise problem

    def _post(self, path, payload):
        self._check_cancelled()
        response = self._send(
            "POST", self._url(path), json.dumps(payload).encode("ascii"),
            {"Accept": "application/json", "Content-Type": "application/json"}, WRITE_TIMEOUT)
        return self._json(response)

    def _post_form(self, path, fields, file=None, headers=None):
        """A form with fields and perhaps a file, as multipart/form-data."""
        self._check_cancelled()
        mark, parts = uuid.uuid4().hex, []
        for name, value in fields.items():
            parts.append(b'Content-Disposition: form-data; name="%s"\r\n\r\n%s'
                         % (name.encode("ascii"), str(value).encode("utf-8")))
        if file is not None:
            parts.append(b'Content-Disposition: form-data; name="datafile"; filename="file"\r\n'
                         b"Content-Type: application/octet-stream\r\n\r\n" + file)
        line = b"--" + mark.encode("ascii")
        body = b"".join(line + b"\r\n" + part + b"\r\n" for part in parts) + line + b"--\r\n"
        return self._json(self._send(
            "POST", self._url(path), body, dict(
                headers or {}, Accept="application/json", **{
                    "Content-Type": "multipart/form-data; boundary=" + mark}), WRITE_TIMEOUT))

    def _json(self, response):
        body = self._checked(response).body
        try:
            data = json.loads(body.decode("utf-8"))
        except ValueError:
            data = None
        if not isinstance(data, dict):
            # Also for a write this means "unknown", so not a BadRequest.
            raise ServerError("AmigoCloud sent an answer that could not be read.",
                              status=response.status)
        return data

    def _checked(self, response):
        if 200 <= response.status < 300:
            return response
        if response.status == 401 and self.connection.login:
            raise AuthError(LOGIN_ENDED, code="login", status=401)
        raise _error(response)

    def _check_cancelled(self):
        if self.cancelled():
            raise Cancelled()

    def _wait(self, seconds):
        while seconds > 0:
            self._check_cancelled()
            self._sleep(min(seconds, 0.25))
            seconds -= 0.25


def _project(item):
    return ProjectInfo(int(item["id"]), str(item.get("name") or ""),
                       item.get("preview_image") or "", dict(item))


def _params(query):
    params = dict(parse_qsl(query, keep_blank_values=True))
    params.pop("token", None)
    return params


def _header(response, name):
    for key, value in response.headers.items():
        if key.lower() == name:
            return value
    return ""


def _is_server_error(status):
    return status >= 500 or status == 408


def _error(response):
    """The exception for a response that is not a success."""
    status = response.status
    code, detail = "", ""
    try:
        data = json.loads(response.body.decode("utf-8"))
    except ValueError:
        data = None         # an HTML page from a proxy: nothing useful to show
    if isinstance(data, dict):
        code = data.get("error_code") or ""
        for key in ("error", "detail", "message"):
            if data.get(key):
                value = data[key]
                detail = value if isinstance(value, str) else json.dumps(value)
                break
    known = {401: AuthError, 403: PermissionDenied, 404: NotFound, 429: Throttled}
    if code == "project_token_limit":
        return AuthError("This token belongs to another project.", detail, code, status)
    if status in known:
        return known[status]("", detail, code, status)
    if 400 <= status < 500 and status != 408:
        first = detail.strip().split("\n")[0]
        message = "AmigoCloud did not accept the request" + (": " + first if first else ".")
        return BadRequest(message, detail or message, code, status)
    return ServerError("", detail, code, status)
