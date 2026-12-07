"""QGIS toolbar/menu integration and automatic loopback-server lifecycle."""

from __future__ import annotations

from pathlib import Path

from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtGui import QIcon

from .http_server import BridgeHttpServer
from .qt_compat import QAction, QObject

PLUGIN_DIR = Path(__file__).resolve().parent


class GeoCartoBridgePlugin(QObject):
    def __init__(self, iface):
        super().__init__(iface.mainWindow())
        self.iface = iface
        self.server = BridgeHttpServer(iface, parent=self)
        self.action = None
        self.dialog = None

    # ------------------------------------------------------------------ QGIS lifecycle
    def initGui(self):  # noqa: N802 - QGIS API name
        icon = QIcon(str(PLUGIN_DIR / "assets" / "icon.svg"))
        self.action = QAction(icon, "GeoCarto 桥接", self.iface.mainWindow())
        self.action.setToolTip("启动/查看 GeoCarto-Pro 活 UI 桥接（127.0.0.1:18765）")
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("&GeoCarto", self.action)
        QTimer.singleShot(0, self.start_server)

    def unload(self):
        self.server.stop()
        if self.action is not None:
            self.iface.removePluginMenu("&GeoCarto", self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action = None
        if self.dialog is not None:
            try:
                self.dialog.close()
            except Exception:
                pass
            self.dialog = None

    # ------------------------------------------------------------------ actions
    def start_server(self) -> bool:
        started = self.server.start()
        if not started:
            try:
                self.iface.messageBar().pushWarning(
                    "GeoCarto", "无法监听 127.0.0.1:%d，请检查端口占用" % self.server.port)
            except Exception:
                pass
        return started

    def run(self):
        if not self.server.running:
            self.start_server()
        if self.dialog is None:
            from .console_dialog import BridgeConsoleDialog
            self.dialog = BridgeConsoleDialog(self.server, self.iface.mainWindow())
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
