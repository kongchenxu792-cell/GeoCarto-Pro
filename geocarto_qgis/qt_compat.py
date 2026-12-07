"""Qt5 / Qt6 compatibility layer for the QGIS bridge.

Only ``qgis.PyQt`` is imported here: QGIS maps that package to PyQt5 or PyQt6 depending on
the running build.  The plugin never imports ``PyQt5``/``PyQt6`` directly.
"""

from __future__ import annotations

from qgis.PyQt import QtCore, QtGui, QtWidgets, QtNetwork  # noqa: F401  (re-exported)

Qt = QtCore.Qt
Signal = QtCore.pyqtSignal
Slot = QtCore.pyqtSlot
QObject = QtCore.QObject
QTimer = QtCore.QTimer
QHostAddress = QtNetwork.QHostAddress
QTcpServer = QtNetwork.QTcpServer
QTcpSocket = QtNetwork.QTcpSocket
QByteArray = QtCore.QByteArray
QSize = QtCore.QSize
QFont = QtGui.QFont
QColor = QtGui.QColor
QIcon = QtGui.QIcon
QAction = QtWidgets.QAction if hasattr(QtWidgets, "QAction") else QtGui.QAction
QDialog = QtWidgets.QDialog
QVBoxLayout = QtWidgets.QVBoxLayout
QHBoxLayout = QtWidgets.QHBoxLayout
QLabel = QtWidgets.QLabel
QPushButton = QtWidgets.QPushButton
QPlainTextEdit = QtWidgets.QPlainTextEdit
QCheckBox = QtWidgets.QCheckBox


def align_left():
    return Qt.AlignmentFlag.AlignLeft if hasattr(Qt, "AlignmentFlag") else Qt.AlignLeft


def align_center():
    return Qt.AlignmentFlag.AlignCenter if hasattr(Qt, "AlignmentFlag") else Qt.AlignCenter


def align_right():
    return Qt.AlignmentFlag.AlignRight if hasattr(Qt, "AlignmentFlag") else Qt.AlignRight


def align_top():
    return Qt.AlignmentFlag.AlignTop if hasattr(Qt, "AlignmentFlag") else Qt.AlignTop


def align_vcenter():
    return Qt.AlignmentFlag.AlignVCenter if hasattr(Qt, "AlignmentFlag") else Qt.AlignVCenter


def local_host():
    """QHostAddress for 127.0.0.1 on both Qt5 and Qt6 enum layouts."""
    try:
        return QHostAddress.SpecialAddress.LocalHost
    except AttributeError:
        return QHostAddress(QHostAddress.LocalHost)


def qgis_success():
    try:
        from qgis.core import Qgis
        return Qgis.MessageLevel.Success if hasattr(Qgis, "MessageLevel") else Qgis.Success
    except Exception:
        return 0


def qgis_warning():
    try:
        from qgis.core import Qgis
        return Qgis.MessageLevel.Warning if hasattr(Qgis, "MessageLevel") else Qgis.Warning
    except Exception:
        return 1


def qgis_critical():
    try:
        from qgis.core import Qgis
        return Qgis.MessageLevel.Critical if hasattr(Qgis, "MessageLevel") else Qgis.Critical
    except Exception:
        return 2


def show_dialog(dialog):
    """Modal helper that works for both Qt5 exec_() and Qt6 exec()."""
    if hasattr(dialog, "exec"):
        return dialog.exec()
    return dialog.exec_()


def open_url(url):
    from qgis.PyQt.QtGui import QDesktopServices
    from qgis.PyQt.QtCore import QUrl
    QDesktopServices.openUrl(QUrl(url))
