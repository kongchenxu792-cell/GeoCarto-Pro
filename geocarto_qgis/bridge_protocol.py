"""Pure-stdlib HTTP protocol, validation and layout-coordinate kernel for the QGIS bridge.

This module deliberately imports no QGIS/PyQt symbols so the protocol can be tested on any
Python 3.9+ installation (Ubuntu CI, ArcGIS Pro's Python, a bare venv) without QGIS.
"""

from __future__ import annotations

import hmac
import json
import math
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

API_VERSION = "1.0"
ADDIN_VERSION = "0.8.1"
HOST_KIND = "qgis"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024

GET_ENDPOINTS = ("/health", "/status")
POST_ENDPOINTS = (
    "/project/ensure",
    "/project/save",
    "/map/create",
    "/map/add_layer",
    "/layer/style",
    "/layout/create",
    "/layout/assemble_academic",
    "/layout/assemble_multipanel",
    "/layout/add_picture",
    "/layout/inspect",
    "/layout/tweak_element",
    "/layout/batch_tweak",
    "/layout/export",
    "/layout/save_template",
    "/arcpy/run",
)
ALL_ENDPOINTS = GET_ENDPOINTS + POST_ENDPOINTS

STYLE_KINDS = (
    "raster_stretch",
    "raster_classify",
    "raster_unique",
    "polygon_outline",
    "polygon_unique",
    "polygon_graduated",
    "polygon_hatch",
    "point_symbol",
    "line_symbol",
)
MARKER_STYLES = ("circle", "double_circle", "square", "triangle", "diamond", "star",
                 "cross", "plus", "city_seat")
LAYER_POSITIONS = ("top", "bottom")
BASEMAP_KINDS = ("none", "world_hillshade_light", "light_gray", "world_topo")
RESAMPLINGS = ("bilinear", "nearest", "cubic")
BLEND_MODES = ("normal", "multiply", "screen", "overlay", "darken", "lighten")
SCALEBAR_UNITS = ("kilometers", "meters")
NORTH_ARROW_STYLES = ("default", "compass", "compass_rose", "simple")
LAYOUT_ELEMENT_KINDS = ("text", "legend", "scalebar", "north_arrow", "map_frame",
                        "picture", "graphic", "other")
ARCPY_ACTIONS = ("clip", "project", "build_pyramids", "calculate_statistics")

TOKEN_HEADER = "X-Bridge-Token"
AGENT_HEADER = "X-Agent-Name"
STEP_HEADER = "X-Step-Desc"


class ProtocolError(Exception):
    """A request error that maps to one JSON envelope with an HTTP status."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)


class IncompleteRequest(Exception):
    """The byte stream does not yet contain a complete HTTP request."""


@dataclass
class HttpRequest:
    method: str
    path: str
    version: str
    headers: Dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def header(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.headers.get(name.lower(), default)

    def json_object(self) -> Dict[str, Any]:
        if not self.body:
            return {}
        try:
            text = self.body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(400, "INVALID_REQUEST", "request body must be UTF-8 JSON") from exc
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ProtocolError(400, "INVALID_REQUEST", "request body is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ProtocolError(400, "INVALID_REQUEST", "request body must be a JSON object")
        return payload


def header_text(value: Optional[str]) -> Optional[str]:
    """Decode one UTF-8 percent-encoded agent header; malformed escapes stay harmless."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return urllib.parse.unquote(text, encoding="utf-8", errors="replace").strip() or None
    except (TypeError, ValueError):
        return text


