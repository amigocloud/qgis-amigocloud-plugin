"""Understand what a user pastes: an access token and a project link."""
import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import unquote, urlsplit

from .errors import AmigoError
from .login import Login

DEFAULT_HOST = "app.amigocloud.com"

# Two pastes in one box can end up glued together, on either side.
_TOKEN = re.compile(r"[RCEA]:[A-Za-z0-9]{38}(?:(?![A-Za-z0-9])|(?=https?://))")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s\"'<>]+", re.IGNORECASE)
_BARE_HOST = re.compile(
    r"(?<![\w.@/-])(?:(?:[a-z0-9-]+\.)*amigocloud\.com(?::\d+)?(?![\w.-])"
    r"|(?:(?:[a-z0-9-]+\.)+[a-z]{2,}|localhost|127\.0\.0\.1)(?::\d+)?(?=/))",
    re.IGNORECASE)
_PROJECT = re.compile(r"(?:project-dashboard|projects?)/(\d+)(?!\w)", re.IGNORECASE)
_HOST = re.compile(r"[a-z0-9.-]+", re.IGNORECASE)

_LINK_HELP = ("Open the project in your browser and copy the address, for example "
              "https://app.amigocloud.com/dashboard/#/project-dashboard/1234/datasets")


@dataclass(frozen=True)
class Connection:
    host: str                           # with ":port" if there is one
    token: str = field(default="", repr=False)
    project_id: Optional[int] = None
    login: Optional[Login] = None       # instead of a token

    @property
    def base_url(self):
        scheme = "http" if _is_local(self.host) else "https"
        return "%s://%s/api/v1" % (scheme, self.host)


def _is_local(host):
    return host.split(":")[0] in ("localhost", "127.0.0.1")


def parse_connection(text_token, text_link=""):
    """Find the token, host and project in two text boxes, in any order."""
    boxes = [unquote(text or "").strip() for text in (text_token, text_link)]
    if not any(boxes):
        raise AmigoError("Paste your AmigoCloud token and the link to your project.")

    found = _TOKEN.findall(" ".join(boxes))
    if not found:
        if boxes[0] and not _URL.search(boxes[0]):
            raise AmigoError("This does not look like an AmigoCloud token. A token is a letter, "
                             "a colon and 38 more letters and digits. Copy all of it.")
        raise AmigoError("The token is missing. Create one in AmigoCloud and paste it here.")
    token = found[0]

    # Without the tokens, so their digits are never taken for a project number.
    token_box, link_box = (_TOKEN.sub(" ", text).strip() for text in boxes)
    host = project_id = None
    for text in (link_box, token_box):
        text_host, text_project = _parse_link(text)
        host = host or text_host
        project_id = project_id or text_project
    if link_box and not host and not project_id:
        raise AmigoError("This does not look like a project link. " + _LINK_HELP)
    return Connection(host or DEFAULT_HOST, token, project_id)


def _parse_link(text):
    if re.fullmatch(r"#?\d+", text):
        return None, int(text.lstrip("#")) or None
    host = None
    url = _URL.search(text)
    if url:
        host = _host_of(url.group())
    else:
        bare = _BARE_HOST.search(text)
        if bare:
            host = bare.group().lower()
    project = _PROJECT.search(text)
    return host, int(project.group(1)) if project else None


def _host_of(url):
    try:
        parts = urlsplit(url)
        name, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        name, port, parts = "", None, None
    if not name or not _HOST.fullmatch(name) or parts.username is not None:
        raise AmigoError("This link has no valid address. " + _LINK_HELP)
    host = "%s:%d" % (name, port) if port else name
    if parts.scheme.lower() == ("http" if _is_local(host) else "https"):
        return host
    raise AmigoError("The link must start with %s://." % ("http" if _is_local(host) else "https"))
