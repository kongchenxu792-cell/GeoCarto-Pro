using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using ArcGIS.Core.CIM;
using ArcGIS.Core.Geometry;
using ArcGIS.Desktop.Core;
using ArcGIS.Desktop.Layouts;
using ArcGIS.Desktop.Mapping;

namespace GeoCartoBridge
{
    /// <summary>
    /// Request of <c>POST /layout/assemble_academic</c>, validated completely before any ArcGIS Pro
    /// object is touched (every violation is a 400 INVALID_REQUEST).
    /// </summary>
    public sealed class AcademicLayoutOptions
    {
        public const double DefaultFrameX = 25.8;
        public const double DefaultFrameY = 22.8;
        public const double DefaultFrameWidth = 368.4;
        public const double DefaultFrameHeight = 242.4;

        public string LayoutName { get; private set; } = string.Empty;
        public string MapName { get; private set; } = string.Empty;
        public string? LocatorMapName { get; private set; }
        public string? SouthSeaMapName { get; private set; }
        public double[]? SouthSeaRect { get; private set; }
        public string NorthArrowStyle { get; private set; } = "default";
        public List<double[][]> ConnectorLines { get; } = new();
        public bool English { get; private set; }
        public string Font { get; private set; } = string.Empty;
        public string LatinFont { get; private set; } = string.Empty;
        public string Title { get; private set; } = string.Empty;
        public string? LegendTitle { get; private set; }
        public string? SourceNote { get; private set; }
        public string? CrsNote { get; private set; }
        public double[] FrameRect { get; private set; } = { DefaultFrameX, DefaultFrameY, DefaultFrameWidth, DefaultFrameHeight };
        public double[]? DataExtent { get; private set; }
        public Dictionary<string, double[]> Placements { get; } = new(StringComparer.Ordinal);
        public bool DoubleNeatline { get; private set; } = true;
        public bool Graticule { get; private set; } = true;
        public bool OpenView { get; private set; } = true;
        /// <summary>Delete the layout's existing elements before assembling (default true).</summary>
        public bool ClearExisting { get; private set; } = true;

        // ---- template_style (all optional, scientific-journal defaults) --------------------------
        public string ScalebarUnit { get; private set; } = "kilometers";
        public int ScalebarDivisions { get; private set; } = 4;
        public int ScalebarSubdivisions { get; private set; } = 2;
        public bool LegendShowLayerName { get; private set; }
        public bool LegendShowHeading { get; private set; }
        public double LegendTitlePt { get; private set; } = 11.0;
        public double LegendItemPt { get; private set; } = 9.0;
        /// <summary>Explicit legend column count; null keeps the native single-column layout.</summary>
        public int? LegendColumns { get; private set; }
        /// <summary>Layer names explicitly removed from the legend (basemaps are always filtered).</summary>
        public List<string> LegendExcludeLayers { get; } = new();
        /// <summary>Optional locator camera extent [xmin, ymin, xmax, ymax].</summary>
        public double[]? LocatorExtent { get; private set; }
        /// <summary>Optional locator card fill; defaults to a pale academic ocean blue.</summary>
        public int[]? LocatorBackgroundRgb { get; private set; }
        public string GraticuleStyle { get; private set; } = "grid";
        public double NoteOffsetMm { get; private set; } = 11.0;
        public double TitlePt { get; private set; } = 22.0;
        public double TitleOffsetMm { get; private set; } = 12.0;
        public double NeatlineOuterPt { get; private set; } = 1.2;
        public double NeatlineInnerPt { get; private set; } = 0.35;
        public double NeatlineGapMm { get; private set; } = 1.8;
        public bool HasTemplateStyle { get; private set; }

        /// <summary>Title font: the Latin font in English mode, the Chinese font otherwise.</summary>
        public string TitleFont => English ? LatinFont : Font;

        /// <summary>Legend title: the request value, else "Legend" / "图 例".</summary>
        public string EffectiveLegendTitle =>
            string.IsNullOrWhiteSpace(LegendTitle) ? (English ? "Legend" : "图 例") : LegendTitle!.Trim();

