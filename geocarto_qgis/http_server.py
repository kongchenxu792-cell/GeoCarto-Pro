"""QTcpServer mounted on the QGIS main-thread event loop.

Every socket callback, every JSON parse and every PyQGIS operation runs in the QGIS GUI thread,
which is exactly the thread that owns QgsProject, QgsLayout and the canvas.  There is no worker
thread and therefore no cross-thread CIM/Qt crash window.
"""

from __future__ import annotations

import os
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, Optional

from qgis.PyQt.QtCore import QObject, pyqtSignal

from . import bridge_protocol as bp
from .qgis_operations import QgisOperations
from .qt_compat import QTcpServer, QHostAddress, QByteArray, local_host


class BridgeHttpServer(QObject):
    """Localhost-only HTTP bridge with the exact GeoCarto 17-endpoint contract."""

    log_message = pyqtSignal(str)
    telemetry_changed = pyqtSignal()

    def __init__(self, iface=None, port: Optional[int] = None,
                 token: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.port = int(port if port is not None
                        else os.environ.get("GEOCARTO_BRIDGE_PORT", bp.DEFAULT_PORT))
        self.token = token if token is not None else os.environ.get("GEOCARTO_BRIDGE_TOKEN")
        self.operations = QgisOperations(iface)
        self._server: Optional[QTcpServer] = None
        self._parsers: Dict[int, bp.HttpRequestParser] = {}
        self._records: Deque[Dict[str, Any]] = deque(maxlen=20)
        self.requests_total = 0
        self.requests_failed = 0
        self.current_activity: Optional[str] = None
        self.agent_name: Optional[str] = None
        self.last_agent_seen: Optional[float] = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> bool:
        if self._server is not None and self._server.isListening():
            return True
        self._server = QTcpServer(self)
        self._server.newConnection.connect(self._on_new_connection)
        if not self._server.listen(local_host(), self.port):
            self._emit("无法监听 127.0.0.1:%d：%s" % (self.port, self._server.errorString()))
            self._server = None
            return False
        self.port = int(self._server.serverPort())
        self._emit("GeoCarto QGIS 桥接已启动：http://127.0.0.1:%d（17 个端点）" % self.port)
        return True

    def stop(self) -> None:
        self._parsers.clear()
        if self._server is not None:
            self._server.close()
            self._server.deleteLater()
            self._server = None
            self._emit("GeoCarto QGIS 桥接已停止，端口已释放")

    @property
    def running(self) -> bool:
        return bool(self._server is not None and self._server.isListening())

    # ------------------------------------------------------------------ sockets
    def _on_new_connection(self) -> None:
        while self._server is not None and self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            parser = bp.HttpRequestParser()
            self._parsers[id(socket)] = parser
            socket.readyRead.connect(lambda sock=socket: self._on_ready_read(sock))
            socket.disconnected.connect(lambda sock=socket: self._parsers.pop(id(sock), None))

    def _on_ready_read(self, socket) -> None:
        parser = self._parsers.get(id(socket))
        if parser is None:
            socket.disconnectFromHost()
            return
        try:
            parser.feed(bytes(socket.readAll().data()))
            request = parser.next_request()
        except bp.ProtocolError as exc:
            self._write_error(socket, exc)
            return
        except bp.IncompleteRequest:
            return
        except Exception as exc:  # noqa: BLE001 - a malformed socket must never kill the plugin
            self._write_error(socket, bp.ProtocolError(400, "INVALID_REQUEST", str(exc)))
            return
        if request is None:
            return
        self._process(socket, request)

    def _process(self, socket, request: bp.HttpRequest) -> None:
        started = time.perf_counter()
        path = request.path.split("?", 1)[0]
        agent = bp.header_text(request.header(bp.AGENT_HEADER))
        step = bp.header_text(request.header(bp.STEP_HEADER))
        if agent:
            self.agent_name = agent
        self.last_agent_seen = time.time()
        self.current_activity = "%s %s" % (request.method, path)
        status = 200
        payload: Dict[str, Any]
        try:
            validated = bp.validate_http_request(request, self.token)
            data = self.operations.handle(path, validated)
            if path == "/status" and isinstance(data, dict):
                data.update(self.telemetry())
            payload = bp.envelope(data, bp.now_ms(started))
            self._emit("%s %s → 200 %.1f ms%s" % (request.method, path, payload["elapsed_ms"],
                                                  "（%s）" % step if step else ""))
        except bp.ProtocolError as exc:
            status = exc.status
            payload = bp.error_envelope(exc.code, exc.message, bp.now_ms(started))
            self._emit("%s %s → %d %s" % (request.method, path, status, exc.code))
        except Exception as exc:  # noqa: BLE001 - report a clean protocol error, never crash QGIS
            status = 500
            payload = bp.error_envelope("INTERNAL_ERROR", str(exc), bp.now_ms(started))
            self._emit("%s %s → 500 %s" % (request.method, path, exc))
        finally:
            self.current_activity = None
        self.requests_total += 1
        if status >= 400:
            self.requests_failed += 1
        self._records.append({
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "method": request.method,
            "path": path,
            "status": status,
            "elapsed_ms": payload.get("elapsed_ms", 0.0),
            "ok": payload.get("ok", False),
            "error_code": (payload.get("error") or {}).get("code"),
            "step_desc": step,
            "agent_name": agent,
        })
        self.telemetry_changed.emit()
        socket.write(QByteArray(bp.json_response(status, payload)))
        try:
            socket.flush()
        except Exception:
            pass
        socket.disconnectFromHost()

    def _write_error(self, socket, exc: bp.ProtocolError) -> None:
        self.requests_total += 1
        self.requests_failed += 1
        payload = bp.error_envelope(exc.code, exc.message)
        socket.write(QByteArray(bp.json_response(exc.status, payload)))
        try:
            socket.flush()
        except Exception:
            pass
        socket.disconnectFromHost()

    # ------------------------------------------------------------------ telemetry
    def telemetry(self) -> Dict[str, Any]:
        connected = (self.last_agent_seen is not None
                     and (time.time() - self.last_agent_seen) < 300)
        return {
            "project_open": bool(self.operations._project().fileName()),
            "project_path": self.operations._project().fileName() or None,
            "maps": [child.name() for child in self.operations._project().layerTreeRoot().children()
                     if hasattr(child, "findLayers")],
            "layouts": [layout.name() for layout in self.operations._project().layoutManager().layouts()],
            "active_view": None,
            "requests_total": self.requests_total,
            "requests_failed": self.requests_failed,
            "recent_logs": list(self._records),
            "agent_connected": connected,
            "agent_name": self.agent_name,
            "last_agent_seen": self.last_agent_seen,
            "current_activity": self.current_activity,
        }

    def _emit(self, message: str) -> None:
        try:
            self.log_message.emit(message)
        except Exception:
            pass
