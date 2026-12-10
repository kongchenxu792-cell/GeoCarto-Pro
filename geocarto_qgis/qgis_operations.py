"""PyQGIS implementation of the 17 GeoCarto HTTP endpoints.

All public methods run on the QGIS main thread because the bridge is a QTcpServer owned by the
plugin's QObject.  No worker thread touches QgsProject, QgsLayout or the canvas.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCategorizedSymbolRenderer,
    QgsColorRampShader,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFillSymbol,
    QgsGraduatedSymbolRenderer,
    QgsLayerTreeGroup,
    QgsMapLayer,
    QgsLayoutExporter,
    QgsLayoutItemLabel,
    QgsLayoutItemLegend,
    QgsLayoutItemMap,
    QgsLayoutItemMapGrid,
    QgsLayoutItemPicture,
    QgsLayoutItemScaleBar,
    QgsLayoutItemShape,
    QgsLayoutMeasurement,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsLegendRenderer,
    QgsLegendStyle,
    QgsLinePatternFillSymbolLayer,
    QgsLineSymbol,
    QgsMarkerSymbol,
    QgsPalLayerSettings,
    QgsPrintLayout,
    QgsProject,
    QgsProperty,
    QgsRasterBandStats,
    QgsRasterLayer,
    QgsRasterShader,
    QgsRectangle,
    QgsRendererCategory,
    QgsRendererRange,
    QgsSingleBandPseudoColorRenderer,
    QgsSingleSymbolRenderer,
    QgsSymbol,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsUnitTypes,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
    QgsPalettedRasterRenderer,
)
from qgis.PyQt.QtCore import QPointF, QRectF, QSizeF, Qt
from qgis.PyQt.QtGui import QColor, QFont, QFontDatabase, QImage, QPainter, QPen, QLinearGradient, QPolygonF

from . import bridge_protocol as bp
from .qt_compat import enum_member, image_format_argb32, painter_antialiasing

PLUGIN_DIR = Path(__file__).resolve().parent
ASSET_DIR = PLUGIN_DIR / "assets"
PT_TO_MM = 25.4 / 72.0
_FONT_FAMILIES_CACHE: Optional[set] = None

# Layout element ids that a GeoCarto layout (or a legacy layout created by an earlier plugin
# version) may contain.  They are probed with layout.itemById() so external layouts can be
# inspected without ever materialising the crash-prone QGraphicsScene items() iterator.
STANDARD_LAYOUT_ELEMENT_IDS = (
    "title", "subtitle", "map_frame", "legend", "legend_background", "scalebar",
    "north_arrow", "locator_frame", "locator_title", "source_note", "crs_note",
    "neatline_outer", "neatline_inner", "picture", "panel",
)


def _layout_unit():
    return enum_member((Qgis, QgsUnitTypes), "LayoutUnit",
                       ("LayoutMillimeters", "Millimeters"))


def _render_unit():
    return enum_member((Qgis, QgsUnitTypes), "RenderUnit",
                       ("RenderMillimeters", "Millimeters"))


def _distance_unit(unit: Optional[str]):
    kilometers = str(unit or "kilometers").lower() == "kilometers"
    return enum_member((Qgis, QgsUnitTypes), "DistanceUnit",
                       ("DistanceKilometers", "Kilometers") if kilometers
                       else ("DistanceMeters", "Meters"))


def _pt_to_mm(points: float, minimum_mm: float = 0.15) -> float:
    """Convert typographic points (pt) to QGIS RenderMillimeters (mm)."""
    return max(float(minimum_mm), float(points) * PT_TO_MM)


def _resolve_font_family(preferred: Optional[str]) -> str:
    """Resolve a requested font name to a family actually installed on this OS (avoids QGIS yellow warnings)."""
    global _FONT_FAMILIES_CACHE
    requested = (preferred or "Microsoft YaHei").strip()
    try:
        if _FONT_FAMILIES_CACHE is None:
            families_fn = getattr(QFontDatabase, "families", None)
            if callable(families_fn):
                try:
                    _FONT_FAMILIES_CACHE = set(families_fn())
                except TypeError:
                    _FONT_FAMILIES_CACHE = set(QFontDatabase().families())
            else:
                _FONT_FAMILIES_CACHE = set(QFontDatabase().families())
        installed = _FONT_FAMILIES_CACHE
    except Exception:
        return requested
    if requested in installed:
        return requested
    fallbacks = {
        "SimHei": ["Microsoft YaHei", "黑体", "Noto Sans CJK SC", "PingFang SC", "SimSun", "宋体"],
        "SimSun": ["宋体", "Microsoft YaHei", "Noto Serif CJK SC", "Songti SC", "Arial"],
        "Microsoft YaHei": ["微软雅黑", "SimSun", "宋体", "Noto Sans CJK SC", "PingFang SC", "Arial"],
        "Times New Roman": ["Liberation Serif", "DejaVu Serif", "Georgia", "Serif"],
    }
    for candidate in fallbacks.get(requested, ["Microsoft YaHei", "Arial"]):
        if candidate in installed:
            return candidate
    return requested


def _qcolor(rgb: Optional[Sequence[int]], fallback=(30, 30, 30), alpha: int = 255) -> QColor:
    values = list(rgb) if rgb is not None else list(fallback)
    color = QColor(int(values[0]), int(values[1]), int(values[2]), int(alpha))
    return color


def _color_text(rgb: Sequence[int]) -> str:
    return "%d,%d,%d" % (int(rgb[0]), int(rgb[1]), int(rgb[2]))


def _mm(value: float) -> QgsLayoutMeasurement:
    return QgsLayoutMeasurement(float(value), _layout_unit())


def _point(x: float, y: float) -> QgsLayoutPoint:
    return QgsLayoutPoint(float(x), float(y), _layout_unit())


def _size(width: float, height: float) -> QgsLayoutSize:
    return QgsLayoutSize(float(width), float(height), _layout_unit())


def _layout_rect(item) -> List[float]:
    rect = item.rect()
    return [float(rect.x()), float(rect.y()), float(rect.width()), float(rect.height())]


def _set_layout_rect(item, rect: Sequence[float]) -> None:
    item.attemptMove(_point(rect[0], rect[1]))
    item.attemptResize(_size(rect[2], rect[3]))


def _blend_enum(name: Optional[str]):
    if not name:
        return None
    names = {"normal": "SourceOver", "multiply": "Multiply", "screen": "Screen",
             "overlay": "Overlay", "darken": "Darken", "lighten": "Lighten"}
    member = names.get(name)
    if member is None:
        return None
    return enum_member(QPainter, "CompositionMode", member, default=None)


class QgisOperations:
    """One instance per plugin; deliberately stateless apart from the optional iface."""

    def __init__(self, iface=None):
        self.iface = iface
        self._layer_styles: Dict[str, Dict[str, Any]] = {}
        # layout name -> ordered element ids.  Qt6/SIP 6 crashes (0xc0000005) when a
        # QGraphicsScene-backed QgsPrintLayout.items() iterator is materialised, so every
        # enumeration below goes through this registry plus layout.itemById().
        self._layout_item_ids: Dict[str, List[str]] = {}

    # ------------------------------------------------------------------ helpers
    def _project(self) -> QgsProject:
        return QgsProject.instance()

    def _group(self, name: str) -> QgsLayerTreeGroup:
        root = self._project().layerTreeRoot()
        node = root.findGroup(name)
        if node is None:
            raise bp.ProtocolError(404, "MAP_NOT_FOUND", "Map group '%s' does not exist" % name)
        return node

    def _layout(self, name: str) -> QgsPrintLayout:
        manager = self._project().layoutManager()
        layout = manager.layoutByName(name)
        if layout is None:
            raise bp.ProtocolError(404, "LAYOUT_NOT_FOUND", "Layout '%s' does not exist" % name)
        return layout

    def _group_layers(self, group: QgsLayerTreeGroup) -> List:
        layers = []
        for node in group.findLayers():
            layer = node.layer()
            if layer is not None:
                layers.append(layer)
        return layers

    # ------------------------------------------------------------------ GET
    def health(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        from qgis.core import Qgis
        project = self._project()
        return {
            "status": "ok",
            "api_version": bp.API_VERSION,
            "host": bp.HOST_KIND,
            "pro_version": "QGIS %s" % Qgis.QGIS_VERSION,
            "qgis_version": Qgis.QGIS_VERSION,
            "addin_version": bp.ADDIN_VERSION,
            "project_open": bool(project.fileName()),
        }

    def status(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project()
        root = project.layerTreeRoot()
        maps = [child.name() for child in root.children() if isinstance(child, QgsLayerTreeGroup)]
        layouts = [layout.name() for layout in project.layoutManager().layouts()]
        return {
            "project_open": bool(project.fileName()),
            "project_path": project.fileName() or None,
            "maps": maps,
            "layouts": layouts,
            "active_view": "layout" if self.iface is not None and hasattr(self.iface, "activeLayout") else "map",
        }

    # ------------------------------------------------------------------ project
    def ensure_project(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        path = payload.get("aprx_path")
        create = bool(payload.get("create_if_missing"))
        project = self._project()
        opened = False
        created = False
        if path:
            target = Path(path).expanduser()
            if target.exists():
                opened = bool(project.read(str(target)))
            elif create:
                target.parent.mkdir(parents=True, exist_ok=True)
                project.setFileName(str(target))
                created = bool(project.write())
            else:
                raise bp.ProtocolError(400, "INVALID_REQUEST",
                                       "project does not exist: %s" % target)
        return {"project_open": bool(project.fileName()), "project_path": project.fileName() or None,
                "opened": opened, "created": created, "switched": bool(path)}

    def save_project(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project()
        if not project.fileName():
            raise bp.ProtocolError(400, "NO_OPEN_PROJECT", "No project file is open")
        saved = bool(project.write())
        return {"saved": saved, "project_path": project.fileName()}

    # ------------------------------------------------------------------ map
    def create_map(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        name = payload["name"]
        root = self._project().layerTreeRoot()
        existing = root.findGroup(name)
        if existing is not None:
            root.removeChildNode(existing)
        group = root.addGroup(name)
        warnings = []
        basemap = payload.get("basemap", "none")
        if basemap and basemap != "none":
            layer = self._basemap_layer(basemap)
            if layer is None or not layer.isValid():
                warnings.append("basemap '%s' could not be loaded (offline or blocked service)" % basemap)
            else:
                if layer.id() not in self._project().mapLayers():
                    self._project().addMapLayer(layer, False)
                group.addLayer(layer)
                if basemap == "world_hillshade_light":
                    layer.setOpacity(0.5)
        return {"map": name, "created": True, "clear_default_basemaps": True,
                "basemap": basemap, "basemap_layer": basemap if basemap != "none" else None,
                "warnings": warnings,
                "maps": [child.name() for child in root.children()
                         if isinstance(child, QgsLayerTreeGroup)]}

    def _basemap_layer(self, basemap: str):
        urls = {
            "world_hillshade_light":
                "https://services.arcgisonline.com/ArcGIS/rest/services/Elevation/World_Hillshade/MapServer/tile/{z}/{y}/{x}",
            "light_gray":
                "https://services.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}",
            "world_topo":
                "https://services.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
        }
        template = urls.get(basemap)
        if not template:
            return None
        return QgsRasterLayer("type=xyz&url=%s" % template, basemap, "wms")

    def add_layer(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        group = self._group(payload["map_name"])
        layer = self._load_layer(payload["data_path"], payload.get("layer_name") or "")
        if layer is None or not layer.isValid():
            raise bp.ProtocolError(400, "INVALID_REQUEST",
                                   "data source is not a valid raster/vector: %s" % payload["data_path"])
        for node in list(group.findLayers()):
            existing = node.layer()
            if existing is not None and existing.name() == layer.name():
                group.removeChildNode(node)
                self._project().removeMapLayer(existing.id())
        project = self._project()
        project_crs = project.crs()
        # A layer must never downgrade an already projected project to a geographic CRS
        # (e.g. a WGS84 GeoJSON added to an Albers/CGCS2000 map).  QGIS may update the
        # project CRS when the first layer is added, so capture and restore it around the add.
        protected_crs = project_crs if (project_crs.isValid() and not project_crs.isGeographic()) else None
        if layer.id() not in project.mapLayers():
            project.addMapLayer(layer, False)
        if protected_crs is not None:
            if project.crs() != protected_crs:
                project.setCrs(protected_crs)
        elif not project.crs().isValid() and layer.crs().isValid():
            project.setCrs(layer.crs())
        transparency = float(payload.get("transparency") or 0.0)
        layer.setOpacity(max(0.0, min(1.0, 1.0 - transparency / 100.0)))
        blend = _blend_enum(payload.get("blend_mode"))
        if blend is not None:
            try:
                layer.setBlendMode(blend)
            except Exception:
                pass
        position = payload.get("position", "top")
        if position == "bottom" or len(group.findLayers()) == 0:
            group.addLayer(layer)
        else:
            group.insertLayer(0, layer)
        for node in group.findLayers():
            if node.layer() == layer:
                node.setItemVisibilityChecked(bool(payload.get("visible", True)))
                break
        return {"map": payload["map_name"], "layer": layer.name(),
                "data_path": payload["data_path"], "visible": bool(payload.get("visible", True)),
                "layers": [node.name() for node in group.children()]}

    def _load_layer(self, path: str, name: str):
        path = str(path)
        if path.startswith(("http://", "https://")):
            if "{z}" in path or "type=xyz" in path:
                return QgsRasterLayer("type=xyz&url=%s" % path, name or path, "wms")
            if "MapServer" in path or "ImageServer" in path:
                return QgsRasterLayer("url=%s&type=arcgismapserver" % path, name or path, "wms")
            return QgsRasterLayer(path, name or path, "wms")
        suffix = Path(path).suffix.lower()
        if suffix in (".tif", ".tiff", ".img", ".vrt", ".asc", ".nc"):
            return QgsRasterLayer(path, name or Path(path).stem)
        return QgsVectorLayer(path, name or Path(path).stem, "ogr")

    # ------------------------------------------------------------------ style
    def style_layer(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        group = self._group(payload["map_name"])
        layer = None
        for node in group.findLayers():
            if node.layer() is not None and node.layer().name() == payload["layer_name"]:
                layer = node.layer()
                break
        if layer is None:
            raise bp.ProtocolError(404, "LAYER_NOT_FOUND", "Layer '%s' does not exist" % payload["layer_name"])
        kind = payload["style_kind"]
        heading = payload.get("legend_heading")
        if heading:
            layer.setCustomProperty("geocarto/legend_heading", heading)
        if kind.startswith("raster_"):
            self._style_raster(layer, kind, payload)
        else:
            self._style_vector(layer, kind, payload)
        if kind.startswith("raster_"):
            heading = payload.get("legend_heading")
            if heading:
                layer.setName(str(heading))
            try:
                layer.dataProvider().displayBandName = False
            except Exception:
                pass
        blend = _blend_enum(payload.get("blend_mode"))
        if blend is not None:
            try:
                layer.setBlendMode(blend)
            except Exception:
                pass
        self._layer_styles[layer.id()] = dict(payload)
        layer.triggerRepaint()
        return {"map": payload["map_name"], "layer": layer.name(), "style_kind": kind,
                "classes": self._class_count(payload, kind), "styled": True}

    @staticmethod
    def _class_count(payload: Dict[str, Any], kind: str) -> int:
        if kind == "raster_classify":
            return len(payload.get("labels") or payload.get("breaks") or [1])
        if kind == "raster_unique":
            return len(payload.get("unique_values") or [])
        if kind == "polygon_unique":
            return len(payload.get("unique_values") or [])
        if kind == "polygon_graduated":
            return len(payload.get("breaks") or [1])
        return 1

    def _style_raster(self, layer, kind: str, payload: Dict[str, Any]) -> None:
        provider = layer.dataProvider()
        band = 1
        stats = provider.bandStatistics(
            band, enum_member((Qgis, QgsRasterBandStats), ("RasterBandStatistic", "Stats"), "All"))
        minimum = float(payload.get("min_value") if payload.get("min_value") is not None
                        else (stats.minimumValue if stats and math.isfinite(stats.minimumValue) else 0.0))
        maximum = float(payload.get("max_value") if payload.get("max_value") is not None
                        else (stats.maximumValue if stats and math.isfinite(stats.maximumValue) else 1.0))
        if maximum <= minimum:
            maximum = minimum + 1.0
        colors = payload.get("colors") or [[0, 97, 71], [255, 255, 255]]
        if kind == "raster_unique" and payload.get("unique_values"):
            classes = []
            for value, label, color in payload["unique_values"]:
                classes.append(QgsPalettedRasterRenderer.Class(
                    int(value), _qcolor(color), str(label)))
            layer.setRenderer(QgsPalettedRasterRenderer(provider, band, classes))
            return
        shader = QgsColorRampShader(minimum, maximum)
        shader.setColorRampType(enum_member(
            (Qgis, QgsColorRampShader), ("ShaderInterpolationMethod", "Type"),
            "Discrete" if kind == "raster_classify" else ("Interpolated", "Linear")))
        stops = []
        count = len(colors)
        for index, rgb in enumerate(colors):
            value = minimum + (maximum - minimum) * (index / max(1, count - 1))
            stops.append(QgsColorRampShader.ColorRampItem(value, _qcolor(rgb)))
        shader.setColorRampItemList(stops)
        raster_shader = QgsRasterShader()
        raster_shader.setRasterShaderFunction(shader)
        renderer = QgsSingleBandPseudoColorRenderer(provider, band, raster_shader)
        try:
            renderer.setClassificationMin(minimum)
            renderer.setClassificationMax(maximum)
        except Exception:
            pass
        layer.setRenderer(renderer)

    def _style_vector(self, layer, kind: str, payload: Dict[str, Any]) -> None:
        geometry = layer.geometryType()
        if kind == "polygon_outline":
            symbol = QgsFillSymbol.createSimple({
                "style": "no",
                "outline_color": _color_text(payload.get("outline_rgb") or [105, 105, 100]),
                "outline_width": "%.3f" % _pt_to_mm(payload.get("outline_width_pt") or 0.8),
            })
            layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        elif kind == "polygon_hatch":
            symbol = QgsFillSymbol.createSimple({"style": "no", "outline_color": "0,0,0", "outline_width": "0"})
            hatch = QgsLinePatternFillSymbolLayer()
            hatch.setLineAngle(float(payload.get("hatch_angle_deg") or 45.0))
            hatch.setDistance(_pt_to_mm(payload.get("hatch_separation_pt") or 6.0, minimum_mm=1.2))
            hatch.setDistanceUnit(_render_unit())
            line = QgsLineSymbol.createSimple({
                "color": _color_text(payload.get("hatch_rgb") or [120, 70, 55]),
                "width": "%.3f" % _pt_to_mm(payload.get("hatch_width_pt") or 0.5),
            })
            hatch.setSubSymbol(line)
            symbol.appendSymbolLayer(hatch)
            outline = QgsFillSymbol.createSimple({
                "style": "no",
                "outline_color": _color_text(payload.get("outline_rgb") or [150, 45, 35]),
                "outline_width": "%.3f" % _pt_to_mm(payload.get("outline_width_pt") or 1.0),
            })
            for index in range(outline.symbolLayerCount()):
                symbol.appendSymbolLayer(outline.symbolLayer(index).clone())
            layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        elif kind == "polygon_unique" and payload.get("unique_values"):
            categories = []
            for value, label, color in payload["unique_values"]:
                symbol = QgsFillSymbol.createSimple({
                    "color": _color_text(color), "outline_color": "90,90,90", "outline_width": "0.2"})
                categories.append(QgsRendererCategory(str(value), symbol, str(label)))
            layer.setRenderer(QgsCategorizedSymbolRenderer(payload.get("field") or "value", categories))
        elif kind == "polygon_graduated" and payload.get("breaks"):
            breaks = payload["breaks"]
            colors = payload.get("colors") or [[240, 240, 240], [80, 80, 80]]
            ranges = []
            for index in range(len(breaks) - 1):
                symbol = QgsFillSymbol.createSimple({
                    "color": _color_text(colors[min(index, len(colors) - 1)]),
                    "outline_color": "110,110,110", "outline_width": "0.2"})
                ranges.append(QgsRendererRange(
                    float(breaks[index]), float(breaks[index + 1]), symbol,
                    "%s - %s" % (breaks[index], breaks[index + 1])))
            layer.setRenderer(QgsGraduatedSymbolRenderer(payload.get("field") or "value", ranges))
        elif kind == "point_symbol":
            shape = payload.get("marker_style") or "circle"
            shape = {"double_circle": "circle", "city_seat": "star"}.get(shape, shape)
            if shape == "plus":
                shape = "cross2"
            symbol = QgsMarkerSymbol.createSimple({
                "name": shape,
                "color": _color_text(payload.get("fill_rgb") or [190, 35, 45]),
                "size": "%.3f" % _pt_to_mm(payload.get("size_pt") or 8.0, minimum_mm=1.2),
                "outline_color": _color_text(payload.get("outline_rgb") or [255, 255, 255]),
                "outline_width": "%.3f" % _pt_to_mm(payload.get("outline_width_pt") or 0.5),
            })
            layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        elif kind == "line_symbol":
            symbol = QgsLineSymbol.createSimple({
                "color": _color_text(payload.get("outline_rgb") or [38, 92, 140]),
                "width": "%.3f" % _pt_to_mm(payload.get("outline_width_pt") or 1.0),
            })
            dash = payload.get("dash_pattern")
            if dash:
                try:
                    symbol.symbolLayer(0).setCustomDashVector([_pt_to_mm(value, 0.3) for value in dash])
                    symbol.symbolLayer(0).setUseCustomDashPattern(True)
                except Exception:
                    pass
            layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        else:
            symbol = QgsSymbol.defaultSymbol(geometry)
            if symbol is not None:
                layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        if payload.get("label_field"):
            self._apply_vector_labels(layer, payload, geometry)
        elif kind in ("polygon_outline", "polygon_unique", "polygon_graduated",
                      "polygon_hatch", "point_symbol", "line_symbol"):
            layer.setLabelsEnabled(False)

    def _apply_vector_labels(self, layer, payload: Dict[str, Any], geometry: int = 1) -> None:
        settings = QgsPalLayerSettings()
        settings.fieldName = str(payload.get("label_field"))
        settings.enabled = True
        try:
            if geometry == 1:
                placement = enum_member((Qgis, QgsPalLayerSettings),
                                        ("LabelPlacement", "Placement"), "Line", default=None)
            elif geometry == 2:
                placement = enum_member((Qgis, QgsPalLayerSettings),
                                        ("LabelPlacement", "Placement"), "OverPoint", default=None)
            else:
                placement = None
            if placement is not None:
                settings.placement = placement
        except Exception:
            pass
        fmt = QgsTextFormat()
        font = QFont(_resolve_font_family(payload.get("label_font") or "Microsoft YaHei"))
        font.setPointSizeF(float(payload.get("label_size_pt") or 9.5))
        fmt.setFont(font)
        fmt.setSize(float(payload.get("label_size_pt") or 9.5))
        fmt.setColor(_qcolor(payload.get("label_color_rgb") or [25, 40, 55]))
        buffer = QgsTextBufferSettings()
        buffer.setEnabled(True)
        buffer.setSize(0.9)
        buffer.setColor(QColor(255, 255, 255))
        fmt.setBuffer(buffer)
        settings.setFormat(fmt)
        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        layer.setLabelsEnabled(True)

    # ------------------------------------------------------------------ layout helpers
    def _new_layout(self, name: str, width: float, height: float) -> QgsPrintLayout:
        project = self._project()
        manager = project.layoutManager()
        existing = manager.layoutByName(name)
        if existing is not None:
            manager.removeLayout(existing)
        self._layout_item_ids.pop(name, None)
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName(name)
        layout.setUnits(_layout_unit())
        page = layout.pageCollection().page(0)
        page.setPageSize("Custom")
        page.setPageSize(_size(width, height))
        manager.addLayout(layout)
        return layout

    @staticmethod
    def _layout_key(layout) -> str:
        return layout.name()

    def _register_layout_item(self, layout, item) -> None:
        """Add an item to the layout and record its id; no graphics-scene enumeration here."""
        layout.addLayoutItem(item)
        ids = self._layout_item_ids.setdefault(self._layout_key(layout), [])
        element_id = item.id()
        if element_id and element_id not in ids:
            ids.append(element_id)

    def _unregister_layout_item(self, layout, item_or_id) -> None:
        element_id = item_or_id if isinstance(item_or_id, str) else item_or_id.id()
        ids = self._layout_item_ids.get(self._layout_key(layout))
        if ids and element_id in ids:
            ids.remove(element_id)

    def _remove_layout_item(self, layout, item) -> None:
        """Remove and unregister in one place so the registry cannot outlive the item."""
        self._unregister_layout_item(layout, item)
        layout.removeLayoutItem(item)

    def _registered_layout_ids(self, layout) -> List[str]:
        """Registered ids plus standard ids found by itemById() on external legacy layouts."""
        key = self._layout_key(layout)
        ids = list(self._layout_item_ids.get(key) or [])
        for candidate in STANDARD_LAYOUT_ELEMENT_IDS:
            if candidate not in ids and layout.itemById(candidate) is not None:
                ids.append(candidate)
        alive = [element_id for element_id in ids
                 if layout.itemById(element_id) is not None]
        self._layout_item_ids[key] = alive
        return alive

    def _items(self, layout) -> List[Any]:
        """Enumerate layout items through ids + itemById(); the scene iterator crashes QGIS 4.x."""
        items = []
        for element_id in self._registered_layout_ids(layout):
            item = layout.itemById(element_id)
            if item is not None:
                items.append(item)
        return items

    def _page_height(self, layout) -> float:
        return float(layout.pageCollection().page(0).pageSize().height())

    def _add_map_item(self, layout, name: str, rect: Sequence[float], layers: Sequence,
                      extent: Optional[Sequence[float]] = None) -> QgsLayoutItemMap:
        item = QgsLayoutItemMap(layout)
        item.setId(name)
        self._register_layout_item(layout, item)
        _set_layout_rect(item, rect)
        item.setFrameEnabled(True)
        item.setFrameStrokeColor(QColor(35, 35, 35))
        item.setFrameStrokeWidth(QgsLayoutMeasurement(0.35, _layout_unit()))
        item.setLayers(list(layers))
        item.setKeepLayerSet(True)
        if extent:
            item.setExtent(QgsRectangle(float(extent[0]), float(extent[1]),
                                       float(extent[2]), float(extent[3])))
        else:
            union = QgsRectangle()
            for layer in layers:
                if layer is not None and layer.isValid() and layer.extent() is not None:
                    union.combineExtentWith(layer.extent())
            if not union.isEmpty():
                pad_x = union.width() * 0.04
                pad_y = union.height() * 0.04
                union = QgsRectangle(union.xMinimum() - pad_x, union.yMinimum() - pad_y,
                                     union.xMaximum() + pad_x, union.yMaximum() + pad_y)
                item.setExtent(union)
        return item

    def _add_grid(self, map_item: QgsLayoutItemMap, interval: Optional[float] = None,
                  style_enabled: bool = True) -> QgsLayoutItemMapGrid:
        grid = QgsLayoutItemMapGrid("Graticule", map_item)
        grid.setEnabled(bool(style_enabled))
        try:
            grid.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        except Exception:
            pass
        if interval is None:
            ext = map_item.extent()
            span = max(ext.width(), ext.height()) if ext and not ext.isEmpty() else 10.0
            if span > 180.0:
                span = 5.0
            target = span / 4.5
            interval = 2.0
            for step in (0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0):
                if step >= target:
                    interval = step
                    break
        grid.setIntervalX(float(interval))
        grid.setIntervalY(float(interval))
        try:
            grid.setStyle(enum_member(
                (Qgis, QgsLayoutItemMapGrid),
                ("MapGridStyle", "DisplayMode", "GridStyle", "Style"),
                ("FrameAnnotationsOnly", "FrameAndAnnotationsOnly")))
            grid.setFrameStyle(enum_member(
                (Qgis, QgsLayoutItemMapGrid), ("MapGridFrameStyle", "FrameStyle"),
                "ExteriorTicks"))
            grid.setFrameWidth(1.5)
            grid.setFramePenSize(0.35)
            grid.setAnnotationEnabled(True)
            grid.setAnnotationPrecision(0)
            grid.setAnnotationFrameDistance(1.2)
            for fmt_name in ("DecimalWithSuffix", "DegreeMinuteSecondSuffix"):
                fmt_enum = enum_member(
                    (Qgis, QgsLayoutItemMapGrid),
                    ("MapGridAnnotationFormat", "AnnotationFormat"), fmt_name, default=None)
                if fmt_enum is not None:
                    grid.setAnnotationFormat(fmt_enum)
                    break
            font = QFont("Times New Roman")
            font.setPointSizeF(8.0)
            fmt = QgsTextFormat()
            fmt.setFont(font)
            fmt.setSize(8.0)
            fmt.setColor(QColor(35, 35, 35))
            grid.setAnnotationTextFormat(fmt)
        except Exception:
            pass
        map_item.grids().addGrid(grid)
        return grid

    def _add_label(self, layout, name: str, text: str, rect: Sequence[float],
                   size_pt: float, bold: bool = False, color=(25, 25, 25),
                   align: str = "left") -> QgsLayoutItemLabel:
        item = QgsLayoutItemLabel(layout)
        item.setId(name)
        self._register_layout_item(layout, item)
        _set_layout_rect(item, rect)
        item.setText(text)
        font = QFont(_resolve_font_family("SimSun"))
        font.setPointSizeF(float(size_pt))
        font.setBold(bool(bold))
        item.setFont(font)
        item.setFontColor(_qcolor(color))
        try:
            from .qt_compat import align_center, align_right, align_left
            item.setHAlign({"center": align_center(), "right": align_right()}.get(align, align_left()))
        except Exception:
            pass
        return item

    def _add_frame_rect(self, layout, name: str, rect: Sequence[float], width: float = 0.8,
                        color=(25, 25, 25)) -> QgsLayoutItemShape:
        shape = QgsLayoutItemShape(layout)
        shape.setId(name)
        self._register_layout_item(layout, shape)
        _set_layout_rect(shape, rect)
        try:
            shape.setShapeType(enum_member(QgsLayoutItemShape, "Shape", "Rectangle"))
            symbol = QgsFillSymbol.createSimple({
                "style": "no", "outline_color": _color_text(color),
                "outline_width": str(width)})
            shape.setSymbol(symbol)
        except Exception:
            pass
        return shape

    @staticmethod
    def _is_basemap_name(name: str) -> bool:
        low = (name or "").strip().lower()
        return any(tok in low for tok in (
            "world hillshade", "hillshade", "basemap", "light gray", "topographic", "山体阴影",
        ))

    def _legend_picture(self, layout, rect: Sequence[float], title: str,
                        layers: Optional[Sequence] = None,
                        excluded: Optional[Sequence[str]] = None) -> None:
        """Render a crash-free, 100% layer-driven legend card image for QGIS 3.44+ layouts."""
        import tempfile
        excluded_low = {str(item).strip().lower() for item in (excluded or [])}
        entries: List[Dict[str, Any]] = []
        for layer in (layers or []):
            if layer is None or not layer.isValid():
                continue
            lname = layer.name() or ""
            if lname.strip().lower() in excluded_low or self._is_basemap_name(lname):
                continue
            meta = self._layer_styles.get(layer.id()) or {}
            kind = str(meta.get("style_kind") or "")
            if isinstance(layer, QgsRasterLayer):
                if kind == "raster_stretch" or not kind:
                    colors = meta.get("colors") or [
                        [42, 104, 96], [124, 168, 138], [224, 218, 176],
                        [202, 158, 114], [168, 122, 92], [244, 242, 238],
                    ]
                    low_txt = meta.get("label_low")
                    high_txt = meta.get("label_high")
                    if low_txt is None or high_txt is None:
                        mn = meta.get("min_value")
                        mx = meta.get("max_value")
                        if mn is None or mx is None:
                            try:
                                stats = layer.dataProvider().bandStatistics(
                                    1, enum_member((Qgis, QgsRasterBandStats),
                                                   ("RasterBandStatistic", "Stats"), "All"))
                                mn = stats.minimumValue if mn is None else mn
                                mx = stats.maximumValue if mx is None else mx
                            except Exception:
                                mn, mx = 0, 1
                        low_txt = str(low_txt if low_txt is not None else int(round(float(mn))))
                        high_txt = str(high_txt if high_txt is not None else int(round(float(mx))))
                    entries.append({
                        "type": "ramp",
                        "label": str(meta.get("legend_heading") or lname),
                        "colors": colors,
                        "low": str(low_txt),
                        "high": str(high_txt),
                    })
                elif kind == "raster_classify" and meta.get("breaks"):
                    breaks = meta["breaks"]
                    colors = meta.get("colors") or [[240, 240, 240], [80, 80, 80]]
                    labels = meta.get("labels") or [
                        "%s–%s" % (breaks[i], breaks[i + 1]) for i in range(len(breaks) - 1)
                    ]
                    for i, lbl in enumerate(labels[:8]):
                        entries.append({
                            "type": "swatch",
                            "label": str(lbl),
                            "color": colors[min(i, len(colors) - 1)],
                            "outline": [90, 90, 90],
                        })
                elif kind == "raster_unique" and meta.get("unique_values"):
                    for _v, lbl, col in list(meta["unique_values"])[:8]:
                        entries.append({"type": "swatch", "label": str(lbl),
                                        "color": col, "outline": [90, 90, 90]})
                continue

            geom = layer.geometryType() if hasattr(layer, "geometryType") else 2
            if kind == "point_symbol" or (not kind and geom == 0):
                entries.append({
                    "type": "marker",
                    "marker": str(meta.get("marker_style") or "circle"),
                    "label": lname,
                    "color": meta.get("fill_rgb") or [190, 35, 45],
                })
            elif kind == "line_symbol" or (not kind and geom == 1):
                entries.append({
                    "type": "line",
                    "label": lname,
                    "color": meta.get("outline_rgb") or [38, 92, 140],
                    "dashed": bool(meta.get("dash_pattern")),
                })
            elif kind == "polygon_hatch":
                entries.append({
                    "type": "hatch",
                    "label": lname,
                    "color": meta.get("hatch_rgb") or meta.get("outline_rgb") or [145, 75, 55],
                })
            elif kind == "polygon_unique" and meta.get("unique_values"):
                for _v, lbl, col in list(meta["unique_values"])[:8]:
                    entries.append({"type": "swatch", "label": str(lbl),
                                    "color": col, "outline": [90, 90, 90]})
            elif kind == "polygon_graduated" and meta.get("breaks"):
                breaks = meta["breaks"]
                colors = meta.get("colors") or [[240, 240, 240], [80, 80, 80]]
                for i in range(min(8, len(breaks) - 1)):
                    entries.append({
                        "type": "swatch",
                        "label": "%s–%s" % (breaks[i], breaks[i + 1]),
                        "color": colors[min(i, len(colors) - 1)],
                        "outline": [110, 110, 110],
                    })
            else:
                entries.append({
                    "type": "swatch",
                    "label": lname,
                    "color": meta.get("fill_rgb"),
                    "outline": meta.get("outline_rgb") or [80, 80, 80],
                })

        row_h = 54
        ramp_h = 88
        total_h = 92 + sum(ramp_h if e["type"] == "ramp" else row_h for e in entries) + 24
        width_px = 760
        height_px = max(240, total_h)
        image = QImage(width_px, height_px, image_format_argb32())
        image.fill(QColor(255, 255, 255))
        painter = QPainter(image)
        painter.setRenderHint(painter_antialiasing(), True)
        painter.setPen(QColor(25, 25, 25))
        title_font = QFont(_resolve_font_family("Microsoft YaHei"))
        title_font.setPixelSize(34)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.drawText(36, 52, title)

        row_font = QFont(_resolve_font_family("SimSun"))
        row_font.setPixelSize(26)
        small_font = QFont("Arial")
        small_font.setPixelSize(20)
        y = 104
        for entry in entries:
            etype = entry["type"]
            painter.setFont(row_font)
            if etype == "marker":
                col = _qcolor(entry["color"])
                painter.setBrush(col)
                painter.setPen(QPen(QColor(255, 255, 255), 1))
                marker = entry["marker"]
                if marker in ("star", "city_seat"):
                    poly = QPolygonF([
                        QPointF(74, y - 20), QPointF(80, y - 6), QPointF(94, y - 6),
                        QPointF(83, y + 3), QPointF(87, y + 16), QPointF(74, y + 8),
                        QPointF(61, y + 16), QPointF(65, y + 3), QPointF(54, y - 6),
                        QPointF(68, y - 6),
                    ])
                    painter.drawPolygon(poly)
                elif marker == "triangle":
                    painter.drawPolygon(QPolygonF([QPointF(74, y - 16), QPointF(90, y + 12), QPointF(58, y + 12)]))
                elif marker == "diamond":
                    painter.drawPolygon(QPolygonF([QPointF(74, y - 16), QPointF(90, y), QPointF(74, y + 16), QPointF(58, y)]))
                elif marker == "square":
                    painter.drawRect(60, y - 14, 28, 28)
                else:
                    painter.drawEllipse(QPointF(74, y - 2), 10, 10)
                painter.setPen(QColor(25, 25, 25))
                painter.drawText(130, y + 8, entry["label"])
                y += row_h
            elif etype == "line":
                pen = QPen(_qcolor(entry["color"]), 4)
                if entry.get("dashed"):
                    dash_style = enum_member(Qt, "PenStyle", "DashLine", default=None)
                    if dash_style is not None:
                        pen.setStyle(dash_style)
                painter.setPen(pen)
                painter.drawLine(42, y - 2, 108, y - 2)
                painter.setPen(QColor(25, 25, 25))
                painter.drawText(130, y + 8, entry["label"])
                y += row_h
            elif etype == "hatch":
                col = _qcolor(entry["color"])
                painter.setPen(QPen(col, 2))
                painter.setBrush(QColor(255, 255, 255, 0))
                painter.drawRect(42, y - 16, 66, 28)
                for offset in (-12, 6, 24, 42):
                    painter.drawLine(max(42, 42 + offset), y + 12, min(108, 42 + offset + 28), y - 16)
                painter.setPen(QColor(25, 25, 25))
                painter.drawText(130, y + 8, entry["label"])
                y += row_h
            elif etype == "swatch":
                fill_col = _qcolor(entry["color"]) if entry.get("color") else QColor(255, 255, 255, 0)
                out_col = _qcolor(entry["outline"]) if entry.get("outline") else QColor(80, 80, 80)
                painter.setBrush(fill_col)
                painter.setPen(QPen(out_col, 2))
                painter.drawRect(42, y - 16, 66, 28)
                painter.setPen(QColor(25, 25, 25))
                painter.drawText(130, y + 8, entry["label"])
                y += row_h
            elif etype == "ramp":
                gradient = QLinearGradient(42, y - 14, 108, y - 14)
                cols = entry["colors"]
                denom = max(1, len(cols) - 1)
                for idx, rgb in enumerate(cols):
                    gradient.setColorAt(idx / denom, _qcolor(rgb))
                painter.setPen(QPen(QColor(90, 90, 90), 1))
                painter.setBrush(gradient)
                painter.drawRect(42, y - 16, 66, 30)
                painter.setPen(QColor(25, 25, 25))
                painter.drawText(130, y + 2, entry["label"])
                painter.setFont(small_font)
                painter.drawText(42, y + 36, "%s – %s" % (entry["low"], entry["high"]))
                y += ramp_h

        painter.end()
        handle, path = tempfile.mkstemp(prefix="geocarto_legend_", suffix=".png")
        os.close(handle)
        image.save(path, "PNG")
        self._add_picture(layout, "legend", path, rect, card=False)

    def _add_legend(self, layout, name: str, map_item: QgsLayoutItemMap, rect: Sequence[float],
                    title: str, columns: int = 1, item_pt: float = 9.0,
                    excluded: Optional[Sequence[str]] = None) -> QgsLayoutItemLegend:
        legend = QgsLayoutItemLegend(layout)
        legend.setId(name)
        self._register_layout_item(layout, legend)
        _set_layout_rect(legend, rect)
        legend.setLinkedMap(map_item)
        legend.setTitle(title)
        legend.setColumnCount(max(1, int(columns)))
        font = QFont(_resolve_font_family("SimSun"))
        font.setPointSizeF(float(item_pt))
        legend.setStyleFont(enum_member((Qgis, QgsLegendStyle),
                                        ("LegendComponent", "Style"), "SymbolLabel"), font)
        title_font = QFont(_resolve_font_family("Microsoft YaHei"))
        title_font.setPointSizeF(float(item_pt) + 2.0)
        legend.setStyleFont(enum_member((Qgis, QgsLegendStyle),
                                        ("LegendComponent", "Style"), "Title"), title_font)
        try:
            legend.setAutoUpdateModel(False)
            root = legend.model().rootGroup()
            raster_type = enum_member((Qgis, QgsMapLayer), "LayerType",
                                      ("RasterLayer", "Raster"), default=None)
            for node in list(root.findLayers()):
                layer = node.layer()
                if layer is not None and raster_type is not None and layer.type() == raster_type:
                    root.removeLayer(layer)
            legend.adjustBoxSize()
        except Exception:
            pass
        return legend

    def _add_scalebar(self, layout, name: str, map_item: QgsLayoutItemMap,
                      rect: Sequence[float], unit: str = "kilometers",
                      divisions: int = 4, subdivisions: int = 2) -> QgsLayoutItemScaleBar:
        bar = QgsLayoutItemScaleBar(layout)
        bar.setId(name)
        self._register_layout_item(layout, bar)
        _set_layout_rect(bar, rect)
        bar.setLinkedMap(map_item)
        bar.setStyle("Single Box")
        dist_unit = _distance_unit(unit)
        bar.setUnits(dist_unit)
        bar.setUnitLabel("km" if unit == "kilometers" else "m")
        bar.setNumberOfSegments(max(1, int(divisions)))
        bar.setNumberOfSegmentsLeft(0)
        try:
            from qgis.core import QgsScaleBarSettings
            bar.setHeight(2.8)
            bar.setNumberOfSubdivisions(max(0, int(subdivisions)))
            bar.setSegmentSizeMode(enum_member(
                (Qgis, QgsScaleBarSettings), ("ScaleBarSegmentSizeMode", "SegmentSizeMode"),
                ("SegmentSizeFitWidth", "FitWidth")))
            bar.setMinimumBarWidth(max(18.0, float(rect[2]) * 0.55))
            bar.setMaximumBarWidth(max(30.0, float(rect[2]) * 0.92))
            bar.update()
        except Exception:
            try:
                bar.applyDefaultSize(dist_unit)
                bar.update()
            except Exception:
                pass
        return bar

    @staticmethod
    def _north_arrow_png(style: str = "default") -> Path:
        """Return the bundled high-resolution transparent PNG for a north arrow style.

        Qt 6.11's SVG renderer blocks the GUI thread for minutes when a QgsLayoutItemPicture
        is pointed at the SVG artwork, so layouts only ever receive the 300 DPI PNG that is
        rendered from the same artwork.
        """
        filename = "compass_rose.png" if str(style or "").lower() == "compass_rose" else "north_arrow.png"
        return ASSET_DIR / filename

    def _add_north_arrow(self, layout, name: str, rect: Sequence[float],
                         style: str = "default") -> QgsLayoutItemPicture:
        asset = self._north_arrow_png(style)
        picture = QgsLayoutItemPicture(layout)
        picture.setId(name)
        self._register_layout_item(layout, picture)
        _set_layout_rect(picture, rect)
        try:
            picture.setResizeMode(enum_member(QgsLayoutItemPicture, "ResizeMode", "Zoom"))
        except Exception:
            pass
        picture.setPicturePath(str(asset))
        return picture

    def _add_picture(self, layout, name: str, path: str, rect: Sequence[float],
                     card: bool = False) -> QgsLayoutItemPicture:
        if card:
            shape = QgsLayoutItemShape(layout)
            shape.setId(name + "_background")
            self._register_layout_item(layout, shape)
            pad = 1.5
            _set_layout_rect(shape, [rect[0] - pad, rect[1] - pad, rect[2] + 2 * pad, rect[3] + 2 * pad])
            try:
                shape.setShapeType(enum_member(QgsLayoutItemShape, "Shape", "Rectangle"))
                symbol = QgsFillSymbol.createSimple({"color": "255,255,255",
                                                     "outline_color": "90,90,90",
                                                     "outline_width": "0.6"})
                shape.setSymbol(symbol)
            except Exception:
                pass
        picture = QgsLayoutItemPicture(layout)
        picture.setId(name)
        self._register_layout_item(layout, picture)
        _set_layout_rect(picture, rect)
        picture.setPicturePath(str(path))
        return picture

    def _to_layer_crs(self, extent: Sequence[float], layers: Sequence) -> List[float]:
        if not layers or layers[0].crs() is None or not layers[0].crs().isValid():
            return list(extent)
        source = QgsCoordinateReferenceSystem("EPSG:4326")
        target = layers[0].crs()
        if target == source:
            return list(extent)
        transform = QgsCoordinateTransform(source, target, self._project())
        rect = QgsRectangle(float(extent[0]), float(extent[1]), float(extent[2]), float(extent[3]))
        out = transform.transformBoundingBox(rect)
        return [out.xMinimum(), out.yMinimum(), out.xMaximum(), out.yMaximum()]

    def _locator_extent(self, layers: Sequence) -> Optional[QgsRectangle]:
        extent = QgsRectangle()
        for layer in layers:
            if layer is not None and layer.isValid() and layer.extent() is not None:
                extent.combineExtentWith(layer.extent())
        return None if extent.isEmpty() else extent

    # ------------------------------------------------------------------ layout/create
    def create_layout(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout = self._new_layout(payload["name"], payload["width_mm"], payload["height_mm"])
        if payload.get("template_pagx"):
            try:
                layout.loadFromTemplate(payload["template_pagx"])
            except Exception:
                pass
        return {"layout": layout.name(), "width_mm": payload["width_mm"],
                "height_mm": payload["height_mm"], "open_view": bool(payload.get("open_view", True)),
                "template_pagx": payload.get("template_pagx"), "created": True,
                "layouts": [item.name() for item in self._project().layoutManager().layouts()]}

    # ------------------------------------------------------------------ assemble academic
    def assemble_academic(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout = self._layout(payload["layout_name"])
        cleared = 0
        if payload.get("clear_existing", True):
            for item in list(self._items(layout)):
                self._remove_layout_item(layout, item)
                cleared += 1
        group = self._group(payload["map_name"])
        layers = self._group_layers(group)
        if not layers:
            raise bp.ProtocolError(400, "INVALID_REQUEST", "map group has no layers")
        project_crs = self._project().crs()
        if not project_crs.isValid() and layers[0].crs().isValid():
            self._project().setCrs(layers[0].crs())
        warnings: List[str] = []
        page_h = self._page_height(layout)
        frame = payload.get("frame_rect") or [25.8, 22.8, 368.4, 242.4]
        frame_q = bp.pro_rect_to_qgis(frame, page_h)
        data_extent = payload.get("data_extent")
        self._warn_on_projected_extent(data_extent, warnings)
        map_item = self._add_map_item(layout, "map_frame", frame_q, layers, data_extent)
        if payload.get("double_neatline", True):
            self._add_frame_rect(layout, "neatline_outer",
                                 [frame_q[0] - 3.5, frame_q[1] - 3.5, frame_q[2] + 7.0, frame_q[3] + 7.0],
                                 0.9)
            self._add_frame_rect(layout, "neatline_inner",
                                 [frame_q[0] - 1.5, frame_q[1] - 1.5, frame_q[2] + 3.0, frame_q[3] + 3.0],
                                 0.3)
        self._add_grid(map_item, 5.0, bool(payload.get("graticule", True)))
        self._add_label(layout, "title", payload.get("title", ""),
                        [frame_q[0], frame_q[1] - 12.0, frame_q[2], 10.0],
                        float((payload.get("template_style") or {}).get("title_pt", 20.0)),
                        True, align="center")
        if payload.get("source_note"):
            self._add_label(layout, "source_note", payload["source_note"],
                            [frame_q[0], frame_q[1] + frame_q[3] + 2.0, frame_q[2] * 0.7, 8.0], 9.0)
        if payload.get("crs_note"):
            self._add_label(layout, "crs_note", payload["crs_note"],
                            [frame_q[0] + frame_q[2] * 0.4, frame_q[1] + frame_q[3] + 2.0,
                             frame_q[2] * 0.6, 8.0], 9.0, align="right")
        placements = payload.get("placements") or {}
        def place(key, fallback):
            rect = (placements.get(key) or {}).get("rect") or fallback
            return bp.pro_rect_to_qgis(rect, page_h)
        legend_rect = place("legend", [frame[0] + frame[2] + 15.0, frame[1] + frame[3] * 0.45, 68.0, 90.0])
        self._add_frame_rect(layout, "legend_background",
                             [legend_rect[0] - 2.0, legend_rect[1] - 2.0,
                              legend_rect[2] + 4.0, legend_rect[3] + 4.0], 0.6, (120, 120, 120))
        if payload.get("include_legend", True):
            self._legend_picture(
                layout, legend_rect, payload.get("legend_title") or "图 例",
                layers=layers,
                excluded=payload.get("legend_exclude_layers"),
            )
            legend = None
        if payload.get("include_scalebar", True):
            scale_rect = place("scalebar", [frame[0], frame[1] - 12.0, 60.0, 10.0])
            self._add_scalebar(layout, "scalebar", map_item, scale_rect)
        if payload.get("include_north_arrow", True):
            arrow_rect = place("north_arrow", [frame[0] + frame[2] - 14.0, frame[1] + frame[3] - 24.0, 12.0, 20.0])
            self._add_north_arrow(layout, "north_arrow", arrow_rect,
                                  payload.get("north_arrow_style") or "default")
        locator_name = payload.get("locator_map_name")
        if locator_name and payload.get("include_locator", True):
            locator_group = self._group(locator_name)
            locator_layers = self._group_layers(locator_group)
            loc_rect = place("locator", [frame[0] + frame[2] - 60.0, frame[1] + frame[3] - 55.0, 55.0, 50.0])
            locator_extent = payload.get("locator_extent")
            if locator_extent:
                locator_extent = self._to_layer_crs(locator_extent, locator_layers)
            locator = self._add_map_item(layout, "locator_frame", loc_rect, locator_layers,
                                         locator_extent)
            try:
                locator.setBackgroundEnabled(True)
                locator.setBackgroundColor(_qcolor(payload.get("locator_background_rgb") or [222, 236, 247]))
            except Exception:
                pass
        self._focus_canvas_and_open_layout(layout, map_item.extent(), bool(payload.get("open_view", True)))
        return {"layout": layout.name(), "map": payload["map_name"], "map_frame": "map_frame",
                "assembled": True, "elements_created": [item.id() for item in self._items(layout)],
                "cleared_elements": cleared, "warnings": warnings}

    def _warn_on_projected_extent(self, data_extent, warnings: List[str]) -> None:
        """Warn when metric data_extent is combined with a geographic project CRS.

        A silent blank map frame is far worse than an explicit hint: the caller passed
        projected metres (|coordinate| > 360) while the layout map is still in degrees.
        """
        if not data_extent:
            return
        try:
            values = [abs(float(value)) for value in list(data_extent)[:4]]
        except (TypeError, ValueError):
            return
        if len(values) < 2 or not any(value > 360.0 for value in values):
            return
        crs = self._project().crs()
        if crs.isValid() and crs.isGeographic():
            warnings.append(
                "data_extent looks like projected metres (|coordinate| > 360) but the project CRS "
                "is geographic (%s); set a projected project CRS or pass a lon/lat extent, "
                "otherwise the map frame may be empty" % (crs.authid() or "geographic"))

    def _focus_canvas_and_open_layout(self, layout: QgsPrintLayout, extent: Optional[QgsRectangle],
                                      open_view: bool) -> None:
        """Zoom the main QGIS map canvas to the study area and pop the live Print Layout Designer."""
        if self.iface is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            if canvas is not None and extent is not None and not extent.isEmpty():
                canvas.setExtent(extent)
                canvas.refresh()
        except Exception:
            pass
        if open_view:
            try:
                self.iface.openLayoutDesigner(layout)
            except Exception:
                pass

    # ------------------------------------------------------------------ multipanel
    def assemble_multipanel(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout = self._layout(payload["layout_name"])
        page_h = self._page_height(layout)
        created = []
        warnings: List[str] = []
        first_extent = None
        for panel in payload.get("panels") or []:
            name = panel.get("name") or "panel"
            group = self._group(panel.get("map_name"))
            layers = self._group_layers(group)
            rect = bp.pro_rect_to_qgis(panel.get("rect") or [10, 10, 100, 80], page_h)
            self._warn_on_projected_extent(panel.get("data_extent"), warnings)
            map_item = self._add_map_item(layout, name, rect, layers, panel.get("data_extent"))
            if first_extent is None:
                first_extent = map_item.extent()
            self._add_grid(map_item, 5.0, True)
            created.append(name)
        self._focus_canvas_and_open_layout(layout, first_extent, bool(payload.get("open_view", True)))
        return {"layout": layout.name(), "assembled": True, "elements_created": created,
                "cleared_elements": 0, "warnings": warnings}

    # ------------------------------------------------------------------ picture
    def add_picture(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout = self._layout(payload["layout_name"])
        page_h = self._page_height(layout)
        rect = bp.pro_rect_to_qgis(payload["rect"], page_h)
        picture = self._add_picture(layout, payload.get("name") or "picture",
                                    payload["image_path"], rect,
                                    card=any(key in payload for key in ("border_rgb", "background_rgb")))
        return {"layout": layout.name(), "element": picture.id(), "image_path": payload["image_path"],
                "rect": payload["rect"], "card": True, "created": True}

    # ------------------------------------------------------------------ inspect
    def inspect(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout_name = payload.get("layout_name")
        if layout_name is None:
            layout = None
            if self.iface is not None and hasattr(self.iface, "activeLayout"):
                try:
                    layout = self.iface.activeLayout()
                except Exception:
                    layout = None
            if layout is None:
                layouts = self._project().layoutManager().layouts()
                layout = layouts[0] if len(layouts) == 1 else None
            if layout is None:
                raise bp.ProtocolError(404, "LAYOUT_NOT_FOUND",
                                       "No active layout and no layout_name was provided")
        else:
            layout = self._layout(layout_name)
        page_h = self._page_height(layout)
        elements = [self._describe_item(layout, item, page_h) for item in self._items(layout)]
        return {"layout": layout.name(), "page_width_mm": float(layout.pageCollection().page(0).pageSize().width()),
                "page_height_mm": page_h, "element_count": len(elements), "elements": elements}

    def _describe_item(self, layout, item, page_h: float) -> Dict[str, Any]:
        rect = bp.qgis_rect_to_pro(_layout_rect(item), page_h)
        kind = "graphic"
        data = {"name": item.id(), "visible": bool(item.isVisible()), "rect": rect}
        if isinstance(item, QgsLayoutItemLabel):
            kind = "text"
            data.update({"text": item.text(), "font_name": item.font().family(),
                         "font_size_pt": item.font().pointSizeF(), "bold": item.font().bold(),
                         "italic": item.font().italic(),
                         "color_rgb": [item.fontColor().red(), item.fontColor().green(),
                                       item.fontColor().blue()]})
        elif isinstance(item, QgsLayoutItemLegend):
            kind = "legend"
            title_font = item.styleFont(enum_member((Qgis, QgsLegendStyle),
                                                    ("LegendComponent", "Style"), "Title"))
            item_font = item.styleFont(enum_member((Qgis, QgsLegendStyle),
                                                   ("LegendComponent", "Style"), "SymbolLabel"))
            data.update({"map_frame": "map_frame", "title": item.title(),
                         "columns": item.columnCount(), "title_size_pt": title_font.pointSizeF(),
                         "item_size_pt": item_font.pointSizeF(), "items": []})
        elif isinstance(item, QgsLayoutItemScaleBar):
            kind = "scalebar"
            data.update({"map_frame": "map_frame", "unit": item.unitLabel(),
                         "divisions": item.numberOfSegments(),
                         "subdivisions": item.numberOfSubdivisions(),
                         "font_name": item.font().family(),
                         "font_size_pt": item.font().pointSizeF()})
        elif isinstance(item, QgsLayoutItemPicture):
            kind = "north_arrow" if "arrow" in item.id().lower() or "compass" in item.id().lower() else "picture"
            if kind == "north_arrow":
                data["map_frame"] = "map_frame"
        elif isinstance(item, QgsLayoutItemMap):
            kind = "map_frame"
            data.update({"map": item.id(), "has_graticule": item.grids().size() > 0})
        elif isinstance(item, QgsLayoutItemShape):
            kind = "graphic"
        data["kind"] = kind
        return data

    # ------------------------------------------------------------------ tweak
    def tweak_element(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout = self._layout(payload["layout_name"])
        edit = payload["edit"]
        item = layout.itemById(payload["element_name"])
        if item is None:
            for candidate in self._items(layout):
                if candidate.id() == payload["element_name"]:
                    item = candidate
                    break
        if item is None:
            raise bp.ProtocolError(404, "ELEMENT_NOT_FOUND",
                                   "Element '%s' does not exist" % payload["element_name"])
        self._apply_edit(layout, item, edit)
        rect = bp.qgis_rect_to_pro(_layout_rect(item), self._page_height(layout))
        return {"layout": layout.name(), "element": item.id(), "x_mm": rect[0], "y_mm": rect[1],
                "width_mm": rect[2], "height_mm": rect[3], "visible": bool(item.isVisible()),
                "text": item.text() if isinstance(item, QgsLayoutItemLabel) else None,
                "tweaked": True}

    def _apply_edit(self, layout, item, edit: Dict[str, Any]) -> None:
        page_h = self._page_height(layout)
        if any(key in edit for key in ("dx_mm", "dy_mm", "x_mm", "y_mm", "width_mm", "height_mm")):
            rect = _layout_rect(item)
            rect[0] += float(edit.get("dx_mm") or 0.0)
            rect[1] += float(edit.get("dy_mm") or 0.0)
            if "x_mm" in edit:
                rect[0] = float(edit["x_mm"])
            if "y_mm" in edit:
                # y_mm is still Pro's bottom-left coordinate in the public contract.
                rect[1] = page_h - float(edit["y_mm"]) - rect[3]
            if "width_mm" in edit:
                rect[2] = float(edit["width_mm"])
            if "height_mm" in edit:
                rect[3] = float(edit["height_mm"])
            _set_layout_rect(item, rect)
        if isinstance(item, QgsLayoutItemLabel):
            if edit.get("text") is not None:
                item.setText(edit["text"])
            font = item.font()
            if edit.get("font_name"):
                font.setFamily(edit["font_name"])
            if edit.get("font_size_pt"):
                font.setPointSizeF(float(edit["font_size_pt"]))
            if edit.get("bold") is not None:
                font.setBold(bool(edit["bold"]))
            if edit.get("italic") is not None:
                font.setItalic(bool(edit["italic"]))
            item.setFont(font)
            if edit.get("color_rgb"):
                item.setFontColor(_qcolor(edit["color_rgb"]))
        elif isinstance(item, QgsLayoutItemScaleBar):
            if edit.get("scalebar_unit"):
                item.setUnits(_distance_unit(edit["scalebar_unit"]))
            if edit.get("scalebar_divisions"):
                item.setNumberOfSegments(int(edit["scalebar_divisions"]))
            if edit.get("scalebar_subdivisions") is not None:
                try:
                    item.setNumberOfSubdivisions(int(edit["scalebar_subdivisions"]))
                except Exception:
                    pass
            if edit.get("scalebar_style"):
                item.setStyle(self._scalebar_style(edit["scalebar_style"]))
        elif isinstance(item, QgsLayoutItemLegend):
            if edit.get("legend_title") is not None:
                item.setTitle(edit["legend_title"])
            if edit.get("legend_columns"):
                item.setColumnCount(int(edit["legend_columns"]))
            if edit.get("legend_title_pt"):
                font = item.styleFont(enum_member((Qgis, QgsLegendStyle),
                                                  ("LegendComponent", "Style"), "Title"))
                font.setPointSizeF(float(edit["legend_title_pt"]))
                item.setStyleFont(enum_member((Qgis, QgsLegendStyle),
                                              ("LegendComponent", "Style"), "Title"), font)
            if edit.get("legend_item_pt"):
                font = item.styleFont(enum_member((Qgis, QgsLegendStyle),
                                                  ("LegendComponent", "Style"), "SymbolLabel"))
                font.setPointSizeF(float(edit["legend_item_pt"]))
                item.setStyleFont(enum_member((Qgis, QgsLegendStyle),
                                              ("LegendComponent", "Style"), "SymbolLabel"), font)
        elif isinstance(item, QgsLayoutItemPicture) and edit.get("north_arrow_style"):
            asset = self._north_arrow_png(edit["north_arrow_style"])
            item.setPicturePath(str(asset))
        elif isinstance(item, QgsLayoutItemMap):
            if edit.get("graticule_interval") or edit.get("graticule_visible") is not None:
                # SIP 6 grid iterators can dangle after the next scene mutation; index the
                # collection explicitly and validate every returned grid.
                grids = item.grids()
                for index in range(grids.size()):
                    grid = grids.grid(index)
                    if grid is None:
                        continue
                    if edit.get("graticule_interval"):
                        grid.setIntervalX(float(edit["graticule_interval"]))
                        grid.setIntervalY(float(edit["graticule_interval"]))
                    if edit.get("graticule_visible") is not None:
                        grid.setEnabled(bool(edit["graticule_visible"]))
        if edit.get("visible") is not None:
            item.setVisibility(bool(edit["visible"]))

    @staticmethod
    def _scalebar_style(style: str) -> str:
        key = style.strip().lower()
        return {
            "alternating_1": "Single Box",
            "alternating_2": "Double Box",
            "single_line": "Line Ticks Up",
            "double_line": "Line Ticks Middle",
            "stepped": "Stepped Line",
            "hollow": "Hollow",
        }.get(key, style)

    # ------------------------------------------------------------------ batch
    def batch_tweak(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout = self._layout(payload["layout_name"])
        results = []
        warnings = []
        touched = set()
        for index, edit in enumerate(payload["edits"]):
            targets = self._resolve_targets(layout, edit, index, warnings)
            for item in targets:
                self._apply_edit(layout, item, edit)
                rect = bp.qgis_rect_to_pro(_layout_rect(item), self._page_height(layout))
                results.append({"element": item.id(), "kind": self._kind(item), "x_mm": rect[0],
                                "y_mm": rect[1], "width_mm": rect[2], "height_mm": rect[3],
                                "visible": bool(item.isVisible()), "tweaked": True})
                touched.add(item.id())
        return {"layout": layout.name(), "tweaked_count": len(touched),
                "results": results, "warnings": warnings}

    def _resolve_targets(self, layout, edit: Dict[str, Any], index: int, warnings: List[str]) -> List:
        items = self._items(layout)
        if edit.get("element_name"):
            item = layout.itemById(edit["element_name"])
            if item is None:
                warnings.append("edit %d: element '%s' does not exist" % (index, edit["element_name"]))
                return []
            return [item]
        if edit.get("element_names"):
            found = []
            for name in edit["element_names"]:
                item = layout.itemById(name)
                if item is None:
                    warnings.append("edit %d: element '%s' does not exist" % (index, name))
                else:
                    found.append(item)
            return found
        kind = edit.get("match_kind")
        prefix = edit.get("match_prefix")
        suffix = edit.get("match_suffix")
        return [item for item in items
                if self._kind(item) == kind
                and (not prefix or item.id().startswith(prefix))
                and (not suffix or item.id().endswith(suffix))]

    @staticmethod
    def _kind(item) -> str:
        if isinstance(item, QgsLayoutItemLabel): return "text"
        if isinstance(item, QgsLayoutItemLegend): return "legend"
        if isinstance(item, QgsLayoutItemScaleBar): return "scalebar"
        if isinstance(item, QgsLayoutItemPicture):
            return "north_arrow" if ("arrow" in item.id().lower() or "compass" in item.id().lower()) else "picture"
        if isinstance(item, QgsLayoutItemMap): return "map_frame"
        return "graphic"

    # ------------------------------------------------------------------ export
    def export_layout(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout = self._layout(payload["layout_name"])
        output = Path(payload["output_path"])
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.exists():
            output.unlink()
        dpi = float(payload.get("dpi") or 300.0)
        exporter = QgsLayoutExporter(layout)
        suffix = output.suffix.lower()
        if suffix == ".pdf":
            settings = QgsLayoutExporter.PdfExportSettings()
            settings.dpi = dpi
            result = exporter.exportToPdf(str(output), settings)
        elif suffix == ".svg":
            settings = QgsLayoutExporter.SvgExportSettings()
            settings.dpi = dpi
            result = exporter.exportToSvg(str(output), settings)
        else:
            settings = QgsLayoutExporter.ImageExportSettings()
            settings.dpi = dpi
            result = exporter.exportToImage(str(output), settings)
        if result != enum_member(QgsLayoutExporter, "ExportResult", "Success"):
            raise bp.ProtocolError(500, "EXPORT_FAILED", "QGIS layout export failed (%s)" % result)
        return {"layout": layout.name(), "output_path": str(output), "dpi": dpi,
                "exported": True, "bytes": output.stat().st_size if output.exists() else 0}

    def save_template(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        layout = self._layout(payload["layout_name"])
        output = Path(payload["output_path"])
        output.parent.mkdir(parents=True, exist_ok=True)
        if hasattr(layout, "saveAsTemplate"):
            saved = bool(layout.saveAsTemplate(str(output)))
        else:
            saved = bool(layout.saveAsTemplate(str(output), self._project()))
        if not saved:
            raise bp.ProtocolError(500, "EXPORT_FAILED", "Could not save QGIS layout template")
        return {"layout": layout.name(), "output_path": str(output), "saved": True,
                "bytes": output.stat().st_size if output.exists() else 0}

    # ------------------------------------------------------------------ arcpy whitelist -> GDAL
    def run_arcpy(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        from osgeo import gdal, ogr
        action = payload["action"]
        params = payload.get("params") or {}
        if action == "clip":
            source = params.get("in_features")
            cutline = params.get("clip_features")
            output = params.get("out_feature_class")
            if not (source and cutline and output):
                raise bp.ProtocolError(400, "INVALID_REQUEST",
                                       "clip needs in_features, clip_features and out_feature_class")
            gdal.Warp(output, source, cutlineDSName=cutline, cropToCutline=True)
            return {"action": action, "output": output, "executed": True}
        if action == "project":
            source = params.get("in_dataset")
            target = params.get("out_coor_system") or params.get("target_crs")
            output = params.get("out_dataset")
            if not (source and output):
                raise bp.ProtocolError(400, "INVALID_REQUEST", "project needs in_dataset and out_dataset")
            gdal.Warp(output, source, dstSRS=target)
            return {"action": action, "output": output, "executed": True}
        if action == "build_pyramids":
            path = params.get("in_raster") or params.get("in_dataset")
            gdal.BuildOverviews(path, [2, 4, 8, 16])
            return {"action": action, "output": path, "executed": True}
        if action == "calculate_statistics":
            path = params.get("in_raster") or params.get("in_dataset")
            dataset = gdal.Open(path)
            if dataset is None:
                raise bp.ProtocolError(400, "INVALID_REQUEST", "raster could not be opened")
            stats = dataset.GetRasterBand(1).GetStatistics(True, True)
            return {"action": action, "minimum": stats[0], "maximum": stats[1],
                    "mean": stats[2], "stddev": stats[3], "executed": True}
        raise bp.ProtocolError(400, "INVALID_REQUEST", "unsupported action")

    # ------------------------------------------------------------------ dispatch
    def handle(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        handlers = {
            "/health": self.health,
            "/status": self.status,
            "/project/ensure": self.ensure_project,
            "/project/save": self.save_project,
            "/map/create": self.create_map,
            "/map/add_layer": self.add_layer,
            "/layer/style": self.style_layer,
            "/layout/create": self.create_layout,
            "/layout/assemble_academic": self.assemble_academic,
            "/layout/assemble_multipanel": self.assemble_multipanel,
            "/layout/add_picture": self.add_picture,
            "/layout/inspect": self.inspect,
            "/layout/tweak_element": self.tweak_element,
            "/layout/batch_tweak": self.batch_tweak,
            "/layout/export": self.export_layout,
            "/layout/save_template": self.save_template,
            "/arcpy/run": self.run_arcpy,
        }
        handler = handlers.get(path)
        if handler is None:
            raise bp.ProtocolError(404, "NOT_FOUND", "Unknown endpoint %s" % path)
        return handler(payload)
