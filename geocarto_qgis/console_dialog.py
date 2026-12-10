"""Small non-modal QGIS monitoring dialog for the bridge."""

from __future__ import annotations

import json

from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtGui import QFont

from .qt_compat import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QPlainTextEdit,
    QCheckBox, open_url, align_left, align_center,
)


class BridgeConsoleDialog(QDialog):
    def __init__(self, server, parent=None):
        super().__init__(parent)
        self.server = server
        self.setWindowTitle("GeoCarto QGIS 桥接")
        self.resize(620, 440)
        self.setModal(False)
        self._build_ui()
        self.server.log_message.connect(self._append_log)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh)
        self._timer.start()
        self._refresh()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        title = QLabel("GeoCarto-Pro × QGIS 活 UI 桥接")
        font = QFont()
        font.setPointSizeF(13.0)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        self.status_label = QLabel("正在启动…")
        self.port_label = QLabel("")
        layout.addWidget(self.status_label)
        layout.addWidget(self.port_label)

        buttons = QHBoxLayout()
        self.start_button = QPushButton("启动服务")
        self.stop_button = QPushButton("停止服务")
        self.copy_button = QPushButton("复制 MCP 配置")
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        buttons.addWidget(self.copy_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        layout.addWidget(self.log, 1)

        footer = QHBoxLayout()
        credit = QLabel('作者 <b>kongchenxu792-cell</b> · '
                        '<a href="https://github.com/kongchenxu792-cell/GeoCarto-Pro">GitHub Star ⭐</a>')
        credit.setOpenExternalLinks(True)
        credit.setAlignment(align_left())
        footer.addWidget(credit)
        footer.addStretch(1)
        version = QLabel("v0.8.1 · QGIS 3.28–4.4+ · Qt5/Qt6")
        version.setAlignment(align_center())
        footer.addWidget(version)
        layout.addLayout(footer)

        self.start_button.clicked.connect(self._start)
        self.stop_button.clicked.connect(self._stop)
        self.copy_button.clicked.connect(self._copy_config)

    def _refresh(self):
        running = self.server.running
        self.status_label.setText("状态：%s" % ("运行中" if running else "已停止"))
        self.port_label.setText("地址：http://127.0.0.1:%d · 17 个端点" % self.server.port)
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(running)

    def _start(self):
        self.server.start()
        self._refresh()

    def _stop(self):
        self.server.stop()
        self._refresh()

    def _copy_config(self):
        from qgis.PyQt.QtWidgets import QApplication
        config = {
            "mcpServers": {
                "geocarto-pro": {
                    "command": "python",
                    "args": ["-m", "geocarto_pro.mcp_server"],
                    "env": {"GEOCARTO_BRIDGE_PORT": str(self.server.port)},
                }
            }
        }
        QApplication.clipboard().setText(json.dumps(config, ensure_ascii=False, indent=2))
        self._append_log("已复制 MCP 配置到剪贴板")

    def _append_log(self, message: str):
        self.log.appendPlainText(message)