        public static AcademicLayoutOptions Parse(JsonElement body)
        {
            var options = new AcademicLayoutOptions
            {
                LayoutName = BridgeBody.RequiredText(body, "layout_name"),
                MapName = BridgeBody.RequiredText(body, "map_name"),
                Title = BridgeBody.RequiredText(body, "title"),
                LocatorMapName = BridgeBody.OptionalText(body, "locator_map_name"),
                SouthSeaMapName = BridgeBody.OptionalText(body, "south_sea_map_name"),
                NorthArrowStyle = BridgeBody.TextChoice(body, "north_arrow_style", BridgeContract.NorthArrowStyles, "default"),
                English = BridgeBody.Boolean(body, "english", false),
                DoubleNeatline = BridgeBody.Boolean(body, "double_neatline", true),
                Graticule = BridgeBody.Boolean(body, "graticule", true),
                OpenView = BridgeBody.Boolean(body, "open_view", true),
                ClearExisting = BridgeBody.Boolean(body, "clear_existing", true),
                LegendTitle = BridgeBody.OptionalText(body, "legend_title"),
                SourceNote = BridgeBody.OptionalText(body, "source_note"),
                CrsNote = BridgeBody.OptionalText(body, "crs_note"),
            };
            var font = BridgeBody.OptionalText(body, "font");
            var latin = BridgeBody.OptionalText(body, "latin_font");
            options.Font = string.IsNullOrWhiteSpace(font) ? (options.English ? "Times New Roman" : "SimSun") : font!.Trim();
            options.LatinFont = string.IsNullOrWhiteSpace(latin) ? "Times New Roman" : latin!.Trim();
            if (options.LocatorMapName != null && options.LocatorMapName.Trim().Length == 0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "locator_map_name must be a non-empty string or null");
            }
            options.LocatorMapName = options.LocatorMapName?.Trim();
            options.SouthSeaMapName = string.IsNullOrWhiteSpace(options.SouthSeaMapName) ? null : options.SouthSeaMapName!.Trim();
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("locator_background_rgb", out var locatorBg)
                && locatorBg.ValueKind != JsonValueKind.Null)
            {
                options.LocatorBackgroundRgb = BridgeBody.Rgb(body, "locator_background_rgb", new[] { 222, 236, 247 });
            }
            else if (options.LocatorMapName != null)
            {
                options.LocatorBackgroundRgb = new[] { 222, 236, 247 };
            }
            var locatorExtent = BridgeBody.NumberArray(body, "locator_extent", false);
            if (locatorExtent.Count > 0)
            {
                if (locatorExtent.Count != 4 || !(locatorExtent[2] > locatorExtent[0])
                    || !(locatorExtent[3] > locatorExtent[1]))
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "locator_extent must be [xmin, ymin, xmax, ymax] with xmax > xmin and ymax > ymin");
                }
                options.LocatorExtent = locatorExtent.ToArray();
            }
            var excludes = BridgeBody.OptionalTextArray(body, "legend_exclude_layers");
            if (excludes != null)
            {
                options.LegendExcludeLayers.AddRange(excludes);
            }
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("legend_columns", out var columnsProp)
                && columnsProp.ValueKind != JsonValueKind.Null)
            {
                options.LegendColumns = BridgeBody.Integer(body, "legend_columns", 0, 1);
            }
            var seaRect = BridgeBody.Rect(body, "south_sea_rect", Array.Empty<double>());
            if (seaRect.Length == 4)
            {
                options.SouthSeaRect = seaRect;
            }
            MultipanelLayoutOptions.ParseConnectorLines(body, options.ConnectorLines);
            options.FrameRect = BridgeBody.Rect(body, "frame_rect", options.FrameRect);
            var extent = BridgeBody.NumberArray(body, "data_extent", false);
            if (extent.Count > 0)
            {
                if (extent.Count != 4 || !(extent[2] > extent[0]) || !(extent[3] > extent[1]))
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "data_extent must be [xmin, ymin, xmax, ymax] with xmax > xmin and ymax > ymin");
                }
                options.DataExtent = extent.ToArray();
            }
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("placements", out var placements)
                && placements.ValueKind == JsonValueKind.Object)
            {
                foreach (var placement in placements.EnumerateObject())
                {
                    if (placement.Value.ValueKind != JsonValueKind.Object)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "placements." + placement.Name + " must be an object with a rect");
                    }
                    options.Placements[placement.Name] =
                        BridgeBody.Rect(placement.Value, "rect", Array.Empty<double>());
                    if (options.Placements[placement.Name].Length != 4)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "placements." + placement.Name + ".rect must be [x, y, width, height]");
                    }
                    options.Placements[placement.Name] = SafeOuterPlacement(
                        options.Placements[placement.Name], options.FrameRect, options.Graticule);
                }
            }
            ApplyTemplateStyle(options, BridgeBody.OptionalObject(body, "template_style"));
            return options;
        }

        /// <summary>
        /// Keep an outside legend/locator at least 15 mm away from the frame so it never sits on the
        /// graticule degree labels.  Inset placements are left untouched.
        /// </summary>
        private static double[] SafeOuterPlacement(double[] rect, double[] frame, bool graticule)
        {
            if (!graticule)
            {
                return rect;
            }
            const double clearance = 15.0;
            var result = new[] { rect[0], rect[1], rect[2], rect[3] };
            var frameRight = frame[0] + frame[2];
            var frameTop = frame[1] + frame[3];
            if (result[0] >= frameRight && result[0] - frameRight < clearance)
            {
                result[0] = frameRight + clearance;
            }
            else if (result[0] + result[2] <= frame[0] && frame[0] - (result[0] + result[2]) < clearance)
            {
                result[0] = frame[0] - clearance - result[2];
            }
            if (result[1] >= frameTop && result[1] - frameTop < clearance)
            {
                result[1] = frameTop + clearance;
            }
            else if (result[1] + result[3] <= frame[1] && frame[1] - (result[1] + result[3]) < clearance)
            {
                result[1] = frame[1] - clearance - result[3];
            }
            return result;
        }

        /// <summary>
        /// Parse and validate the optional <c>template_style</c> object.  Every key is optional; an
        /// unknown or out-of-range value is a 400 INVALID_REQUEST, exactly like the other fields.
        /// </summary>
        private static void ApplyTemplateStyle(AcademicLayoutOptions options, JsonElement? templateStyle)
        {
            if (!templateStyle.HasValue)
            {
                return;
            }
            var style = templateStyle.Value;
            options.HasTemplateStyle = true;
            options.ScalebarUnit = BridgeBody.TextChoice(style, "scalebar_unit", BridgeContract.ScalebarUnits,
                                                         options.ScalebarUnit);
            options.ScalebarDivisions = BridgeBody.Integer(style, "scalebar_divisions", options.ScalebarDivisions, 1);
            options.ScalebarSubdivisions = BridgeBody.Integer(style, "scalebar_subdivisions",
                                                              options.ScalebarSubdivisions, 0);
            options.LegendShowLayerName = BridgeBody.Boolean(style, "legend_show_layer_name",
                                                             options.LegendShowLayerName);
            options.LegendShowHeading = BridgeBody.Boolean(style, "legend_show_heading", options.LegendShowHeading);
            options.LegendTitlePt = BridgeBody.PositiveNumber(style, "legend_title_pt", options.LegendTitlePt);
            options.LegendItemPt = BridgeBody.PositiveNumber(style, "legend_item_pt", options.LegendItemPt);
            options.GraticuleStyle = BridgeBody.TextChoice(style, "graticule_style", BridgeContract.GraticuleStyles,
                                                           options.GraticuleStyle);
            options.NoteOffsetMm = BridgeBody.PositiveNumber(style, "note_offset_mm", options.NoteOffsetMm);
            options.TitlePt = BridgeBody.PositiveNumber(style, "title_pt", options.TitlePt);
            options.TitleOffsetMm = BridgeBody.PositiveNumber(style, "title_offset_mm", options.TitleOffsetMm);
            options.NeatlineOuterPt = BridgeBody.PositiveNumber(style, "neatline_outer_pt", options.NeatlineOuterPt);
            options.NeatlineInnerPt = BridgeBody.PositiveNumber(style, "neatline_inner_pt", options.NeatlineInnerPt);
            options.NeatlineGapMm = BridgeBody.PositiveNumber(style, "neatline_gap_mm", options.NeatlineGapMm);
        }
    }

    /// <summary>What <see cref="AcademicLayoutBuilder.Assemble"/> created and which decorations failed.</summary>
    public sealed class AcademicLayoutResult
    {
        public AcademicLayoutResult()
        {
            Created = new List<string>();
            Warnings = new List<string>();
        }

        public List<string> Created { get; }
        public List<string> Warnings { get; }
        public string MapFrameName { get; set; } = string.Empty;
    }

    /// <summary>
    /// Builds the native, mouse-editable academic layout elements of <c>POST /layout/assemble_academic</c>
    /// on an existing <see cref="Layout"/>: neatlines, map frame with camera and graticule, title,
    /// source / CRS notes, legend, scale bar, north arrow and an optional locator map.
    /// Every decoration is created in its own try/catch: a missing Chinese/English style item or an
    /// unsupported surround turns into a warning, never into a failed assembly.  Every call must run
    /// inside <c>QueuedTask.Run</c>.
    /// </summary>
    internal static class AcademicLayoutBuilder
    {
        private static readonly int[] Ink = { 25, 25, 25 };

        public static AcademicLayoutResult Assemble(Layout layout, Map map, Map? locatorMap,
                                                    AcademicLayoutOptions options)
        {
            var result = new AcademicLayoutResult();
            var frame = options.FrameRect;
            var frameEnvelope = Rect(frame[0], frame[1], frame[2], frame[3]);

            // 1) double neatline (outside the frame) + thin inner border on the frame itself
            if (options.DoubleNeatline)
            {
                Guarded(result, "neatline_outer", () =>
                {
                    var outer = Expand(frame, options.NeatlineGapMm);
                    AddRectangle(layout, outer, LineOnly(options.NeatlineOuterPt), "neatline_outer");
                    result.Created.Add("neatline_outer");
                });
                Guarded(result, "neatline_inner", () =>
                {
                    AddRectangle(layout, Expand(frame, options.NeatlineGapMm * 0.5),
                                 LineOnly(options.NeatlineInnerPt), "neatline_inner");
                    result.Created.Add("neatline_inner");
                });
            }
            Guarded(result, "map_frame_border", () =>
            {
                AddRectangle(layout, frameEnvelope, LineOnly(0.4), "map_frame_border");
                result.Created.Add("map_frame_border");
            });

            // 2) map frame with camera and graticule
            MapFrame? mapFrame = null;
            Guarded(result, "map_frame", () =>
            {
                mapFrame = ElementFactory.Instance.CreateMapFrameElement(layout, frameEnvelope, map, "map_frame");
                if (mapFrame == null)
                {
                    throw new InvalidOperationException("the map frame could not be created");
                }
                result.MapFrameName = mapFrame.Name;
                result.Created.Add("map_frame");
                try
                {
                    var camera = CameraEnvelope(map, options);
                    if (camera != null)
                    {
                        mapFrame.SetCamera(camera);
                    }
                    else
                    {
                        result.Warnings.Add("map_frame camera: map has no valid extent");
                    }
                }
                catch (Exception ex)
                {
                    result.Warnings.Add("map_frame camera: " + ex.Message);
                }
            });
            if (mapFrame != null && options.Graticule && options.GraticuleStyle != "none")
            {
                Guarded(result, "graticule", () =>
                {
                    var style = FindStyle();
                    var grids = SearchItem(style, StyleHelper.SearchGrids,
                                           "黑色水平标注经纬网", "Black Horizontal Label Graticule",
                                           "Graticule", "Graticule 2", "经纬网", "");
                    if (grids == null)
                    {
                        throw new InvalidOperationException("no graticule style item was found");
                    }
                    mapFrame!.AddGrid(grids);
                    ApplyGraticuleStyle(mapFrame, options);
                    result.Created.Add("graticule");
                });
            }

            // 3) title
            Guarded(result, "title", () =>
            {
                AddText(layout, "title", options.Title, frame[0] + frame[2] / 2.0,
                        frame[1] + frame[3] + options.TitleOffsetMm,
                        options.TitlePt, bold: true, options.TitleFont, HorizontalAlignment.Center);
                result.Created.Add("title");
            });

            // 4) source and CRS notes under the frame (the default 11 mm clears the graticule labels)
            if (!string.IsNullOrWhiteSpace(options.SourceNote))
            {
                Guarded(result, "source_note", () =>
                {
                    AddText(layout, "source_note", options.SourceNote!, frame[0], frame[1] - options.NoteOffsetMm,
                            9.5, bold: false, options.TitleFont, HorizontalAlignment.Left);
                    result.Created.Add("source_note");
                });
            }
            if (!string.IsNullOrWhiteSpace(options.CrsNote))
            {
                Guarded(result, "crs_note", () =>
                {
                    AddText(layout, "crs_note", options.CrsNote!, frame[0] + frame[2], frame[1] - options.NoteOffsetMm,
                            9.5, bold: false, options.TitleFont, HorizontalAlignment.Right);
                    result.Created.Add("crs_note");
                });
            }

            // 5) legend (padded single-column journal card)
            if (mapFrame != null)
            {
                var legendRect = Placement(options, "legend");
                if (legendRect != null)
                {
                    Guarded(result, "legend_background", () => AddWhiteBox(layout, legendRect!, "legend_background", result));
                    Guarded(result, "legend", () =>
                    {
                        var item = SearchItem(FindStyle(), StyleHelper.SearchLegends, "Legend", "图例", "");
                        if (item == null)
                        {
                            throw new InvalidOperationException("no legend style item was found");
                        }
                        var innerLegend = InsetRect(legendRect!, 4.0, 3.5, 4.0, 3.5);
                        var surround = ElementFactory.Instance.CreateMapSurroundElement(
                            layout, Rect(innerLegend), new LegendInfo { MapFrameName = mapFrame.Name, LegendStyleItem = item },
                            "legend");
                        if (surround == null)
                        {
                            throw new InvalidOperationException("the legend element could not be created");
                        }
                        ApplyLegendDefinition(surround, options, result, legendRect);
                        FitLegendBackground(layout, surround, result);
                        result.Created.Add("legend");
                    });
                }
            }

            // 6) scale bar (crisp alternating metric bar inside padded white card)
            if (mapFrame != null)
            {
                var barRect = Placement(options, "scalebar");
                if (barRect != null)
                {
                    Guarded(result, "scalebar_background", () => AddWhiteBox(layout, barRect!, "scalebar_background", result));
                    Guarded(result, "scalebar", () =>
                    {
                        var item = SearchItem(FindStyle(), StyleHelper.SearchScaleBars,
                                              "公制黑白相间比例尺 1", "Alternating Scale Bar 1 Metric",
                                              "Scale Bar", "比例尺", "");
                        if (item == null)
                        {
                            throw new InvalidOperationException("no scale bar style item was found");
                        }
                        var innerBar = InsetRect(barRect!, 5.0, 2.5, 5.0, 2.5);
                        var surround = ElementFactory.Instance.CreateMapSurroundElement(
                            layout, Rect(innerBar), new ScaleBarInfo { MapFrameName = mapFrame.Name, ScaleBarStyleItem = item },
                            "scalebar");
                        if (surround == null)
                        {
                            throw new InvalidOperationException("the scale bar element could not be created");
                        }
                        ApplyScaleBarDefinition(surround, options, result);
                        result.Created.Add("scalebar");
                    });
                }
            }

            // 7) north arrow (sharp borderless arrow, configurable style)
            if (mapFrame != null)
            {
                var arrowRect = Placement(options, "north_arrow");
                if (arrowRect != null)
                {
                    Guarded(result, "north_arrow", () =>
                    {
                        var item = SearchItem(FindStyle(), StyleHelper.SearchNorthArrows,
                                             NorthArrowKeywords(options.NorthArrowStyle));
                        if (item == null)
                        {
                            throw new InvalidOperationException("no north arrow style item was found");
                        }
                        var surround = ElementFactory.Instance.CreateMapSurroundElement(
                            layout, Rect(arrowRect!), new NorthArrowInfo { MapFrameName = mapFrame.Name, NorthArrowStyleItem = item },
                            "north_arrow");
                        if (surround == null)
                        {
                            throw new InvalidOperationException("the north arrow element could not be created");
                        }
                        result.Created.Add("north_arrow");
                    });
                }
            }

            // 8) optional locator map (crisp white card, borderless inset frame, auto-zoomed full extent)
            var locatorRect = Placement(options, "locator");
            if (locatorRect != null && locatorMap != null)
            {
                Guarded(result, "locator_background", () => AddColoredBox(
                    layout, locatorRect!, options.LocatorBackgroundRgb ?? new[] { 255, 255, 255 },
                    "locator_background", result));
                Guarded(result, "locator_frame", () =>
                {
                    var innerLoc = InsetRect(locatorRect!, 2.0, 2.0, 2.0, 9.5);
                    var locator = ElementFactory.Instance.CreateMapFrameElement(layout, Rect(innerLoc), locatorMap,
                                                                               "locator_frame");
                    if (locator == null)
                    {
                        throw new InvalidOperationException("the locator map frame could not be created");
                    }
                    try
                    {
                        if (locator.GetDefinition() is CIMMapFrame locCim
                            && locCim.GraphicFrame is CIMGraphicFrame gf
                            && gf.BorderSymbol?.Symbol is CIMMultiLayerSymbol borderSym
                            && borderSym.SymbolLayers != null)
                        {
                            foreach (var sl in borderSym.SymbolLayers)
                            {
                                if (sl is CIMSolidStroke stroke)
                                {
                                    stroke.Width = 0.0;
                                    stroke.Enable = false;
                                }
                            }
                            locator.SetDefinition(locCim);
                        }
                        var locExtent = options.LocatorExtent != null
                            ? Rect(options.LocatorExtent)
                            : FullExtentWithPadding(locatorMap, 0.03);
                        if (locExtent != null)
                        {
                            locator.SetCamera(locExtent);
                        }
                    }
                    catch (Exception ex)
                    {
                        result.Warnings.Add("locator_frame camera: " + ex.Message);
                    }
                    result.Created.Add("locator_frame");
                });
                Guarded(result, "locator_title", () =>
                {
                    AddText(layout, "locator_title", options.English ? "Location" : "区位示意图",
                            locatorRect![0] + locatorRect[2] / 2.0, locatorRect[1] + locatorRect[3] - 4.8, 10.5,
                            bold: true, options.TitleFont, HorizontalAlignment.Center);
                    result.Created.Add("locator_title");
                });
            }

            // 9) optional South China Sea inset + connector lines
            if (!string.IsNullOrWhiteSpace(options.SouthSeaMapName))
            {
                var project = Project.Current;
                var seaMap = project?.GetItems<MapProjectItem>()
                    .FirstOrDefault(i => i.Name == options.SouthSeaMapName)?.GetMap();
                if (seaMap == null)
                {
                    result.Warnings.Add("south_sea_map: map '" + options.SouthSeaMapName + "' does not exist");
                }
                else
                {
                    var seaRect = options.SouthSeaRect
                                  ?? new[] { frame[0] + frame[2] - 32.0, frame[1] + 4.0, 28.0, 34.0 };
                    Guarded(result, "south_sea_background", () => AddWhiteBox(layout, seaRect, "south_sea_background", result));
                    Guarded(result, "south_sea_frame", () =>
                    {
                        var innerSea = InsetRect(seaRect, 1.0, 1.0, 1.0, 1.0);
                        var seaFrame = ElementFactory.Instance.CreateMapFrameElement(layout, Rect(innerSea), seaMap, "south_sea_frame");
                        var seaExtent = FullExtentWithPadding(seaMap, 0.06);
                        if (seaFrame != null && seaExtent != null)
                        {
                            seaFrame.SetCamera(seaExtent);
                        }
                        result.Created.Add("south_sea_frame");
                    });
                }
            }
            for (var ci = 0; ci < options.ConnectorLines.Count; ci++)
            {
                var pts = options.ConnectorLines[ci];
                var cName = "connector_" + (ci + 1);
                Guarded(result, cName, () =>
                {
                    var mapPts = pts.Select(p => MapPointBuilderEx.CreateMapPoint(new Coordinate2D(p[0], p[1]))).ToList();
                    var poly = PolylineBuilderEx.CreatePolyline(mapPts);
                    var stroke = SymbolFactory.Instance.ConstructLineSymbol(Rgb(new[] { 55, 55, 55 }), 0.9, SimpleLineStyle.Solid);
                    ElementFactory.Instance.CreateGraphicElement(layout, poly, stroke, cName);
                    result.Created.Add(cName);
                });
            }

            SuppressServiceLayerCredits(layout, layout.GetPage().Width, result);
            return result;
        }

        /// <summary>
        /// Redirects ArcGIS Pro's per-MapFrame Esri "Service Layer Credits" watermark to a single
        /// off-page dynamic text element so multi-panel and academic basemaps stay publication-clean
        /// (credits are already consolidated into <c>source_note</c> / <c>crs_note</c>).
        /// </summary>
        internal static void SuppressServiceLayerCredits(Layout layout, double pageW, AcademicLayoutResult result)
        {
            Guarded(result, "service_layer_credits", () =>
            {
                const string creditsTag =
                    "<dyn type=\"layout\" property=\"serviceLayerCredits\" separator=\"\\n\" "
                    + "showLayerNames=\"False\" layerNameSeparator=\": \"/>";
                var transparent = new CIMRGBColor { Values = new[] { 255.0, 255.0, 255.0, 0.0 } };
                var sym = SymbolFactory.Instance.ConstructTextSymbol(transparent, 1.0, "Arial", "Regular");
                var pt = MapPointBuilderEx.CreateMapPoint(new Coordinate2D(pageW + 25.0, -25.0));
                ElementFactory.Instance.CreateTextGraphicElement(
                    layout, TextType.PointText, pt, sym, creditsTag, "service_layer_credits");
                result.Created.Add("service_layer_credits");
            });
        }

        // ------------------------------------------------------------------ helpers ----------
        private static void Guarded(AcademicLayoutResult result, string step, Action action)
        {
            try
            {
                action();
            }
            catch (Exception ex)
            {
                result.Warnings.Add(step + ": " + ex.Message);
            }
        }

        private static double[]? Placement(AcademicLayoutOptions options, string name)
        {
            return options.Placements.TryGetValue(name, out var rect) && rect.Length == 4 ? rect : null;
        }

        private static double[] Expand(double[] rect, double amount)
        {
            return new[] { rect[0] - amount, rect[1] - amount, rect[2] + 2 * amount, rect[3] + 2 * amount };
        }

        private static double[] InsetRect(double[] rect, double left, double bottom, double right, double top)
        {
            var width = Math.Max(4.0, rect[2] - left - right);
            var height = Math.Max(4.0, rect[3] - bottom - top);
            return new[] { rect[0] + left, rect[1] + bottom, width, height };
        }

        private static Envelope Rect(double x, double y, double width, double height)
        {
            return EnvelopeBuilderEx.CreateEnvelope(x, y, x + width, y + height);
        }

        private static Envelope Rect(double[] rect)
        {
            return Rect(rect[0], rect[1], rect[2], rect[3]);
        }

        private static CIMRGBColor Rgb(int[] rgb, double alpha = 100.0)
        {
            return new CIMRGBColor { Values = new[] { (double)rgb[0], rgb[1], rgb[2], alpha } };
        }

        private static CIMPolygonSymbol LineOnly(double width)
        {
            return Outline(new CIMRGBColor { Values = new[] { 0.0, 0.0, 0.0, 0.0 } }, Ink, width);
        }

        private static CIMPolygonSymbol WhiteBox()
        {
            return Outline(new CIMRGBColor { Values = new[] { 255.0, 255.0, 255.0, 95.0 } }, new[] { 60, 60, 60 }, 0.65);
        }

        /// <summary>Polygon symbol with a fill colour and a solid outline of the given width.</summary>
        private static CIMPolygonSymbol Outline(CIMColor fill, int[] outlineRgb, double width)
        {
            return new CIMPolygonSymbol
            {
                SymbolLayers = new CIMSymbolLayer[]
                {
                    new CIMSolidFill { Color = fill, Enable = true },
                    new CIMSolidStroke { Color = Rgb(outlineRgb), Width = width, Enable = true },
                },
            };
        }

        private static void AddRectangle(Layout layout, double[] rect, CIMPolygonSymbol symbol, string name)
        {
            ElementFactory.Instance.CreateGraphicElement(layout, Rect(rect), symbol, name);
        }

        private static void AddRectangle(Layout layout, Envelope envelope, CIMPolygonSymbol symbol, string name)
        {
            ElementFactory.Instance.CreateGraphicElement(layout, envelope, symbol, name);
        }

        private static void AddWhiteBox(Layout layout, double[] rect, string name, AcademicLayoutResult result)
        {
            AddRectangle(layout, rect, WhiteBox(), name);
            result.Created.Add(name);
        }

        private static void AddColoredBox(Layout layout, double[] rect, int[] rgb, string name,
                                          AcademicLayoutResult result)
        {
            var fill = new CIMRGBColor { Values = new[] { (double)rgb[0], rgb[1], rgb[2], 100.0 } };
            AddRectangle(layout, rect, Outline(fill, new[] { 60, 60, 60 }, 0.65), name);
            result.Created.Add(name);
        }

        private static CIMTextSymbol TextSymbol(double size, bool bold, string fontFamily,
                                                HorizontalAlignment alignment)
        {
            var symbol = SymbolFactory.Instance.ConstructTextSymbol(Rgb(Ink), size, fontFamily,
                                                                   bold ? "Bold" : "Regular");
            symbol.HorizontalAlignment = alignment;
            return symbol;
        }

        private static void AddText(Layout layout, string name, string text, double x, double y, double size,
                                    bool bold, string fontFamily, HorizontalAlignment alignment)
        {
            var point = MapPointBuilderEx.CreateMapPoint(new Coordinate2D(x, y));
            ElementFactory.Instance.CreateTextGraphicElement(layout, TextType.PointText, point,
                                                            TextSymbol(size, bold, fontFamily, alignment), text, name);
        }

        private static Envelope? CameraEnvelope(Map map, AcademicLayoutOptions options)
        {
            if (options.DataExtent != null)
            {
                var extent = options.DataExtent;
                return EnvelopeBuilderEx.CreateEnvelope(extent[0], extent[1], extent[2], extent[3],
                                                        map.SpatialReference);
            }
            var full = map.CalculateFullExtent();
            if (full == null || full.IsEmpty || full.Width <= 0 || full.Height <= 0)
            {
                return null;
            }
            var dx = full.Width * 0.04;                 // 4 % on every side == 8 % padding overall
            var dy = full.Height * 0.04;
            return EnvelopeBuilderEx.CreateEnvelope(full.XMin - dx, full.YMin - dy, full.XMax + dx, full.YMax + dy,
                                                    full.SpatialReference);
        }

        /// <summary>The best available style of the project ("ArcGIS 2D" first, then any style).</summary>
        private static StyleProjectItem? FindStyle()
        {
            var project = Project.Current;
            if (project == null)
            {
                return null;
            }
            var styles = project.GetItems<StyleProjectItem>().ToList();
            return styles.FirstOrDefault(s => s.Name.IndexOf("ArcGIS 2D", StringComparison.OrdinalIgnoreCase) >= 0)
                   ?? styles.FirstOrDefault(s => s.Name.IndexOf("2D", StringComparison.OrdinalIgnoreCase) >= 0)
                   ?? styles.FirstOrDefault();
        }

        /// <summary>First style item the search returns for any keyword (Chinese and English tried).</summary>
        private static T? SearchItem<T>(StyleProjectItem? style, Func<StyleProjectItem, string, IList<T>> search,
                                        params string[] keywords) where T : class
        {
            if (style == null)
            {
                return null;
            }
            foreach (var keyword in keywords)
            {
                try
                {
                    var items = search(style, keyword);
                    if (items is { Count: > 0 } && items[0] != null)
                    {
                        return items[0];
                    }
                }
                catch (Exception)
                {
                    // A style item whose definition cannot be read is skipped; the next keyword is tried.
                }
            }
            return null;
        }

        /// <summary>
        /// Write the legend title and the per-item font/show switches of <c>template_style</c> into the
        /// native <see cref="CIMLegend"/>: title size, item size, layer-name and heading visibility.
        /// </summary>
        private static void ApplyLegendDefinition(MapSurround surround, AcademicLayoutOptions options,
                                                  AcademicLayoutResult result, double[]? legendRect = null)
        {
            try
            {
                if (surround.GetDefinition() is not CIMLegend definition)
                {
                    result.Warnings.Add("legend style: the legend definition is not a CIMLegend");
                    return;
                }
                definition.ShowTitle = true;
                definition.Title = options.EffectiveLegendTitle;
                definition.AutoAdd = false;
                definition.AutoFonts = false;
                definition.FittingStrategy = LegendFittingStrategy.AdjustFrame;
                var excluded = new HashSet<string>(options.LegendExcludeLayers, StringComparer.OrdinalIgnoreCase);
                definition.ExcludedLayers = excluded.ToArray();
                var wide = legendRect != null && legendRect[3] > 0.0
                           && legendRect[2] / legendRect[3] >= 1.8;
                if (options.LegendColumns.HasValue)
                {
                    definition.Columns = options.LegendColumns.Value;
                    definition.FittingStrategy = LegendFittingStrategy.AdjustColumns;
                    definition.BalanceColumns = true;
                    definition.MakeColumnsSameWidth = true;
                }
                else if (wide)
                {
                    definition.Columns = 2;
                    definition.FittingStrategy = LegendFittingStrategy.AdjustColumnsAndSize;
                    definition.BalanceColumns = true;
                    definition.MakeColumnsSameWidth = true;
                }
                definition.TitleSymbol = TextSymbol(Math.Max(options.LegendTitlePt, 11.5), bold: true, options.TitleFont,
                                                    HorizontalAlignment.Center).MakeSymbolReference();
                var itemSymbol = TextSymbol(options.LegendItemPt, bold: false, options.TitleFont,
                                            HorizontalAlignment.Left).MakeSymbolReference();
                ApplyLegendItem(definition.DefaultLegendItem, options, itemSymbol);
                if (definition.Items != null)
                {
                    // Hide relief/hillshade basemaps from the thematic legend automatically.
                    var filtered = definition.Items
                        .Where(item => !IsBasemapLegendItem(item?.Name)
                                       && (item?.Name == null || !excluded.Contains(item.Name)))
                        .ToArray();
                    foreach (var item in filtered)
                    {
                        ApplyLegendItem(item, options, itemSymbol);
                    }
                    definition.Items = filtered;
                }
                surround.SetDefinition(definition);
            }
            catch (Exception ex)
            {
                result.Warnings.Add("legend style: " + ex.Message);
            }
        }

        internal static StyleProjectItem? FindStylePublic() => FindStyle();

        internal static T? SearchItemPublic<T>(StyleProjectItem? style, Func<StyleProjectItem, string, IList<T>> search,
                                               params string[] keywords) where T : class =>
            SearchItem(style, search, keywords);

        internal static bool IsBasemapLegendItemPublic(string? name) => IsBasemapLegendItem(name);

        internal static string[] NorthArrowKeywords(string style)
        {
            return style switch
            {
                "compass" => new[] { "Compass North 1", "罗盘北 1", "Compass", "罗盘", "ArcGIS North Arrow 3", "ArcGIS 指北针 3", "" },
                "compass_rose" => new[] { "EVC Compass Rose", "EVC 罗盘玫瑰", "Compass Rose", "罗盘玫瑰", "ArcGIS North Arrow 3", "ArcGIS 指北针 3", "" },
                _ => new[] { "ArcGIS North Arrow 3", "ArcGIS 指北针 3", "North Arrow 3", "North Arrow", "指北针 3", "指北针", "" },
            };
        }

        private static bool IsBasemapLegendItem(string? name)
        {
            if (string.IsNullOrWhiteSpace(name))
            {
                return false;
            }
            return name!.IndexOf("hillshade", StringComparison.OrdinalIgnoreCase) >= 0
                   || name.IndexOf("ocean", StringComparison.OrdinalIgnoreCase) >= 0
                   || name.IndexOf("topographic", StringComparison.OrdinalIgnoreCase) >= 0
                   || name.IndexOf("basemap", StringComparison.OrdinalIgnoreCase) >= 0
                   || name.IndexOf("world hillshade", StringComparison.OrdinalIgnoreCase) >= 0
                   || name.IndexOf("light gray", StringComparison.OrdinalIgnoreCase) >= 0
                   || name.IndexOf("light grey", StringComparison.OrdinalIgnoreCase) >= 0
                   || name.IndexOf("山体阴影", StringComparison.Ordinal) >= 0
                   || name.IndexOf("山影", StringComparison.Ordinal) >= 0
                   || name.IndexOf("海洋", StringComparison.Ordinal) >= 0
                   || name.IndexOf("地形底图", StringComparison.Ordinal) >= 0
                   || name.IndexOf("底图", StringComparison.Ordinal) >= 0;
        }

        /// <summary>Shrink/move the white legend card so it hugs the fitted legend instead of leaving a hole.</summary>
        private static void FitLegendBackground(Layout layout, MapSurround surround, AcademicLayoutResult result)
        {
            try
            {
                var background = layout.FindElement("legend_background");
                if (background == null)
                {
                    return;
                }
                var bounds = surround.GetBounds(true);
                if (bounds == null || bounds.Width <= 0.0 || bounds.Height <= 0.0)
                {
                    return;
                }
                background.SetX(bounds.XMin - 2.0);
                background.SetY(bounds.YMin - 2.0);
                background.SetWidth(bounds.Width + 4.0);
                background.SetHeight(bounds.Height + 4.0);
            }
            catch (Exception ex)
            {
                result.Warnings.Add("legend_background fit: " + ex.Message);
            }
        }

        private static void ApplyLegendItem(CIMLegendItem? item, AcademicLayoutOptions options,
                                            CIMSymbolReference symbol)
        {
            if (item == null)
            {
                return;
            }
            item.ShowLayerName = options.LegendShowLayerName;
            item.ShowHeading = options.LegendShowHeading;
            item.ShowDescription = false;
            item.PatchWidth = 15.0;
            item.PatchHeight = 8.0;
            item.LayerNameSymbol = symbol;
            item.HeadingSymbol = symbol;
            item.LabelSymbol = symbol;
        }

        /// <summary>
        /// Write the scale bar of <c>template_style</c> into the native <see cref="CIMScaleBar"/>:
        /// kilometres / metres, divisions, subdivisions and the title font.
        /// </summary>
        private static void ApplyScaleBarDefinition(MapSurround surround, AcademicLayoutOptions options,
                                                    AcademicLayoutResult result)
        {
            try
            {
                if (surround.GetDefinition() is not CIMScaleBar bar)
                {
                    result.Warnings.Add("scalebar style: the scale bar definition is not a CIMScaleBar");
                    return;
                }
                var meters = options.ScalebarUnit == "meters";
                bar.Units = meters ? LinearUnit.Meters : LinearUnit.Kilometers;
                bar.UnitLabel = meters ? "m" : "km";
                bar.Divisions = options.ScalebarDivisions;
                bar.Subdivisions = options.ScalebarSubdivisions;
                bar.DivisionsBeforeZero = 0;
                bar.UnitLabelPosition = ScaleBarLabelPosition.AfterLabels;
                bar.LabelSymbol = TextSymbol(9.5, bold: false, options.LatinFont,
                                             HorizontalAlignment.Center).MakeSymbolReference();
                bar.UnitLabelSymbol = TextSymbol(9.5, bold: false, options.LatinFont,
                                                 HorizontalAlignment.Center).MakeSymbolReference();
                surround.SetDefinition(bar);
            }
            catch (Exception ex)
            {
                result.Warnings.Add("scalebar style: " + ex.Message);
            }
        }

        /// <summary>
        /// Adjust every graticule of the map frame: "grid" paints sparse light-grey interior lines and
        /// black DMS labels; "ticks_only" removes all interior lines and keeps only outer edge ticks and
        /// black DMS labels.  Crucially, Tick/Label CIMGridLine.Symbol must stay null (setting it draws
        /// full-width interior lines across the map; tick and label symbols live on FromTick/ToTick).
        /// </summary>
        private static void ApplyGraticuleStyle(MapFrame mapFrame, AcademicLayoutOptions options)
        {
            var grids = mapFrame.GetGrids();
            if (grids == null || grids.Length == 0)
            {
                return;
            }
            var interval = ChooseGraticuleInterval(mapFrame, options);
            var labelSymbol = TextSymbol(9.5, bold: false, options.LatinFont,
                                         HorizontalAlignment.Center).MakeSymbolReference();
            var faintLine = SymbolFactory.Instance
                .ConstructLineSymbol(Rgb(new[] { 175, 175, 175 }, 45.0), 0.35, SimpleLineStyle.Solid)
                .MakeSymbolReference();
            var inkLine = SymbolFactory.Instance
                .ConstructLineSymbol(Rgb(Ink), 0.45, SimpleLineStyle.Solid)
                .MakeSymbolReference();
            var changed = false;
            foreach (var grid in grids)
            {
                if (grid is not CIMGraticule graticule || graticule.GridLines == null)
                {
                    continue;
                }
                graticule.IsAutoScaled = false;
                var kept = new List<CIMGridLine>();
                var seenLines = new HashSet<GridLineOrientation>();
                var seenTicks = new HashSet<GridLineOrientation>();
                var seenLabels = new HashSet<GridLineOrientation>();
                foreach (var line in graticule.GridLines)
                {
                    if (line.ElementType == GridElementType.Line)
                    {
                        if (options.GraticuleStyle == "ticks_only" || !seenLines.Add(line.GridLineOrientation))
                        {
                            continue;
                        }
                        line.Symbol = faintLine;
                        SetGridInterval(line, interval);
                        kept.Add(line);
                        continue;
                    }
                    if (line.ElementType == GridElementType.Tick)
                    {
                        if (!seenTicks.Add(line.GridLineOrientation))
                        {
                            continue;
                        }
                        line.Symbol = null;                             // never draw interior grid lines for ticks
                        SetGridInterval(line, interval);
                        StyleExteriorTick(line.FromTick, inkLine, null, line.GridLineOrientation);
                        StyleExteriorTick(line.ToTick, inkLine, null, line.GridLineOrientation);
                        kept.Add(line);
                        continue;
                    }
                    if (line.ElementType == GridElementType.Label)
                    {
                        if (!seenLabels.Add(line.GridLineOrientation))
                        {
                            continue;
                        }
                        line.Symbol = null;
                        SetGridInterval(line, interval);
                        StyleExteriorTick(line.FromTick, null, labelSymbol, line.GridLineOrientation);
                        StyleExteriorTick(line.ToTick, null, labelSymbol, line.GridLineOrientation);
                        kept.Add(line);
                    }
                }
                graticule.GridLines = kept.ToArray();
                changed = true;
            }
            if (changed)
            {
                mapFrame.SetGrids(grids);
            }
        }

        private static void SetGridInterval(CIMGridLine line, double interval)
        {
            if (line.Pattern != null && interval > 0)
            {
                line.Pattern.Interval = interval;
            }
        }

        private static void StyleExteriorTick(CIMExteriorTick? tick, CIMSymbolReference? tickSymbol,
                                              CIMSymbolReference? labelSymbol, GridLineOrientation orientation)
        {
            if (tick == null)
            {
                return;
            }
            if (tickSymbol != null)
            {
                tick.Symbol = tickSymbol;
            }
            var endpoint = tick.GridEndpoint;
            if (endpoint != null && labelSymbol != null)
            {
                endpoint.DrawLabelsParallel = false;
                endpoint.Offset = 3.2;
                if (endpoint.GridLabelTemplate is CIMSimpleGridLabelTemplate simple)
                {
                    var suffix = orientation == GridLineOrientation.EastWest ? "N" : "E";
                    simple.DynamicStringTemplate =
                        "<dyn type=\"grid\" units=\"dms\" decimalPlaces=\"0\" showDirections=\"False\" "
                        + "showZeroMinutes=\"True\" showZeroSeconds=\"False\"/>" + suffix;
                    simple.Symbol = labelSymbol;
                }
            }
        }

        private static Envelope? FullExtentWithPadding(Map map, double padFraction)
        {
            var full = map.CalculateFullExtent();
            if (full == null || full.IsEmpty || full.Width <= 0 || full.Height <= 0)
            {
                return null;
            }
            var dx = full.Width * padFraction;
            var dy = full.Height * padFraction;
            return EnvelopeBuilderEx.CreateEnvelope(full.XMin - dx, full.YMin - dy, full.XMax + dx, full.YMax + dy,
                                                    full.SpatialReference);
        }

        private static double ChooseGraticuleInterval(MapFrame mapFrame, AcademicLayoutOptions options)
        {
            try
            {
                Envelope? extent = null;
                if (options.DataExtent != null && mapFrame.Map != null)
                {
                    var d = options.DataExtent;
                    extent = EnvelopeBuilderEx.CreateEnvelope(d[0], d[1], d[2], d[3], mapFrame.Map.SpatialReference);
                }
                else
                {
                    extent = mapFrame.Map?.CalculateFullExtent();
                }
                if (extent == null || extent.IsEmpty)
                {
                    return 0.5;
                }
                var wgs84 = extent.SpatialReference != null && !extent.SpatialReference.IsGeographic
                    ? GeometryEngine.Instance.Project(extent, SpatialReferences.WGS84) as Envelope
                    : extent;
                var span = wgs84 != null ? Math.Max(wgs84.Width, wgs84.Height) : 0.0;
                if (span <= 0)
                {
                    return 0.5;
                }
                double[] steps = { 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0 };
                var target = span / 6.5;
                foreach (var step in steps)
                {
                    if (step >= target)
                    {
                        return step;
                    }
                }
                return 10.0;
            }
            catch (Exception)
            {
                return 0.5;
            }
        }
    }
}
