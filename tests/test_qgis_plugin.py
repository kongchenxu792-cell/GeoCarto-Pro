"""Offline tests for the GeoCarto QGIS plugin (protocol, routing, packaging, optional PyQGIS)."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "geocarto_qgis"
sys.path.insert(0, str(PLUGIN))

import bridge_protocol as bp  # noqa: E402
import build_qgis_zip  # noqa: E402

try:
    from qgis.core import QgsApplication, QgsProject, QgsVectorLayer, QgsFeature, QgsGeometry, QgsPointXY
    HAVE_QGIS = True
except Exception:  # pragma: no cover - CI without QGIS
    HAVE_QGIS = False


class ProtocolTests(unittest.TestCase):
    def test_seventeen_endpoints_and_original_paths(self):
        self.assertEqual(len(bp.ALL_ENDPOINTS), 17)
        self.assertEqual(set(bp.GET_ENDPOINTS), {"/health", "/status"})
        self.assertEqual(len(bp.POST_ENDPOINTS), 15)
        for path in ("/project/ensure", "/map/create", "/map/add_layer", "/layer/style",
                     "/layout/create", "/layout/assemble_academic", "/layout/assemble_multipanel",
                     "/layout/add_picture", "/layout/inspect", "/layout/tweak_element",
                     "/layout/batch_tweak", "/layout/export", "/layout/save_template",
                     "/arcpy/run", "/project/save"):
            self.assertIn(path, bp.POST_ENDPOINTS)

    def test_content_length_parser(self):
        body = json.dumps({"name": "Demo", "basemap": "world_hillshade_light"}).encode()
        raw = (b"POST /map/create HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               b"Content-Type: application/json\r\nContent-Length: " + str(len(body)).encode()
               + b"\r\n\r\n" + body)
        parser = bp.HttpRequestParser()
        with self.assertRaises(bp.IncompleteRequest):
            parser.feed(raw[:30])
            parser.next_request()
        parser.feed(raw[30:])
        request = parser.next_request()
        self.assertEqual((request.method, request.path), ("POST", "/map/create"))
        self.assertEqual(request.json_object()["basemap"], "world_hillshade_light")

    def test_chunked_and_utf8(self):
        payload = json.dumps({"title": "云南省地形"}, ensure_ascii=False).encode("utf-8")
        chunks = b""
        for index in range(0, len(payload), 5):
            part = payload[index:index + 5]
            chunks += ("%x\r\n" % len(part)).encode() + part + b"\r\n"
        chunks += b"0\r\n\r\n"
        raw = (b"POST /layout/create HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" + chunks)
        parser = bp.HttpRequestParser()
        parser.feed(raw)
        request = parser.next_request()
        self.assertEqual(request.json_object()["title"], "云南省地形")

    def test_body_limit_and_bad_headers(self):
        raw = (b"POST /map/create HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % (bp.MAX_BODY_BYTES + 1))
        with self.assertRaises(bp.ProtocolError) as caught:
            parser = bp.HttpRequestParser()
            parser.feed(raw)
            parser.next_request()
        self.assertEqual((caught.exception.status, caught.exception.code), (413, "PAYLOAD_TOO_LARGE"))
        with self.assertRaises(bp.ProtocolError):
            parser = bp.HttpRequestParser()
            parser.feed(b"BADREQUEST\r\n\r\n")
            parser.next_request()

    def test_token_constant_time_and_envelope(self):
        self.assertTrue(bp.token_matches(None, None))
        self.assertTrue(bp.token_matches("secret", "secret"))
        self.assertFalse(bp.token_matches("wrong", "secret"))
        envelope = bp.envelope({"x": 1}, 12.345)
        self.assertEqual(set(envelope), {"ok", "api_version", "data", "error", "elapsed_ms"})
        self.assertTrue(envelope["ok"])
        self.assertIsNone(envelope["error"])
        self.assertEqual(bp.error_envelope("X", "bad")["error"]["code"], "X")

    def test_pro_qgis_y_axis_roundtrip(self):
        rect = [20.0, 30.0, 100.0, 40.0]
        qgis = bp.pro_rect_to_qgis(rect, 297.0)
        self.assertEqual(qgis, [20.0, 227.0, 100.0, 40.0])
        self.assertEqual(bp.qgis_rect_to_pro(qgis, 297.0), rect)
        with self.assertRaises(ValueError):
            bp.pro_rect_to_qgis([0, 0, 1], 297.0)

    def test_validation_smart_defaults_and_edits(self):
        self.assertEqual(bp.validate_request("/map/create", {"name": "M"})["basemap"], "none")
        with self.assertRaises(bp.ProtocolError):
            bp.validate_request("/map/create", {"name": "M", "basemap": "osm"})
        style = bp.validate_style({"style_kind": "raster_stretch",
                                   "colors": [[0, 0, 0], [255, 255, 255]],
                                   "legend_heading": "高程 (m)"})
        self.assertEqual(style["legend_heading"], "高程 (m)")
        with self.assertRaises(bp.ProtocolError):
            bp.validate_style({"style_kind": "point_symbol", "marker_style": "hexagon"})
        edit = bp.validate_layout_edit({"font_size_pt": 12.0, "bold": True})
        self.assertEqual(edit["font_size_pt"], 12.0)
        batch = bp.validate_batch_edits({"layout_name": "L", "edits": [
            {"match_kind": "text", "match_suffix": "_heading", "font_size_pt": 12.0}]})
        self.assertEqual(batch["edits"][0]["match_suffix"], "_heading")
        for bad in ({"layout_name": "L", "edits": []},
                    {"layout_name": "L", "edits": [{"font_size_pt": 9}]},
                    {"layout_name": "L", "edits": [{"match_kind": "text",
                                                    "element_name": "x", "font_size_pt": 9}]}):
            with self.assertRaises(bp.ProtocolError):
                bp.validate_batch_edits(bad)

    def test_validate_http_request_auth_and_methods(self):
        request = bp.HttpRequest("GET", "/health", "HTTP/1.1", {}, b"")
        with self.assertRaises(bp.ProtocolError) as caught:
            bp.validate_http_request(request, "secret")
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "AUTH_FAILED"))
        request.headers[bp.TOKEN_HEADER.lower()] = "secret"
        self.assertEqual(bp.validate_http_request(request, "secret"), {})
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "AUTH_FAILED"))
        with self.assertRaises(bp.ProtocolError):
            bp.validate_http_request(bp.HttpRequest("PUT", "/health", "HTTP/1.1", {}, b""), None)


class StaticPluginTests(unittest.TestCase):
    def read(self, name):
        return (PLUGIN / name).read_text(encoding="utf-8")

    def test_metadata_and_required_files(self):
        meta = build_qgis_zip.metadata()
        self.assertEqual(meta["name"], "GeoCarto HTTP Bridge")
        self.assertEqual(meta["supportsQt6"], "True")
        self.assertEqual(meta["qgisMinimumVersion"], "3.28")
        self.assertEqual(meta["version"], "0.8.0")
        self.assertEqual(meta["author"], "kongchenxu792-cell")
        for name in build_qgis_zip.REQUIRED:
            self.assertTrue((PLUGIN / name).is_file(), name)

    def test_qt_compat_never_imports_pyqt_directly(self):
        for path in PLUGIN.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"^\s*(from|import)\s+PyQt[56]\b", path.name)
        compat = self.read("qt_compat.py")
        self.assertIn("from qgis.PyQt import", compat)
        for token in ("align_left", "align_center", "align_right", "local_host", "show_dialog"):
            self.assertIn("def %s" % token, compat)

    def test_server_is_main_thread_tcp(self):
        server = self.read("http_server.py")
        self.assertIn("QTcpServer", server)
        self.assertIn("newConnection", server)
        self.assertIn("local_host()", server)
        self.assertNotIn("QThread", server)
        self.assertNotIn("threading", server)
        self.assertIn("requests_total", server)
        self.assertIn("recent_logs", server)
        self.assertIn("current_activity", server)

    def test_operations_cover_all_endpoints_without_exec(self):
        operations = self.read("qgis_operations.py")
        for path in bp.ALL_ENDPOINTS:
            self.assertIn('"%s"' % path, operations, path)
        self.assertNotRegex(operations, r"(?<!\.)\bexec\s*\(")
        for token in ("QgsPrintLayout", "QgsLayoutItemLegend", "QgsLayoutItemScaleBar",
                      "QgsLayoutItemMapGrid", "QgsLayoutExporter", "QgsPalLayerSettings",
                      "QgsLayerTreeGroup"):
            self.assertIn(token, operations, token)

    def test_live_render_hotfixes(self):
        operations = self.read("qgis_operations.py")
        for token in ("setCrs(layers[0].crs())", "removeMapLayer(existing.id())",
                      "def _legend_picture", "include_legend", "double_neatline",
                      "image.save(path, \"PNG\")", "displayBandName = False",
                      "self._layer_styles[layer.id()]", "_pt_to_mm(",
                      "_resolve_font_family(", "openLayoutDesigner("):
            self.assertIn(token, operations, token)
        for forbidden in ("四川省界", "川西高山峡谷核心区", "5 300"):
            self.assertNotIn(forbidden, operations, "showcase string must not be hardcoded")

    def test_zip_build_and_static_audit(self):
        problems = build_qgis_zip.audit()
        self.assertEqual(problems, [])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "geocarto_qgis.zip"
            path = build_qgis_zip.build(output)
            self.assertTrue(path.is_file())
            self.assertEqual(build_qgis_zip.verify_zip(path), [])
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
            self.assertTrue(all(name.startswith("geocarto_qgis/") for name in names))
            self.assertIn("geocarto_qgis/metadata.txt", names)
            self.assertIn("geocarto_qgis/bridge_protocol.py", names)


@unittest.skipUnless(HAVE_QGIS, "QGIS Python bindings are not available")
class PyQgisSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QgsApplication([], False)
        cls.app.initQgis()
        cls.project = QgsProject.instance()
        cls.project.clear()
        from geocarto_qgis.qgis_operations import QgisOperations
        cls.ops = QgisOperations(None)

    @classmethod
    def tearDownClass(cls):
        cls.project.clear()
        cls.app.exitQgis()

    def test_health_create_style_layout_export(self):
        health = self.ops.health({})
        self.assertEqual(health["host"], "qgis")
        self.assertTrue(health["qgis_version"])
        created = self.ops.create_map({"name": "Smoke", "basemap": "none"})
        self.assertTrue(created["created"])
        # Build a small GeoJSON in a temporary directory
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "points.geojson"
        layer = QgsVectorLayer("Point?crs=EPSG:4326&field=name:string", "points", "memory")
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(100.2, 26.8)))
        feature["name"] = "Smoke"
        layer.dataProvider().addFeature(feature)
        from qgis.core import QgsVectorFileWriter
        QgsVectorFileWriter.writeAsVectorFormat(layer, str(path), "UTF-8", layer.crs(), "GeoJSON")
        added = self.ops.add_layer({"map_name": "Smoke", "data_path": str(path),
                                    "layer_name": "SmokePoints", "position": "top"})
        self.assertEqual(added["layer"], "SmokePoints")
        styled = self.ops.style_layer({"map_name": "Smoke", "layer_name": "SmokePoints",
                                       "style_kind": "point_symbol", "marker_style": "star",
                                       "fill_rgb": [190, 35, 45], "size_pt": 10})
        self.assertTrue(styled["styled"])
        self.ops.create_layout({"name": "SmokeLayout", "width_mm": 420, "height_mm": 297})
        assembled = self.ops.assemble_academic({
            "layout_name": "SmokeLayout", "map_name": "Smoke", "title": "Smoke test",
            "frame_rect": [20, 30, 250, 220],
            "placements": {"legend": {"rect": [280, 150, 100, 90]},
                           "scalebar": {"rect": [20, 15, 60, 10]},
                           "north_arrow": {"rect": [250, 230, 12, 18]}},
        })
        self.assertTrue(assembled["assembled"])
        inspected = self.ops.inspect({"layout_name": "SmokeLayout"})
        self.assertGreater(inspected["element_count"], 0)
        self.assertTrue(any(item["kind"] == "text" for item in inspected["elements"]))
        output = Path(tmp.name) / "smoke.png"
        exported = self.ops.export_layout({"layout_name": "SmokeLayout",
                                           "output_path": str(output), "dpi": 120})
        self.assertTrue(exported["exported"])
        self.assertGreater(output.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