def token_matches(provided: Optional[str], expected: Optional[str]) -> bool:
    """Constant-time comparison; an unset expected token disables authentication."""
    if expected is None or expected == "":
        return True
    if provided is None:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def envelope(data: Any = None, elapsed_ms: float = 0.0,
             error: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    return {
        "ok": error is None,
        "api_version": API_VERSION,
        "data": data,
        "error": dict(error) if error is not None else None,
        "elapsed_ms": round(float(elapsed_ms), 3),
    }


def error_envelope(code: str, message: str, elapsed_ms: float = 0.0) -> Dict[str, Any]:
    return envelope(None, elapsed_ms, {"code": code, "message": message})


def json_response(status: int, payload: Mapping[str, Any],
                  extra_headers: Optional[Mapping[str, str]] = None) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
              405: "Method Not Allowed", 413: "Payload Too Large", 500: "Internal Server Error",
              503: "Service Unavailable"}.get(status, "Error")
    lines = [
        "HTTP/1.1 %d %s" % (status, reason),
        "Content-Type: application/json; charset=utf-8",
        "Content-Length: %d" % len(body),
        "Connection: close",
        "Cache-Control: no-store",
    ]
    for key, value in (extra_headers or {}).items():
        lines.append("%s: %s" % (key, value))
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body


class HttpRequestParser:
    """Incremental HTTP/1.1 parser with Content-Length and chunked support."""

    def __init__(self, max_body: int = MAX_BODY_BYTES):
        self._buffer = bytearray()
        self.max_body = int(max_body)
        self._header_end = -1
        self._content_length = -1
        self._chunked = False

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def feed(self, data: bytes) -> None:
        if data:
            self._buffer.extend(data)

    def next_request(self) -> Optional[HttpRequest]:
        if self._header_end < 0:
            marker = self._buffer.find(b"\r\n\r\n")
            if marker < 0:
                if len(self._buffer) > MAX_HEADER_BYTES:
                    raise ProtocolError(413, "INVALID_REQUEST", "HTTP headers exceed 64 KB")
                raise IncompleteRequest()
            if marker > MAX_HEADER_BYTES:
                raise ProtocolError(413, "INVALID_REQUEST", "HTTP headers exceed 64 KB")
            self._header_end = marker + 4
            header_block = bytes(self._buffer[:marker]).decode("iso-8859-1")
            lines = header_block.split("\r\n")
            if not lines or not lines[0]:
                raise ProtocolError(400, "INVALID_REQUEST", "empty HTTP request line")
            parts = lines[0].split()
            if len(parts) != 3:
                raise ProtocolError(400, "INVALID_REQUEST", "malformed HTTP request line")
            method, path, version = parts[0].upper(), parts[1], parts[2]
            if method not in ("GET", "POST"):
                raise ProtocolError(405, "METHOD_NOT_ALLOWED", "only GET and POST are supported")
            if not path.startswith("/"):
                raise ProtocolError(400, "INVALID_REQUEST", "request path must start with /")
            headers: Dict[str, str] = {}
            for line in lines[1:]:
                if not line:
                    continue
                if ":" not in line:
                    raise ProtocolError(400, "INVALID_REQUEST", "malformed HTTP header")
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
            self._chunked = "chunked" in headers.get("transfer-encoding", "").lower()
            self._content_length = -1
            if not self._chunked:
                raw_length = headers.get("content-length", "0")
                try:
                    self._content_length = int(raw_length)
                except (TypeError, ValueError) as exc:
                    raise ProtocolError(400, "INVALID_REQUEST", "invalid Content-Length") from exc
                if self._content_length < 0:
                    raise ProtocolError(400, "INVALID_REQUEST", "invalid Content-Length")
                if self._content_length > self.max_body:
                    raise ProtocolError(413, "PAYLOAD_TOO_LARGE", "request body exceeds 4 MB")
            else:
                self._content_length = -1
            self._request_line = (method, path, version, headers)

        method, path, version, headers = self._request_line
        if self._chunked:
            body = self._read_chunked()
        else:
            if len(self._buffer) < self._header_end + self._content_length:
                raise IncompleteRequest()
            body = bytes(self._buffer[self._header_end:self._header_end + self._content_length])
        return HttpRequest(method=method, path=path, version=version, headers=headers, body=body)

    def _read_chunked(self) -> bytes:
        pos = self._header_end
        out = bytearray()
        while True:
            line_end = self._buffer.find(b"\r\n", pos)
            if line_end < 0:
                raise IncompleteRequest()
            size_line = bytes(self._buffer[pos:line_end]).split(b";", 1)[0].strip()
            try:
                size = int(size_line, 16)
            except ValueError as exc:
                raise ProtocolError(400, "INVALID_REQUEST", "invalid chunk size") from exc
            pos = line_end + 2
            if size == 0:
                # Consume the optional trailers up to the final CRLF.
                trailer_end = self._buffer.find(b"\r\n", pos)
                if trailer_end < 0:
                    raise IncompleteRequest()
                return bytes(out)
            if len(self._buffer) < pos + size + 2:
                raise IncompleteRequest()
            out.extend(self._buffer[pos:pos + size])
            if len(out) > self.max_body:
                raise ProtocolError(413, "PAYLOAD_TOO_LARGE", "request body exceeds 4 MB")
            pos += size
            if self._buffer[pos:pos + 2] != b"\r\n":
                raise ProtocolError(400, "INVALID_REQUEST", "malformed chunk terminator")
            pos += 2


