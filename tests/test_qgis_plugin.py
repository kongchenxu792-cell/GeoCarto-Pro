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

    def test_no_graphics_scene_iteration_apis(self):
        """QGIS 4.4 / PyQt6 crashes with 0xc0000005 when these scene iterators are materialised."""
        operations = self.read("qgis_operations.py")
        self.assertNotIn("layout.items(", operations)
        self.assertNotIn("in item.grids(", operations)
        self.assertIn("itemById(", operations)
        self.assertIn("_layout_item_ids", operations)
        self.assertIn("grids.grid(index)", operations)

    def test_qt_enum_compatibility_helpers(self):
        compat = self.read("qt_compat.py")
        for token in ("def enum_member", "def image_format_argb32",
                      "def painter_antialiasing"):
            self.assertIn(token, compat)
        operations = self.read("qgis_operations.py")
        self.assertNotIn('getattr(QImage, "Format_ARGB32"', operations)
        self.assertNotIn("QImage.Format_ARGB32", operations)
        self.assertNotIn("QPainter.Antialiasing", operations)
        self.assertIn("image_format_argb32()", operations)
        self.assertIn("painter_antialiasing()", operations)
        self.assertIn("(Qgis, QgsUnitTypes)", operations)
        self.assertIn("(Qgis, QgsLayoutItemMapGrid)", operations)
        self.assertIn("(Qgis, QgsLegendStyle)", operations)

    def test_unique_renderer_uses_public_constructors(self):
        operations = self.read("qgis_operations.py")
        self.assertIn("QgsRendererCategory(", operations)
        self.assertIn("QgsPalettedRasterRenderer.Class(", operations)
        self.assertIn("QgsRendererRange(", operations)
        for wrong in ("QgsCategorizedSymbolRenderer.Category(",
                      "QgsPalettedRasterRenderer.ColorClass(",
                      "QgsGraduatedSymbolRenderer.Range("):
            self.assertNotIn(wrong, operations)

    def test_north_arrow_assets_are_transparent_pngs(self):
        operations = self.read("qgis_operations.py")
        self.assertNotIn("north_arrow.svg", operations)
        self.assertNotIn("compass_rose.svg", operations)
        self.assertIn("north_arrow.png", operations)
        self.assertIn("compass_rose.png", operations)
        for name in ("north_arrow.png", "compass_rose.png"):
            path = PLUGIN / "assets" / name
            self.assertTrue(path.is_file(), name)
            data = path.read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", name)
            width = int.from_bytes(data[16:20], "big")
            height = int.from_bytes(data[20:24], "big")
            self.assertGreaterEqual(min(width, height), 512, name)
            self.assertGreater(len(data), 10_000, name)
            self.assertIn(data[25], (4, 6), "%s must keep an alpha channel" % name)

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
            self.assertIn("geocarto_qgis/assets/north_arrow.png", names)
            self.assertIn("geocarto_qgis/assets/compass_rose.png", names)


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

    def setUp(self):
        self.project.clear()
        self.ops._layout_item_ids.clear()

    def _polygon_geojson(self, directory, name="regions.geojson"):
        payload = {
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "properties": {"kind": "forest"},
                 "geometry": {"type": "Polygon", "coordinates": [[
                     [100.0, 20.0], [102.0, 20.0], [102.0, 22.0], [100.0, 22.0], [100.0, 20.0]]]}},
                {"type": "Feature", "properties": {"kind": "water"},
                 "geometry": {"type": "Polygon", "coordinates": [[
                     [103.0, 20.0], [105.0, 20.0], [105.0, 22.0], [103.0, 22.0], [103.0, 20.0]]]}},
            ],
        }
        path = Path(directory) / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _add_polygon_layer(self, map_name="UniqueMap", layer_name="regions"):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = self._polygon_geojson(tmp.name)
        self.ops.create_map({"name": map_name, "basemap": "none"})
        self.ops.add_layer({"map_name": map_name, "data_path": str(path),
                            "layer_name": layer_name, "position": "top"})
        for node in self.ops._group(map_name).findLayers():
            if node.layer() is not None and node.layer().name() == layer_name:
                return node.layer()
        self.fail("polygon layer was not added")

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

    def test_enum_member_supports_owner_and_member_aliases(self):
        from geocarto_qgis.qt_compat import enum_member

        class NewOwner:
            class MapGridStyle:
                FrameAndAnnotationsOnly = 1

        class LegacyOwner:
            class DisplayMode:
                FrameAnnotationsOnly = 2

        self.assertEqual(
            enum_member((NewOwner, LegacyOwner), ("MapGridStyle", "DisplayMode"),
                        ("FrameAnnotationsOnly", "FrameAndAnnotationsOnly")), 1)
        self.assertEqual(
            enum_member(LegacyOwner, "DisplayMode", "FrameAnnotationsOnly"), 2)

        class UnitOwner:
            class RenderUnit:
                Millimeters = 3
                RenderMillimeters = 4

        self.assertEqual(enum_member((UnitOwner,), "RenderUnit",
                                     ("RenderMillimeters", "Millimeters")), 4)
        with self.assertRaises(AttributeError):
            enum_member(LegacyOwner, "Missing", "X")
        self.assertIsNone(enum_member(LegacyOwner, "Missing", "X", default=None))

    def test_polygon_unique_renderer(self):
        from qgis.core import QgsCategorizedSymbolRenderer
        self._add_polygon_layer("PolygonUniqueMap", "regions")
        styled = self.ops.style_layer({
            "map_name": "PolygonUniqueMap", "layer_name": "regions",
            "style_kind": "polygon_unique", "field": "kind",
            "unique_values": [["forest", "森林", [0, 97, 71]],
                              ["water", "水域", [50, 120, 200]]],
        })
        self.assertTrue(styled["styled"])
        layer = next(node.layer() for node in self.ops._group("PolygonUniqueMap").findLayers()
                     if node.layer() is not None and node.layer().name() == "regions")
        renderer = layer.renderer()
        self.assertIsInstance(renderer, QgsCategorizedSymbolRenderer)
        categories = renderer.categories()
        self.assertEqual([category.value() for category in categories], ["forest", "water"])
        self.assertEqual([category.label() for category in categories], ["森林", "水域"])
        self.assertTrue(all(category.symbol() is not None for category in categories))

    def test_raster_unique_renderer(self):
        from qgis.core import QgsPalettedRasterRenderer
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        asc = Path(tmp.name) / "classes.asc"
        asc.write_text("ncols 3\nnrows 2\nxllcorner 100\nyllcorner 20\ncellsize 1\n"
                       "NODATA_value -9999\n1 2 3\n1 2 3\n", encoding="ascii")
        self.ops.create_map({"name": "RasterUniqueMap", "basemap": "none"})
        self.ops.add_layer({"map_name": "RasterUniqueMap", "data_path": str(asc),
                            "layer_name": "classes", "position": "top"})
        styled = self.ops.style_layer({
            "map_name": "RasterUniqueMap", "layer_name": "classes",
            "style_kind": "raster_unique",
            "unique_values": [[1, "森林", [0, 97, 71]],
                              [2, "草地", [124, 168, 138]]],
        })
        self.assertTrue(styled["styled"])
        layer = next(node.layer() for node in self.ops._group("RasterUniqueMap").findLayers()
                     if node.layer() is not None and node.layer().name() == "classes")
        renderer = layer.renderer()
        self.assertIsInstance(renderer, QgsPalettedRasterRenderer)
        classes = renderer.classes()
        self.assertEqual(len(classes), 2)
        self.assertEqual(classes[0].value, 1.0)
        self.assertEqual(classes[0].label, "森林")
        self.assertEqual(classes[0].color.name(), "#006147")
        self.assertEqual(classes[1].label, "草地")

    def test_north_arrow_uses_png_and_registry_inspect(self):
        from qgis.core import QgsLayoutItemPicture
        self._add_polygon_layer("ArrowMap", "regions")
        self.ops.create_layout({"name": "ArrowLayout", "width_mm": 400, "height_mm": 300})
        assembled = self.ops.assemble_academic({
            "layout_name": "ArrowLayout", "map_name": "ArrowMap", "title": "Arrow",
            "frame_rect": [20, 30, 240, 200],
            "placements": {"north_arrow": {"rect": [280, 220, 16, 22]}},
        })
        self.assertTrue(assembled["assembled"])
        layout = self.project.layoutManager().layoutByName("ArrowLayout")
        picture = layout.itemById("north_arrow")
        self.assertIsInstance(picture, QgsLayoutItemPicture)
        self.assertTrue(picture.picturePath().endswith("north_arrow.png"))
        self.assertTrue(Path(picture.picturePath()).is_file())
        self.ops.tweak_element({"layout_name": "ArrowLayout", "element_name": "north_arrow",
                                "edit": {"north_arrow_style": "compass_rose"}})
        self.assertTrue(picture.picturePath().endswith("compass_rose.png"))
        inspected = self.ops.inspect({"layout_name": "ArrowLayout"})
        names = [element["name"] for element in inspected["elements"]]
        self.assertEqual(names.count("map_frame"), 1)
        self.assertIn("north_arrow", names)

    def test_graticule_tweak_uses_safe_grid_indexing(self):
        self._add_polygon_layer("GridMap", "regions")
        self.ops.create_layout({"name": "GridLayout", "width_mm": 400, "height_mm": 300})
        self.ops.assemble_academic({"layout_name": "GridLayout", "map_name": "GridMap",
                                    "title": "Grid", "frame_rect": [20, 30, 240, 200]})
        layout = self.project.layoutManager().layoutByName("GridLayout")
        map_item = layout.itemById("map_frame")
        self.assertGreater(map_item.grids().size(), 0)
        self.ops.tweak_element({"layout_name": "GridLayout", "element_name": "map_frame",
                                "edit": {"graticule_interval": 2.5,
                                         "graticule_visible": False}})
        grid = map_item.grids().grid(0)
        self.assertIsNotNone(grid)
        self.assertFalse(grid.enabled())

    def test_projected_project_crs_is_not_overwritten(self):
        from qgis.core import QgsCoordinateReferenceSystem
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        self._add_polygon_layer("CrsMap", "regions")
        self.assertEqual(self.project.crs().authid(), "EPSG:3857")

    def test_metric_extent_with_geographic_crs_warns(self):
        from qgis.core import QgsCoordinateReferenceSystem
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self._add_polygon_layer("WarnMap", "regions")
        self.ops.create_layout({"name": "WarnLayout", "width_mm": 400, "height_mm": 300})
        assembled = self.ops.assemble_academic({
            "layout_name": "WarnLayout", "map_name": "WarnMap", "title": "Warn",
            "frame_rect": [20, 30, 240, 200],
            "data_extent": [500000.0, 2500000.0, 900000.0, 3000000.0],
        })
        self.assertTrue(assembled["warnings"])
        self.assertIn("projected", assembled["warnings"][0])

    def test_clear_existing_unregisters_removed_items(self):
        self._add_polygon_layer("ClearMap", "regions")
        self.ops.create_layout({"name": "ClearLayout", "width_mm": 400, "height_mm": 300})
        first = self.ops.assemble_academic({"layout_name": "ClearLayout", "map_name": "ClearMap",
                                            "title": "First", "frame_rect": [20, 30, 240, 200]})
        self.assertEqual(first["cleared_elements"], 0)
        second = self.ops.assemble_academic({"layout_name": "ClearLayout", "map_name": "ClearMap",
                                             "title": "Second", "frame_rect": [20, 30, 240, 200]})
        self.assertGreater(second["cleared_elements"], 0)
        self.assertEqual(second["elements_created"].count("map_frame"), 1)
        layout = self.project.layoutManager().layoutByName("ClearLayout")
        self.assertIsNotNone(layout.itemById("title"))

    def test_external_layout_standard_ids_are_probed_without_scene_iteration(self):
        from qgis.core import QgsLayoutItemLabel, QgsPrintLayout
        layout = QgsPrintLayout(self.project)
        layout.initializeDefaults()
        layout.setName("ExternalLayout")
        label = QgsLayoutItemLabel(layout)
        label.setId("title")
        label.setText("External")
        layout.addLayoutItem(label)
        self.project.layoutManager().addLayout(layout)
        self.ops._layout_item_ids.clear()
        inspected = self.ops.inspect({"layout_name": "ExternalLayout"})
        self.assertIn("title", [element["name"] for element in inspected["elements"]])

    def test_multipanel_metric_extent_with_geographic_crs_warns(self):
        from qgis.core import QgsCoordinateReferenceSystem
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self._add_polygon_layer("PanelMap", "regions")
        self.ops.create_layout({"name": "PanelLayout", "width_mm": 400, "height_mm": 300})
        assembled = self.ops.assemble_multipanel({
            "layout_name": "PanelLayout",
            "panels": [{"name": "panel_a", "map_name": "PanelMap",
                        "rect": [20, 30, 160, 120],
                        "data_extent": [500000.0, 2500000.0, 900000.0, 3000000.0]}],
        })
        self.assertTrue(assembled["warnings"])
        self.assertIn("projected", assembled["warnings"][0])

    def test_pyqt6_scoped_prefixed_enums_resolve_without_flat_fallback(self):
        from geocarto_qgis.qt_compat import enum_member

        class _StrictPyQt6Image:
            class Format:
                Format_ARGB32 = object()

        class _StrictPyQt6Painter:
            class CompositionMode:
                CompositionMode_Multiply = object()

        self.assertIs(
            enum_member(_StrictPyQt6Image, "Format", ("Format_ARGB32", "ARGB32")),
            _StrictPyQt6Image.Format.Format_ARGB32,
        )
        self.assertIs(
            enum_member(_StrictPyQt6Image, "Format", "ARGB32"),
            _StrictPyQt6Image.Format.Format_ARGB32,
        )
        self.assertIs(
            enum_member(_StrictPyQt6Painter, "CompositionMode", "Multiply"),
            _StrictPyQt6Painter.CompositionMode.CompositionMode_Multiply,
        )


if __name__ == "__main__":
    unittest.main()
