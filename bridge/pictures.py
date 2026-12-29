"""Pictures in the forms of photo layers.

QGIS has a widget for files that are kept somewhere else. It asks a "storage" to
get the file it shows and to put away the file the user picks. This one answers
with the folder of the gallery (see core/photos.py): a picked file is copied into
it and sent at the next check-in, a missing picture is downloaded.
"""
import mimetypes
import os
import shutil
from datetime import timezone
from functools import partial

from qgis.core import (
    Qgis, QgsApplication, QgsExifTools, QgsExternalStorage, QgsExternalStorageFetchedContent,
    QgsExternalStorageStoredContent)
from qgis.gui import QgsGui, QgsMapLayerAction
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QDateTime, QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices

from . import layers
from ._compat import errors, photos

STORAGE = layers.STORAGE
_STATUS = Qgis.ContentStatus
_in_use = {}


def _held(content):
    """QGIS owns what a storage returns, but not the Python half of it: without a
    reference that is gone at once, and with it the methods QGIS is about to call."""
    number = id(content)
    _in_use[number] = content
    content.destroyed.connect(lambda *_: _in_use.pop(number, None))
    return content


class _Shown(QgsExternalStorageFetchedContent):
    """A picture on its way into a form."""

    def __init__(self, file, download):
        super().__init__()
        self._file, self._download = file, download

    def filePath(self):  # noqa: N802
        return self._file

    def fetch(self):
        self.setStatus(_STATUS.Running)
        if not layers.is_photo_file(self._file):
            QTimer.singleShot(0, partial(_finish, self, "", photos.NO_FILE))
            return
        ready = photos.at_hand(self._file)
        if ready:       # not now: the form connects its signals first
            QTimer.singleShot(0, partial(_finish, self, ready, ""))
        else:
            self._download(self._file, partial(_finish, self))

    def cancel(self):
        if self.status() == _STATUS.Running:
            self.setStatus(_STATUS.Canceled)
            self.canceled.emit()


def _finish(content, file, problem):
    """The form may have been closed, or show another photo, meanwhile."""
    if sip.isdeleted(content) or content.status() != _STATUS.Running:
        return
    if file:
        content._file = file
        content.setStatus(_STATUS.Finished)
        content.fetched.emit()
    else:
        content.reportError(problem)


class _Kept(QgsExternalStorageStoredContent):
    """A file the user picked, on its way into the folder of the gallery."""

    def __init__(self, source, target):
        super().__init__()
        try:
            target = photos.place_for(target)
        except errors.AmigoError:
            target = ""         # only if the user changed the settings of the widget
        self._source, self._target = source, target

    def url(self):
        """What goes into the field."""
        return os.path.basename(self._target)

    def store(self):
        self.setStatus(_STATUS.Running)
        if not self._target:
            self.reportError("There is no place for this photo. Remove the layer, then open "
                             "it again from the AmigoCloud panel.")
            return
        try:
            os.makedirs(os.path.dirname(self._target), exist_ok=True)
            shutil.copyfile(self._source, self._target)
        except OSError as exc:
            self.reportError("The photo could not be copied: %s" % (exc.strerror or "disk error"))
            return
        self.setStatus(_STATUS.Finished)
        self.stored.emit()

    def cancel(self):
        pass        # it is over at once


class PhotoStorage(QgsExternalStorage):
    def __init__(self, download):
        """``download(file, done)`` ends with done(file or "", problem)."""
        super().__init__()
        self._download = download

    def type(self):
        return STORAGE

    def displayName(self):  # noqa: N802
        return "AmigoCloud photos"

    def doStore(self, path, url, authcfg=""):  # noqa: N802
        return _held(_Kept(path, url))

    def doFetch(self, url, authcfg=""):  # noqa: N802
        return _held(_Shown(url, self._download))


class OpenPhoto(QgsMapLayerAction):
    """In the menu of a photo, in its form and in the attribute table."""

    def __init__(self, show, parent):
        super().__init__("Open photo in full size", parent,
                         Qgis.MapLayerActionTarget.SingleFeature)
        self._show = show
        self.triggeredForFeature.connect(self._go)

    def canRunUsingLayer(self, layer, *_):  # noqa: N802
        return layers.gallery(layer) is not None and layers.is_checkout(layer)

    def _go(self, layer, feature):
        file = layers.photo_file(layer, feature)
        if file:
            self._show(file)


class Pictures:
    """What QGIS knows about our photos while the plugin is running."""

    def __init__(self, download, show, parent):
        self._storage, self._action = PhotoStorage(download), OpenPhoto(show, parent)
        QgsApplication.externalStorageRegistry().registerExternalStorage(self._storage)
        QgsGui.mapLayerActionRegistry().addMapLayerAction(self._action)

    def close(self):
        QgsGui.mapLayerActionRegistry().removeMapLayerAction(self._action)
        QgsApplication.externalStorageRegistry().unregisterExternalStorage(self._storage)
        self._storage = self._action = None


def open_file(file):
    """Show a photo with the program the computer uses for it. The names come from other
    people, so nothing that could be a program is started: then the folder opens."""
    kind = mimetypes.guess_type(file)[0] or ""
    safe = kind != "image/svg+xml" and (
        kind.split("/")[0] in ("image", "video", "audio") or kind == "application/pdf")
    QDesktopServices.openUrl(QUrl.fromLocalFile(file if safe else os.path.dirname(file)))


def describe(file):
    """When and where a picture was taken, for the columns of the gallery."""
    facts = {}
    try:
        taken = QgsExifTools.readTag(file, "Exif.Photo.DateTimeOriginal")
        if isinstance(taken, QDateTime) and taken.isValid():
            # The camera notes no time zone: take that of this computer.
            facts["datetime"] = taken.toPyDateTime().astimezone(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S")
        point, found = QgsExifTools.getGeoTag(file)
        if found and abs(point.x()) <= 180 and abs(point.y()) <= 90:
            facts["location"] = "SRID=4326;POINT(%.8f %.8f)" % (point.x(), point.y())
    except (OSError, OverflowError, ValueError, RuntimeError):
        pass        # not a picture, or an odd one
    return facts