def pro_rect_to_qgis(rect: Sequence[float], page_height_mm: float) -> List[float]:
    """Convert [x, y, w, h] from Pro's bottom-left origin to QGIS's top-left origin."""
    if len(rect) != 4:
        raise ValueError("rect must be [x, y, width, height]")
    x, y, width, height = (float(value) for value in rect)
    if page_height_mm <= 0:
        raise ValueError("page_height_mm must be positive")
    return [x, float(page_height_mm) - (y + height), width, height]


def qgis_rect_to_pro(rect: Sequence[float], page_height_mm: float) -> List[float]:
    """Inverse of :func:`pro_rect_to_qgis`; the transform is its own inverse in Y."""
    if len(rect) != 4:
        raise ValueError("rect must be [x, y, width, height]")
    x, y, width, height = (float(value) for value in rect)
    if page_height_mm <= 0:
        raise ValueError("page_height_mm must be positive")
    return [x, float(page_height_mm) - (y + height), width, height]


# ---------------------------------------------------------------------------------------------
# Request validation (shared by the HTTP layer and the QGIS operation implementation)
# ---------------------------------------------------------------------------------------------

def _object(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise ProtocolError(400, "INVALID_REQUEST", "request body must be a JSON object")
    return body


def _text(body: Mapping[str, Any], key: str, required: bool = False,
          allow_empty: bool = False) -> Optional[str]:
    value = body.get(key)
    if value is None:
        if required:
            raise ProtocolError(400, "INVALID_REQUEST", "%s is required" % key)
        return None
    if not isinstance(value, str):
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be a string" % key)
    if not allow_empty and not value.strip():
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be a non-empty string" % key)
    return value.strip() if not allow_empty else value


def _number(body: Mapping[str, Any], key: str, required: bool = False,
            minimum: Optional[float] = None, maximum: Optional[float] = None) -> Optional[float]:
    value = body.get(key)
    if value is None:
        if required:
            raise ProtocolError(400, "INVALID_REQUEST", "%s is required" % key)
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be a finite number" % key)
    value = float(value)
    if minimum is not None and value < minimum:
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be >= %s" % (key, minimum))
    if maximum is not None and value > maximum:
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be <= %s" % (key, maximum))
    return value


def _integer(body: Mapping[str, Any], key: str, required: bool = False,
             minimum: Optional[int] = None) -> Optional[int]:
    value = body.get(key)
    if value is None:
        if required:
            raise ProtocolError(400, "INVALID_REQUEST", "%s is required" % key)
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be an integer" % key)
    if minimum is not None and value < minimum:
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be >= %d" % (key, minimum))
    return value


def _boolean(body: Mapping[str, Any], key: str, fallback: Optional[bool] = None) -> Optional[bool]:
    value = body.get(key, fallback)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be a boolean" % key)
    return value


def _rgb(value: Any, key: str) -> List[int]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be [r, g, b]" % key)
    out = []
    for channel in value:
        if isinstance(channel, bool) or not isinstance(channel, int) or not 0 <= channel <= 255:
            raise ProtocolError(400, "INVALID_REQUEST", "%s must contain integers in 0..255" % key)
        out.append(channel)
    return out


def _numbers(value: Any, key: str, minimum_length: int = 1) -> List[float]:
    if not isinstance(value, (list, tuple)) or len(value) < minimum_length:
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be an array of %d+ numbers"
                            % (key, minimum_length))
    out = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
            raise ProtocolError(400, "INVALID_REQUEST", "%s must contain only finite numbers" % key)
        out.append(float(item))
    return out


