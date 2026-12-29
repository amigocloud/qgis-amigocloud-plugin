"""HTTP for the engine, through QGIS so that proxy and certificate settings apply.

The engine runs in worker threads and wants a call that blocks. The two obvious
ways to do that inside QGIS are both unsafe here:

* QgsBlockingNetworkRequest writes the full URL of a failed request to the QGIS
  log, and on AmigoCloud the URL contains the access token.
* Using a QNetworkReply from Python in a worker thread can crash QGIS: PyQt
  hears in the main thread, too late, that the reply was deleted.

So the main thread sends the requests, without waiting for them, and the worker
waits for the answer.
"""
import threading
import time
from functools import partial

from qgis.core import QgsNetworkAccessManager
from qgis.PyQt.QtCore import QByteArray, QObject, Qt, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

from ._compat import api, errors

_REQUEST = QNetworkRequest.Attribute
_ERROR = QNetworkReply.NetworkError
# How long a write may still take to be answered after the user cancelled.
LAST_SECONDS = 10


class _Exchange:
    """One request on its way from a worker to the main thread and back."""

    def __init__(self, method, url, body, headers, timeout):
        self.method, self.url, self.body = method, url, body
        self.headers, self.timeout = headers or {}, timeout
        self.done = threading.Event()
        self.response = None                # api.Response, or None without an answer
        self.problem = ""


class Network(QObject):
    """Lives in the main thread and sends what the workers ask for."""

    _asked = pyqtSignal(object)
    _dropped = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._replies = {}                  # _Exchange -> QNetworkReply
        self._closed = False
        self._asked.connect(self._send, Qt.ConnectionType.QueuedConnection)
        self._dropped.connect(self._abort, Qt.ConnectionType.QueuedConnection)

    # -- called by workers

    def ask(self, exchange):
        if not self._closed:
            self._asked.emit(exchange)

    def drop(self, exchange):
        if not self._closed:
            self._dropped.emit(exchange)

    # -- main thread

    def close(self):
        """Let every waiting worker go. Writes on their way are not stopped."""
        self._closed = True
        for exchange in list(self._replies):
            if exchange.method == "GET":
                self._abort(exchange)
            exchange.done.set()

    def closed(self):
        return self._closed

    def _send(self, exchange):
        if self._closed:
            exchange.done.set()
            return
        request = QNetworkRequest(QUrl.fromEncoded(QByteArray(exchange.url.encode("ascii"))))
        for name, value in exchange.headers.items():
            request.setRawHeader(name.encode("ascii"), str(value).encode("utf-8"))
        # Nothing with a token in it may reach the disk cache, and a session
        # cookie from one account must not be sent with the token of another.
        request.setAttribute(_REQUEST.CacheLoadControlAttribute,
                             QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        request.setAttribute(_REQUEST.CacheSaveControlAttribute, False)
        request.setAttribute(_REQUEST.CookieLoadControlAttribute,
                             QNetworkRequest.LoadControl.Manual)
        request.setAttribute(_REQUEST.CookieSaveControlAttribute,
                             QNetworkRequest.LoadControl.Manual)
        # The client follows redirects itself, without the token for other hosts.
        request.setAttribute(_REQUEST.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setTransferTimeout(int(exchange.timeout * 1000))

        manager = QgsNetworkAccessManager.instance()
        if exchange.method == "GET":
            reply = manager.get(request)
        elif exchange.method == "DELETE":
            reply = manager.deleteResource(request)
        else:
            reply = manager.post(request, QByteArray(exchange.body or b""))
        # The timeout of QGIS itself would write the URL, with the token, to the
        # QGIS log. The transfer timeout above does the same job silently.
        timer = reply.findChild(QTimer, "timeoutTimer")
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        self._replies[exchange] = reply
        reply.finished.connect(partial(self._finished, exchange))

    def _abort(self, exchange):
        reply = self._replies.get(exchange)
        if reply is not None:
            reply.abort()

    def _finished(self, exchange):
        reply = self._replies.pop(exchange, None)
        if reply is None:
            return
        status = reply.attribute(_REQUEST.HttpStatusCodeAttribute)
        failed = reply.error()
        # Codes from 201 up are HTTP errors: those have a status and a body.
        if status is None or (failed != _ERROR.NoError and _number(failed) < 201):
            exchange.problem = _explain(failed)
        else:
            exchange.response = api.Response(
                int(status), bytes(reply.readAll()) if reply.isOpen() else b"",
                {bytes(name).decode("latin-1").lower(): bytes(value).decode("latin-1")
                 for name, value in reply.rawHeaderPairs()})
        reply.deleteLater()
        exchange.done.set()


class QgisTransport:
    """The engine's transport, for one worker. It would freeze the main thread.

    ``feedback`` (QgsFeedback) stops a download when the user cancels. A write
    already on its way gets a little more time, to learn whether AmigoCloud saved
    it. After that nobody waits for the answer, and the outcome is unknown.
    """

    def __init__(self, network, feedback):
        self._network = network
        self._feedback = feedback

    def request(self, method, url, body, headers, timeout):
        if method not in ("GET", "POST", "DELETE"):
            raise ValueError("Unsupported method " + method)
        exchange = _Exchange(method, url, body, headers, timeout)
        self._network.ask(exchange)
        give_up = None
        while not exchange.done.wait(0.1):
            if self._network.closed():
                break       # the plugin is going away: nobody will answer
            if method == "GET" and self._feedback.isCanceled():
                self._network.drop(exchange)
                raise errors.Cancelled()
            if self._feedback.isCanceled():
                give_up = give_up or time.monotonic() + LAST_SECONDS
                if time.monotonic() > give_up:
                    break
        if exchange.response is None:
            if method == "GET" and self._feedback.isCanceled():
                raise errors.Cancelled()
            raise errors.NetworkError(exchange.problem)
        return exchange.response


def _number(code):
    return getattr(code, "value", code)


def _explain(code):
    if code == _ERROR.HostNotFoundError:
        return "Could not find AmigoCloud. Check your internet connection."
    if code in (_ERROR.OperationCanceledError, _ERROR.TimeoutError):
        return "AmigoCloud took too long to answer. Try again in a moment."
    if code == _ERROR.SslHandshakeFailedError:
        return "The secure connection to AmigoCloud failed. Check the network settings of QGIS."
    if 101 <= _number(code) <= 199:
        return "The proxy did not let QGIS through. Check the network settings of QGIS."
    return ""
