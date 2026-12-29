"""The plugin object QGIS loads: a button that shows or hides the panel."""
import html
import os

from qgis.core import Qgis
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QPushButton

from .bridge.controller import Controller
from .gui.dock import AmigoDock

MENU = "&AmigoCloud"


class AmigoCloudPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.controller = self.dock = self.toolbar = self.action = None

    def initGui(self):  # noqa: N802 (QGIS calls it by this name)
        """Nothing here uses the network: the panel connects when it is first shown."""
        window = self.iface.mainWindow()
        self.controller = Controller(self.iface, window)
        self.dock = AmigoDock(self.controller, window)
        # QGIS shows a dock when it is added. Hide it again: when it was open
        # last time, QGIS restores that by itself afterwards.
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.dock.hide()
        self.dock.visibilityChanged.connect(self.controller.set_panel_visible)
        self.controller.layersMissing.connect(self._offer_checkout)

        self.action = self.dock.toggleViewAction()
        self.action.setIcon(QIcon(os.path.join(os.path.dirname(__file__), "icon.png")))
        self.action.setText("AmigoCloud")
        self.action.setToolTip("Show or hide the AmigoCloud panel")
        self.toolbar = self.iface.addToolBar("AmigoCloud")
        self.toolbar.setObjectName("AmigoCloudToolbar")
        self.toolbar.addAction(self.action)
        self.iface.addPluginToWebMenu(MENU, self.action)

    def unload(self):
        if self.controller is None:
            return
        self.dock.visibilityChanged.disconnect(self.controller.set_panel_visible)
        self.controller.unload()
        self.iface.removePluginWebMenu(MENU, self.action)
        self.toolbar.deleteLater()
        self.dock.close()
        self.iface.removeDockWidget(self.dock)
        self.dock.deleteLater()
        self.controller.deleteLater()
        self.controller = self.dock = self.toolbar = self.action = None

    def _offer_checkout(self, names):
        """A project was opened whose local copies are not on this computer."""
        bar = self.iface.messageBar()
        if len(names) == 1:
            text = "“%s” is not checked out on this computer." % html.escape(names[0])
        else:
            text = "%d layers are not checked out on this computer." % len(names)
        message = bar.createMessage("AmigoCloud", text + " Check out the dataset again to use it.")
        show = QPushButton("Open the AmigoCloud panel", message)
        show.clicked.connect(self._show_panel)
        message.layout().addWidget(show)
        bar.pushWidget(message, Qgis.MessageLevel.Warning)

    def _show_panel(self):
        if self.dock is not None:
            self.dock.show()
            self.dock.raise_()