def _rect(value: Any, key: str) -> List[float]:
    rect = _numbers(value, key, 4)
    if len(rect) != 4 or rect[2] <= 0 or rect[3] <= 0:
        raise ProtocolError(400, "INVALID_REQUEST",
                            "%s must be [x, y, width, height] with positive width/height" % key)
    return rect


def _extent(value: Any, key: str) -> List[float]:
    extent = _numbers(value, key, 4)
    if len(extent) != 4 or extent[2] <= extent[0] or extent[3] <= extent[1]:
        raise ProtocolError(400, "INVALID_REQUEST",
                            "%s must be [xmin, ymin, xmax, ymax] with xmax > xmin and ymax > ymin" % key)
    return extent


def _string_array(value: Any, key: str) -> List[str]:
    if not isinstance(value, (list, tuple)):
        raise ProtocolError(400, "INVALID_REQUEST", "%s must be an array of strings" % key)
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ProtocolError(400, "INVALID_REQUEST", "%s must contain non-empty strings" % key)
        out.append(item.strip())
    return out


def validate_style(body: Mapping[str, Any]) -> Dict[str, Any]:
    body = _object(body)
    kind = _text(body, "style_kind", required=True)
    if kind not in STYLE_KINDS:
        raise ProtocolError(400, "INVALID_REQUEST", "style_kind must be one of %s" % ", ".join(STYLE_KINDS))
    result = dict(body)
    result["transparency"] = _number(body, "transparency", maximum=100) or 0.0
    for key in ("fill_alpha", "outline_width_pt", "label_size_pt", "size_pt",
                "hatch_angle_deg", "hatch_separation_pt", "hatch_width_pt",
                "min_value", "max_value", "border_width_pt"):
        if body.get(key) is not None:
            _number(body, key)
    for key in ("outline_rgb", "fill_rgb", "hatch_rgb", "label_color_rgb", "color_rgb"):
        if body.get(key) is not None:
            result[key] = _rgb(body[key], key)
    if body.get("colors") is not None:
        colors = body["colors"]
        if not isinstance(colors, (list, tuple)) or len(colors) < 2:
            raise ProtocolError(400, "INVALID_REQUEST", "colors must contain at least two [r,g,b] entries")
        result["colors"] = [_rgb(color, "colors[]") for color in colors]
    if body.get("marker_style") is not None and body["marker_style"] not in MARKER_STYLES:
        raise ProtocolError(400, "INVALID_REQUEST", "marker_style must be one of %s"
                            % ", ".join(MARKER_STYLES))
    if body.get("blend_mode") is not None and body["blend_mode"] not in BLEND_MODES:
        raise ProtocolError(400, "INVALID_REQUEST", "blend_mode must be one of %s" % ", ".join(BLEND_MODES))
    if body.get("legend_heading") is not None:
        _text(body, "legend_heading")
    return result


_LAYOUT_EDIT_STYLE_FIELDS = (
    "font_name", "font_size_pt", "bold", "italic", "color_rgb", "scalebar_style",
    "scalebar_unit", "scalebar_divisions", "scalebar_subdivisions", "north_arrow_style",
    "legend_title", "legend_title_pt", "legend_item_pt", "legend_columns",
    "legend_show_layer_name", "legend_show_heading", "legend_exclude_layers",
    "patch_width_pt", "patch_height_pt", "graticule_size_pt", "graticule_font",
    "graticule_interval", "graticule_visible",
)


