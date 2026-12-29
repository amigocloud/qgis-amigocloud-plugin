"""HTTP side of the test server: tokens, routes, limits and injected faults."""
import hashlib
import json
import re
import secrets
import socket
import struct
import sys
import threading
import traceback
import zlib
from email import message_from_bytes, policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

MAX_REQUEST_LINE = 4094
MAX_BODY = 1024 * 1024
MAX_UPLOAD = 20 * 1024 * 1024
DEFAULT_LIMIT, MAX_LIMIT = 100, 1000
API = "/api/v1"


class Reply(Exception):
    """Ends a request with this status and JSON body."""
    def __init__(self, status, body, lost=False):
        super().__init__(status)
        self.status, self.body, self.lost = status, body, lost


def make_secret():
    return secrets.token_hex(15)


def not_found():
    return Reply(404, {"detail": "Not found."})


def preview_png(size=48):
    row = b"\0" + b"\x4d\xab\xf7" * size
    data = zlib.compress(row * size)

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", data) + chunk(b"IEND", b""))


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, state):
        self.state = state
        self.open_sockets = set()
        self.sockets_lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), Handler)

    def process_request(self, request, client_address):
        with self.sockets_lock:
            self.open_sockets.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        with self.sockets_lock:
            self.open_sockets.discard(request)
        super().shutdown_request(request)

    def close_all(self):
        self.server_close()
        with self.sockets_lock:
            for sock in self.open_sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):     # clients may hang up
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    # -- request and reply ---------------------------------------------------
    def do_GET(self):
        self.answer()

    def do_POST(self):
        self.answer()

    def do_DELETE(self):  # noqa: N802
        self.answer()

    def answer(self):
        from .server import Request
        state = self.server.state
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        url = urlsplit(self.path)
        params = dict(parse_qsl(url.query, keep_blank_values=True))
        token = params.pop("token", None)
        secret = url.path.startswith(API + "/oauth2/")
        request = Request(self.command, url.path, params,
                          "" if secret else raw.decode("utf-8", "replace"))
        self.fields = self.parse_body(raw) if self.command == "POST" else {}
        if url.path.endswith("/sql"):
            fields = self.fields if self.command == "POST" else params
            request.sql = str(fields.get("query", ""))
        state.requests.append(request)

        if len(self.raw_requestline.rstrip(b"\r\n")) > MAX_REQUEST_LINE:
            return self.send(request, 400, b"<html><body><h1>Bad Request</h1>"
                             b"Request Line is too large</body></html>", "text/html")
        if length > (MAX_UPLOAD if "/chunked_upload" in url.path else MAX_BODY):
            return self.send(request, 413, b"<html><body><h1>413 Request Entity Too Large</h1>"
                             b"</body></html>", "text/html")

        fault = request.fault = state.take_fault(request)
        if fault == "500_before":
            return self.send_crash(request)
        if fault == "429":
            return self.send_json(request, 429, throttled().body)

        self.base = "http://%s%s" % (self.headers.get("Host"), API)
        try:
            reply = self.route(url.path, params, token)
        except Reply as exc:
            reply = exc
        except Exception:
            if not state.stopping.is_set():
                traceback.print_exc()
            reply = Reply(500, None, lost=True)

        if fault in ("timeout", "drop_connection"):
            if fault == "timeout":
                state.stopping.wait(state.hang_seconds)
            self.close_connection = True
        elif fault or reply.lost:
            self.send_crash(request)
        elif isinstance(reply.body, bytes):
            self.send(request, reply.status, reply.body, "image/png")
        elif reply.status == 302:
            self.send(request, 302, b"", "text/html", location=reply.body)
        else:
            self.send_json(request, reply.status, reply.body)

    def parse_body(self, raw):
        if "json" in self.headers.get("Content-Type", ""):
            try:
                body = json.loads(raw)
            except ValueError:
                return {}
            return body if isinstance(body, dict) else {}
        if "multipart" in self.headers.get("Content-Type", ""):
            form = message_from_bytes(b"Content-Type: " + self.headers["Content-Type"].encode()
                                      + b"\r\n\r\n" + raw, policy=policy.HTTP)
            return {part.get_param("name", header="content-disposition"):
                    part.get_payload(decode=True) if part.get_filename()
                    else part.get_payload(decode=True).decode("utf-8")
                    for part in form.iter_parts()}
        return dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))

    def send_crash(self, request):
        self.send(request, 500, b"<h1>Server Error (500)</h1>", "text/html")

    def send_json(self, request, status, body):
        self.send(request, status, json.dumps(body).encode(), "application/json")

    def send(self, request, status, body, content_type, location=None):
        request.status = status
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(body)

    # -- routes ----------------------------------------------------------------
    def route(self, path, params, token):
        state = self.server.state
        if not path.startswith(API + "/"):
            raise not_found()
        path = path[len(API):].rstrip("/")
        if re.fullmatch(r"/projects/\d+/datasets/\d+/preview\.png", path):
            return Reply(200, preview_png())
        if path.startswith("/storage/"):        # on the real server this is another host
            gallery, amigo_id = path.split("/")[2:4]
            return Reply(200, state.gallery(int(gallery)).storage[amigo_id])
        if path.startswith("/oauth2/") and self.command == "POST":
            return self.oauth(path[len("/oauth2/"):], self.fields)
        bearer = self.headers.get("Authorization", "")
        if token is None and bearer:
            if bearer not in ("Bearer " + access for access in state.logins.values()):
                raise Reply(401, {"error_code": "not_authenticated", "detail":
                                  "Authentication credentials were not provided."})
            token = state.user_token
        if token not in state.tokens:
            raise Reply(401, {"detail": "Invalid token."})
        is_user, self.level = state.tokens[token]
        self.token = token

        match = re.fullmatch(r"/related_tables/(\d+)/(.+)", path)
        if match:
            gallery = state.gallery(int(match.group(1)))
            if gallery is None:
                raise not_found()
            return self.gallery(gallery, match.group(2), params)
        match = re.fullmatch(r"/projects/(\d+)(/.*)?", path)
        if not is_user and not match:
            raise Reply(401, {"error_code": "project_token_limit",
                              "detail": "Project tokens only work with their project."})
        if match:
            project = int(match.group(1))
            if not is_user and project != state.project_id:
                raise Reply(403, {"detail": "This token belongs to another project."})
            if project not in state.projects:
                raise not_found()
            return self.project(project, match.group(2) or "", params)
        if path == "/me" and self.command == "GET":
            return Reply(200, state.user)
        if path == "/me/projects" and self.command == "GET":
            return self.page(path, params, [self.describe_project(p) for p in state.projects])
        raise not_found()

    def oauth(self, action, fields):
        """Like django-oauth-toolkit 0.12: a renewal keeps the refresh token and ends
        the access token before it."""
        state = self.server.state
        if not fields.get("client_id") or not state.logins_allowed:
            raise Reply(401, {"error": "invalid_client"})
        refresh = fields.get("refresh_token")
        with state.lock:
            if action == "revoke_token":
                state.logins.pop(fields.get("token"), None)
                return Reply(200, {})
            if fields.get("grant_type") == "password":
                known = state.passwords.get(fields.get("username", "").lower())
                if known is None or fields.get("password") != known:
                    raise Reply(401, {"error": "invalid_grant",
                                      "error_description": "Invalid credentials given."})
                refresh = make_secret()
            elif refresh not in state.logins:
                raise Reply(401, {"error": "invalid_grant"})
            state.logins[refresh] = make_secret()
            return Reply(200, {"access_token": state.logins[refresh], "refresh_token": refresh,
                               "expires_in": state.login_seconds, "token_type": "Bearer",
                               "scope": "read write"})

    def describe_project(self, project):
        return {"id": project, "name": self.server.state.projects[project], "description": "",
                "url": "%s/projects/%d" % (self.base, project), "preview_image": None}

    def project(self, project, rest, params):
        state = self.server.state
        get = self.command == "GET"
        if rest == "" and get:
            return Reply(200, self.describe_project(project))
        if rest == "/my_permission_level" and get:
            return Reply(200, {"permission_level": self.level, "project_id": project})
        if rest == "/sql":
            return self.sql(project, params if get else self.fields, writing=not get)
        if rest == "/datasets" and get:
            return self.page("/projects/%d/datasets" % project, params, [
                state.describe(ds, self.base) for ds in state.project_datasets(project)])
        if rest == "/datasets/create" and not get:
            return self.create(self.fields)

        match = re.fullmatch(r"/datasets/(\d+)(/.*)?", rest)
        ds = match and state.dataset(project, int(match.group(1)))
        if not ds:
            raise not_found()
        action = match.group(2) or ""
        if action == "/submit_change" and not get:
            return self.submit_change(ds, self.fields)
        if get:
            if action == "":
                return Reply(200, dict(state.describe(ds, self.base),
                                       feature_count=state.feature_count(ds)))
            if action == "/schema":
                return Reply(200, {"schema": ds.columns})
            if action == "/states/master":
                return Reply(200, {"master": state.master(ds.id)})
            if action == "/relationships":
                return self.page("/projects/%d/datasets/%d/relationships" % (project, ds.id),
                                 params, state.relationships(ds))
            if action == "/related_tables":
                return self.page("/projects/%d/datasets/%d/related_tables" % (project, ds.id),
                                 params, state.related_tables(ds, self.base))
            if action == "/style":
                return Reply(200, {"style": ds.style})
        raise not_found()

    def gallery(self, gallery, action, params):
        state = self.server.state
        if action == "schema" and self.command == "GET":
            return Reply(200, {"schema": gallery.columns})
        file = re.fullmatch(r"files/(\w+)/(\w+)/([^/]+)", action)
        if file and self.command == "GET":
            row, amigo_id, name = file.group(1), file.group(2), unquote(file.group(3))
            known = state.photos(gallery.id).get(amigo_id)
            if not known or (known["source_amigo_id"], known["filename"]) != (row, name):
                raise Reply(404, {"detail": "Not found."})
            if amigo_id in gallery.storage and not params:
                return Reply(302, "%s/storage/%d/%s" % (self.base, gallery.id, amigo_id))
            return Reply(200, preview_png() if params else gallery.files[amigo_id][1])
        if self.level not in ("EDIT", "ADMIN"):
            raise Reply(403, {"detail": "You do not have permission to perform this action."})
        if state._datasets[gallery.dataset_id].info.get("read_only"):
            raise Reply(400, {"detail": "Dataset is read only"})
        if action == "entries" and self.command == "DELETE":
            if not state.delete_photo(gallery.id, params.get("amigo_id")):
                raise Reply(404, {"detail": "Entry not found"})
            return Reply(200, {"state_hash": make_secret()})
        if action == "chunked_upload" and self.command == "POST":
            upload = self.fields.get("upload_id") or make_secret()
            held = gallery.uploads.setdefault(upload, bytearray())
            first = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", self.headers.get("Content-Range", ""))
            if not first or int(first.group(1)) != len(held):
                raise Reply(400, {"detail": "Offsets do not match"})
            held += self.fields["datafile"]
            return Reply(200, {"upload_id": upload, "offset": len(held), "expires": ""})
        if action == "chunked_upload/complete" and self.command == "POST":
            fields = dict(self.fields)
            held = gallery.uploads.pop(fields.pop("upload_id"), None)
            if held is None or hashlib.md5(held).hexdigest() != fields.pop("md5"):
                raise Reply(400, {"detail": "md5 checksum does not match"})
            amigo_id, name = state.add_photo(
                gallery.id, fields.pop("source_amigo_id"), held, fields.pop("filename"),
                fields.pop("amigo_id", None), **fields)
            return Reply(200, {"amigo_id": amigo_id, "filename": name,
                               "state_hash": make_secret()})
        raise not_found()

    @staticmethod
    def number(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def next_url(self, path, params, limit, offset):
        """Like the real API, the link to the next page contains the token."""
        query = dict(params, token=self.token, limit=limit, offset=offset)
        return "%s%s?%s" % (self.base, path, urlencode(query))

    def page(self, path, params, items):
        limit = self.number(params.get("limit"), self.server.state.page_size)
        offset = self.number(params.get("offset"), 0)
        more = offset + limit < len(items)
        return Reply(200, {
            "count": len(items), "previous": None,
            "next": self.next_url(path, params, limit, offset + limit) if more else None,
            "results": items[offset:offset + limit]})

    def sql(self, project, fields, writing):
        from .server import SqlError
        query = str(fields.get("query") or "")
        if not query.strip():
            raise Reply(400, {"query": query, "error": "Missing query"})
        limit = self.number(fields.get("limit"), DEFAULT_LIMIT)
        if not 0 <= limit <= MAX_LIMIT:
            limit = DEFAULT_LIMIT           # what the API does: no error, just 100 rows
        offset = max(0, self.number(fields.get("offset"), 0))
        try:
            body, lost = self.server.state.api_sql(query, limit, offset, writing, self.level)
        except SqlError as exc:
            raise Reply(exc.status, {"query": query, "error": str(exc)})
        if not writing and limit and offset + limit < body["count"]:
            body["next"] = self.next_url("/projects/%d/sql" % project, {"query": query},
                                         limit, offset + limit)
        return Reply(200, body, lost)

    # -- jobs ------------------------------------------------------------------
    def submit(self, work):
        if self.level != "ADMIN":
            raise Reply(403, {"detail": "You do not have permission to perform this action."})
        job = self.server.state.submit(work)
        if job is None:
            raise throttled()
        return Reply(200, {"job": job})

    def create(self, fields):
        name, schema = fields.get("name"), fields.get("schema")
        try:
            schema = json.loads(schema) if isinstance(schema, str) else schema
            valid = bool(name) and all(col["name"] and col["type"] for col in schema)
        except (ValueError, TypeError, KeyError):
            valid = False
        if not valid:
            raise Reply(400, {"error": "name and schema are required"})
        return self.submit(lambda: self.server.state.create_dataset(name, schema))

    def submit_change(self, ds, fields):
        state = self.server.state
        try:
            change = json.loads(fields["change"])
            action, items = change["action"], change["data"]
            valid = (change["type"] == "DDL" and change["entity"] == ds.table
                     and "parent" in change and items)
            work = []
            for item in items:
                if action == "ADD COLUMN":
                    new = item["new"]
                    if not new["type"] or "nullable" not in new:
                        valid = False
                    work.append(lambda new=new: state.add_column(ds.id, new))
                elif action == "DROP COLUMN":
                    name = item["old"]["name"]
                    work.append(lambda name=name: state.drop_column(ds.id, name))
                elif action == "ALTER COLUMN":
                    name, new = item["old"]["name"], item["new"]
                    work.append(lambda name=name, new=new: state.alter_column(ds.id, name, **new))
                else:
                    valid = False
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise Reply(400, {"error": "Invalid change"})
        return self.submit(lambda: [step() for step in work])


def throttled():
    return Reply(429, {"error_code": "throttled", "detail": "Too many unfinished jobs."})
