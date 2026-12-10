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

_MISSING = object()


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


def enum_member(owner, group, member, default=_MISSING):
    """Return a Qt5/Qt6 (and QGIS 3.x/4.x) enum member without version sniffing.

    Qt6/SIP 6 exposes scoped enums (``QImage.Format.ARGB32``,
    ``QgsLayoutItemPicture.ResizeMode.Zoom``) while Qt5/QGIS 3 additionally keeps the
    unscoped spellings (``QImage.Format_ARGB32``, ``QgsLayoutItemPicture.Zoom``) and some
    QGIS 3 releases already use the scoped form.

    ``owner`` may be a single object or a sequence of candidate owners.  ``group`` may be a
    single scope name or a sequence of candidates.  ``member`` may be a single name or a
    sequence of aliases.  QGIS 4 moved many enums to the ``Qgis`` class and renamed a few
    members (``Qgis.MapGridStyle.FrameAndAnnotationsOnly`` replaces
    ``QgsLayoutItemMapGrid.DisplayMode.FrameAnnotationsOnly``; ``Qgis.RenderUnit.Millimeters``
    replaces ``QgsUnitTypes.RenderMillimeters``), so pass ``(Qgis, LegacyClass)`` plus both
    spellings.  Never pass a bare integer to a SIP 6 setter: an unresolved enum is a
    programming error and raises immediately.
    """
    owners = owner if isinstance(owner, (list, tuple)) else (owner,)
    groups = (group,) if isinstance(group, str) else tuple(group or ())
    members = (member,) if isinstance(member, str) else tuple(member or ())
    for candidate_owner in owners:
        for scope_name in groups:
            scope = getattr(candidate_owner, scope_name, None)
            if scope is None:
                continue
            for candidate_member in members:
                # PyQt6 retains C++ prefixes inside scoped enums for several QtGui types
                # (e.g. QImage.Format.Format_ARGB32, QPainter.CompositionMode.CompositionMode_Multiply).
                for scoped_name in (candidate_member, "%s_%s" % (scope_name, candidate_member)):
                    if hasattr(scope, scoped_name):
                        return getattr(scope, scoped_name)
        for scope_name in groups:
            for candidate_member in members:
                for flat_name in ("%s_%s" % (scope_name, candidate_member), candidate_member):
                    if hasattr(candidate_owner, flat_name):
                        return getattr(candidate_owner, flat_name)
    if default is not _MISSING:
        return default
    raise AttributeError("%s has no enum member %s.%s"
                         % (getattr(owners[0], "__name__", owners[0]),
                            ".".join(groups) or "?", "/".join(members)))


def image_format_argb32():
    """QImage ARGB32 format on PyQt5 (``Format_ARGB32``) and PyQt6 (``Format.Format_ARGB32``).

    The old ``getattr(QImage, "Format_ARGB32", None)`` fallback to the integer ``5`` is
    rejected by PyQt6 and aborts QGIS 4.x with an access violation, so this helper is the
    only supported way to obtain the format.
    """
    return enum_member(QtGui.QImage, "Format", ("Format_ARGB32", "ARGB32"))


def painter_antialiasing():
    """``QPainter.RenderHint.Antialiasing`` / legacy ``QPainter.Antialiasing``."""
    return enum_member(QtGui.QPainter, "RenderHint", "Antialiasing")


def open_url(url):
    from qgis.PyQt.QtGui import QDesktopServices
    from qgis.PyQt.QtCore import QUrl
    QDesktopServices.openUrl(QUrl(url))