def validate_layout_edit(body: Mapping[str, Any], require_edit: bool = True) -> Dict[str, Any]:
    body = _object(body)
    result = dict(body)
    for key in ("dx_mm", "dy_mm", "x_mm", "y_mm", "width_mm", "height_mm"):
        if body.get(key) is not None:
            _number(body, key)
    for key in ("width_mm", "height_mm"):
        if body.get(key) is not None and float(body[key]) <= 0:
            raise ProtocolError(400, "INVALID_REQUEST", "%s must be positive" % key)
    if body.get("text") is not None and not isinstance(body["text"], str):
        raise ProtocolError(400, "INVALID_REQUEST", "text must be a string")
    _boolean(body, "visible")
    if body.get("color_rgb") is not None:
        result["color_rgb"] = _rgb(body["color_rgb"], "color_rgb")
    for key in ("font_size_pt", "legend_title_pt", "legend_item_pt", "patch_width_pt",
                "patch_height_pt", "graticule_size_pt", "graticule_interval"):
        if body.get(key) is not None:
            _number(body, key, minimum=1e-9)
    for key, minimum in (("scalebar_divisions", 1), ("scalebar_subdivisions", 0),
                         ("legend_columns", 1)):
        if body.get(key) is not None:
            _integer(body, key, minimum=minimum)
    for key in ("bold", "italic", "legend_show_layer_name", "legend_show_heading",
                "graticule_visible"):
        if body.get(key) is not None:
            _boolean(body, key)
    if body.get("scalebar_unit") is not None:
        if body["scalebar_unit"] not in SCALEBAR_UNITS:
            raise ProtocolError(400, "INVALID_REQUEST", "scalebar_unit must be kilometers or meters")
    for key in ("font_name", "scalebar_style", "north_arrow_style", "graticule_font"):
        if body.get(key) is not None:
            _text(body, key)
    if body.get("legend_title") is not None:
        if not isinstance(body["legend_title"], str):
            raise ProtocolError(400, "INVALID_REQUEST", "legend_title must be a string")
    if body.get("legend_exclude_layers") is not None:
        result["legend_exclude_layers"] = _string_array(body["legend_exclude_layers"],
                                                         "legend_exclude_layers")
    if require_edit and not any(key != "include_background" for key in result):
        raise ProtocolError(400, "INVALID_REQUEST",
                            "at least one position, text, visibility or style field is required")
    return result


def validate_batch_edits(body: Mapping[str, Any]) -> Dict[str, Any]:
    body = _object(body)
    layout_name = _text(body, "layout_name", required=True)
    edits = body.get("edits")
    if not isinstance(edits, (list, tuple)) or not edits:
        raise ProtocolError(400, "INVALID_REQUEST", "edits must be a non-empty array")
    cleaned = []
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise ProtocolError(400, "INVALID_REQUEST", "edits[%d] must be an object" % index)
        selectors = [key for key in ("element_name", "element_names", "match_kind")
                     if edit.get(key) is not None]
        if len(selectors) != 1:
            raise ProtocolError(400, "INVALID_REQUEST",
                                "edits[%d] needs exactly one of element_name, element_names or match_kind" % index)
        if edit.get("match_kind") is None and (edit.get("match_prefix") is not None
                                                or edit.get("match_suffix") is not None):
            raise ProtocolError(400, "INVALID_REQUEST",
                                "edits[%d].match_prefix/suffix require match_kind" % index)
        if edit.get("match_kind") is not None and edit["match_kind"] not in LAYOUT_ELEMENT_KINDS:
            raise ProtocolError(400, "INVALID_REQUEST",
                                "edits[%d].match_kind is not a supported element kind" % index)
        if edit.get("element_names") is not None:
            edit = dict(edit)
            edit["element_names"] = _string_array(edit["element_names"], "element_names")
        cleaned.append(validate_layout_edit(edit))
    return {"layout_name": layout_name, "edits": cleaned}


