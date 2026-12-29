"""Errors the plugin can show to a user.

Every message is plain text and is cleaned of access tokens on the way in, so
an AmigoError is always safe to display or log.
"""
import re

_TOKEN = re.compile(r"[RCEA](?::|%(?:25)*3A)[A-Za-z0-9]{38,}", re.IGNORECASE)


def redact(text):
    """Replace anything that looks like an access token (raw or URL-encoded)."""
    return _TOKEN.sub("[token]", str(text))


class AmigoError(Exception):
    """Base class. ``message`` can be shown to the user as it is."""

    default = "Something went wrong."

    def __init__(self, message="", detail="", code="", status=None):
        self.message = redact(message or self.default)
        self.detail = redact(detail or "")   # what the server said
        self.code = redact(code or "")       # machine-readable server code
        self.status = status                 # HTTP status, if there was one
        super().__init__(self.message)

    def __str__(self):
        return self.message


class AuthError(AmigoError):
    default = "AmigoCloud did not accept this token."


class PermissionDenied(AmigoError):
    default = "You do not have permission to do this on AmigoCloud."


class NotFound(AmigoError):
    default = "AmigoCloud could not find this item. It may have been deleted."


class Throttled(AmigoError):
    default = "AmigoCloud is busy with other work for this account. Try again in a few minutes."


class BadRequest(AmigoError):
    """The server refused the data. ``detail`` has the server's own words."""

    default = "AmigoCloud did not accept the request."


class RowError(BadRequest):
    """A local value that cannot be sent at all (found before sending)."""

    default = "A value in this row cannot be saved on AmigoCloud."

    def __init__(self, message="", column=""):
        super().__init__(message, detail=message)
        self.column = column


class NetworkError(AmigoError):
    default = "Could not reach AmigoCloud. Check your internet connection."


class ServerError(AmigoError):
    default = "AmigoCloud had a problem answering. Try again in a moment."


class Cancelled(AmigoError):
    default = "Cancelled."


class CheckoutBusy(AmigoError):
    default = "This checkout is being used by another operation. Try again in a moment."


class LayerBeingEdited(AmigoError):
    default = "This layer has unsaved edits. Save them first."


def is_unknown_outcome(exc):
    """True if a write that raised ``exc`` may or may not have been saved."""
    return isinstance(exc, (NetworkError, ServerError))
