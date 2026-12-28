"""Background work as QGIS tasks."""
import sqlite3
import time
import traceback

from qgis.core import Qgis, QgsFeedback, QgsMessageLog, QgsTask
from qgis.PyQt.QtCore import pyqtSignal

from ._compat import errors


class Job(QgsTask):
    """Runs ``work(job)`` in a worker thread, then ``done(job)`` in the main one.

    ``work`` must not touch layers, widgets or any other object of the main
    thread: it gets plain values and opens its own client and checkout.
    """

    progressed = pyqtSignal(int, str)       # percent (-1: unknown), text
    partial = pyqtSignal(object)            # results that are ready early

    def __init__(self, title, work, done, hidden=False):
        flags = QgsTask.Flag.CanCancel | QgsTask.Flag.Silent
        if hidden:
            flags |= QgsTask.Flag.Hidden
        super().__init__(title, flags)
        self.feedback = QgsFeedback()
        self.result = None
        self.error = errors.Cancelled()     # stays if it never gets to run
        self.local = None                   # the checkout after the work, if read
        self._work, self._done = work, done
        self._told = (0.0, None, "")

    def cancelled(self):
        return self.feedback.isCanceled()

    def progress_to(self, done, total, text=""):
        """The engine's progress callback; at most ten updates a second."""
        percent = min(100, int(100 * done / total)) if total else -1
        now = time.monotonic()
        when, last_percent, last_text = self._told
        if (percent, text) == (last_percent, last_text) or (
                text == last_text and percent != 100 and now - when < 0.1):
            return
        self._told = (now, percent, text)
        if percent >= 0:
            self.setProgress(percent)
        self.progressed.emit(percent, text or "")

    # -- QgsTask

    def cancel(self):
        self.feedback.cancel()
        super().cancel()

    def run(self):
        try:
            self.result = self._work(self)
            self.error = None
        except Exception as exc:    # an exception leaving run() would end QGIS
            self.error = friendly(exc)
        return self.error is None

    def finished(self, _ok):
        self._work = None       # it may hold a password
        self._done(self)


def friendly(exc):
    """Any exception as an AmigoError with a message for the user."""
    if isinstance(exc, errors.AmigoError):
        return exc
    if isinstance(exc, sqlite3.OperationalError) and (
            "locked" in str(exc) or "busy" in str(exc)):
        return errors.CheckoutBusy()
    log("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    if isinstance(exc, OSError):
        return errors.AmigoError("A file could not be read or written: %s"
                                 % (exc.strerror or type(exc).__name__))
    return errors.AmigoError("Something unexpected went wrong (%s). The QGIS log has the details."
                             % type(exc).__name__)


def log(text):
    QgsMessageLog.logMessage(errors.redact(text), "AmigoCloud", Qgis.MessageLevel.Warning, False)