def validate_request(path: str, body: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Validate one endpoint body; returns the normalised payload (or raises ProtocolError)."""
    body = _object(body or {})
    if path in ("/health", "/status"):
        return {}
    if path == "/project/ensure":
        result = dict(body)
        for key in ("create_if_missing", "switch_project"):
            if body.get(key) is not None:
                _boolean(body, key)
        if body.get("aprx_path") is not None:
            _text(body, "aprx_path")
        return result
    if path == "/project/save":
        return {}
    if path == "/map/create":
        name = _text(body, "name", required=True)
        basemap = body.get("basemap", "none")
        if basemap is None:
            basemap = "none"
        if basemap not in BASEMAP_KINDS:
            raise ProtocolError(400, "INVALID_REQUEST", "basemap must be one of %s"
                                % ", ".join(BASEMAP_KINDS))
        return {"name": name, "clear_default_basemaps": _boolean(body, "clear_default_basemaps", True),
                "basemap": basemap}
    if path == "/map/add_layer":
        result = {
            "map_name": _text(body, "map_name", required=True),
            "data_path": _text(body, "data_path", required=True),
            "layer_name": _text(body, "layer_name"),
            "visible": _boolean(body, "visible", True),
            "position": body.get("position", "top"),
            "transparency": _number(body, "transparency", maximum=100) or 0.0,
        }
        if result["position"] not in LAYER_POSITIONS:
            raise ProtocolError(400, "INVALID_REQUEST", "position must be top or bottom")
        if body.get("blend_mode") is not None and body["blend_mode"] not in BLEND_MODES:
            raise ProtocolError(400, "INVALID_REQUEST", "blend_mode must be one of %s"
                                % ", ".join(BLEND_MODES))
        return result
    if path == "/layer/style":
        return validate_style(body)
    if path == "/layout/create":
        return {"name": _text(body, "name", required=True),
                "width_mm": _number(body, "width_mm", minimum=1e-6) or 420.0,
                "height_mm": _number(body, "height_mm", minimum=1e-6) or 297.0,
                "open_view": _boolean(body, "open_view", True),
                "template_pagx": _text(body, "template_pagx")}
    if path in ("/layout/assemble_academic", "/layout/assemble_multipanel"):
        # Layout assembly validation is delegated to the operation, which knows page geometry.
        return dict(body)
    if path == "/layout/add_picture":
        return {"layout_name": _text(body, "layout_name", required=True),
                "image_path": _text(body, "image_path", required=True),
                "rect": _rect(body.get("rect"), "rect"),
                "name": _text(body, "name") or "picture"}
    if path == "/layout/inspect":
        return {"layout_name": _text(body, "layout_name")}
    if path == "/layout/tweak_element":
        return {"layout_name": _text(body, "layout_name", required=True),
                "element_name": _text(body, "element_name", required=True),
                "edit": validate_layout_edit(body)}
    if path == "/layout/batch_tweak":
        return validate_batch_edits(body)
    if path == "/layout/export":
        result = {"layout_name": _text(body, "layout_name", required=True),
                  "output_path": _text(body, "output_path", required=True),
                  "dpi": _number(body, "dpi", minimum=1e-6) or 300.0}
        return result
    if path == "/layout/save_template":
        return {"layout_name": _text(body, "layout_name", required=True),
                "output_path": _text(body, "output_path", required=True)}
    if path == "/arcpy/run":
        action = _text(body, "action", required=True)
        if action not in ARCPY_ACTIONS:
            raise ProtocolError(400, "INVALID_REQUEST", "action must be one of %s"
                                % ", ".join(ARCPY_ACTIONS))
        params = body.get("params", {})
        if not isinstance(params, dict):
            raise ProtocolError(400, "INVALID_REQUEST", "params must be an object")
        return {"action": action, "params": params}
    raise ProtocolError(404, "NOT_FOUND", "Unknown endpoint %s" % path)


def validate_http_request(request: HttpRequest, expected_token: Optional[str] = None) -> Dict[str, Any]:
    if not token_matches(request.header(TOKEN_HEADER), expected_token):
        raise ProtocolError(401, "AUTH_FAILED", "missing or invalid X-Bridge-Token")
    path = request.path.split("?", 1)[0]
    if request.method == "GET":
        if path not in GET_ENDPOINTS:
            raise ProtocolError(404, "NOT_FOUND", "Unknown endpoint %s" % path)
        return {}
    if request.method == "POST":
        if path not in POST_ENDPOINTS:
            raise ProtocolError(404, "NOT_FOUND", "Unknown endpoint %s" % path)
        return validate_request(path, request.json_object())
    raise ProtocolError(405, "METHOD_NOT_ALLOWED", "Unsupported HTTP method %s" % request.method)


def now_ms(started: float) -> float:
    return max(0.0, (time.perf_counter() - started) * 1000.0)
