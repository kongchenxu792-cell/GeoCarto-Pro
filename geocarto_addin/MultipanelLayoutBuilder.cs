using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.Json;
using ArcGIS.Core.CIM;
using ArcGIS.Core.Geometry;
using ArcGIS.Desktop.Core;
using ArcGIS.Desktop.Layouts;
using ArcGIS.Desktop.Mapping;

namespace GeoCartoBridge
{
    /// <summary>One map frame panel inside <c>POST /layout/assemble_multipanel</c>.</summary>
    public sealed class MultipanelFrameSpec
    {
        public string Name { get; set; } = string.Empty;
        public string MapName { get; set; } = string.Empty;
        public string? Heading { get; set; }
        public double[] Rect { get; set; } = Array.Empty<double>();
        public double[]? DataExtent { get; set; }
        public bool Graticule { get; set; } = true;
        public string[]? GraticuleEdges { get; set; }
        public bool IsInset { get; set; }
        public double PadFraction { get; set; } = 0.04;
    }

    /// <summary>One legend placement inside <c>POST /layout/assemble_multipanel</c>.</summary>
    public sealed class MultipanelLegendSpec
    {
        public string Name { get; set; } = "legend";
        public string MapFrameName { get; set; } = string.Empty;
        public string? Title { get; set; }
        public double[] Rect { get; set; } = Array.Empty<double>();
        public int Columns { get; set; } = 1;
        public bool DrawCard { get; set; } = true;
    }

    /// <summary>One surround placement (scale bar or north arrow) inside a multi-panel layout.</summary>
    public sealed class MultipanelSurroundSpec
    {
        public string Name { get; set; } = string.Empty;
        public string MapFrameName { get; set; } = string.Empty;
        public double[] Rect { get; set; } = Array.Empty<double>();
        public string Style { get; set; } = "default";
        public bool DrawCard { get; set; } = true;
    }

    /// <summary>
    /// Validated request for <c>POST /layout/assemble_multipanel</c>: supports triple study-area
    /// layouts, pair callout layouts, inset layouts and arbitrary N-panel small-multiples grids.
    /// </summary>
    public sealed class MultipanelLayoutOptions
    {
        public string LayoutName { get; private set; } = string.Empty;
        public string? Title { get; private set; }
        public bool English { get; private set; }
        public string Font { get; private set; } = "SimSun";
        public string LatinFont { get; private set; } = "Times New Roman";
        public string? SourceNote { get; private set; }
        public string? CrsNote { get; private set; }
        public double[]? OuterNeatlineRect { get; private set; }
        public bool DoubleNeatline { get; private set; }
        public bool OpenView { get; private set; } = true;
        /// <summary>Delete the layout's existing elements before assembling (default true).</summary>
        public bool ClearExisting { get; private set; } = true;
        public double TitlePt { get; private set; } = 22.0;
        public double HeadingPt { get; private set; } = 13.0;
        public double LegendTitlePt { get; private set; } = 11.5;
        public double LegendItemPt { get; private set; } = 9.5;
        public string GraticuleStyle { get; private set; } = "ticks_only";
        public string ScalebarUnit { get; private set; } = "kilometers";
        public int ScalebarDivisions { get; private set; } = 4;
        public int ScalebarSubdivisions { get; private set; }
        public bool LegendShowLayerName { get; private set; }
        public bool LegendShowHeading { get; private set; }
        public int? LegendColumns { get; private set; }
        public List<string> LegendExcludeLayers { get; } = new();
        public List<MultipanelFrameSpec> Panels { get; } = new();
        public List<MultipanelLegendSpec> Legends { get; } = new();
        public List<MultipanelSurroundSpec> Scalebars { get; } = new();
        public List<MultipanelSurroundSpec> NorthArrows { get; } = new();
        public List<double[][]> ConnectorLines { get; } = new();

        public string TitleFont => English ? LatinFont : Font;

        public static MultipanelLayoutOptions Parse(JsonElement body)
        {
            var options = new MultipanelLayoutOptions
            {
                LayoutName = BridgeBody.RequiredText(body, "layout_name"),
                Title = BridgeBody.OptionalText(body, "title"),
                English = BridgeBody.Boolean(body, "english", false),
                SourceNote = BridgeBody.OptionalText(body, "source_note"),
                CrsNote = BridgeBody.OptionalText(body, "crs_note"),
                DoubleNeatline = BridgeBody.Boolean(body, "double_neatline", false),
                OpenView = BridgeBody.Boolean(body, "open_view", true),
                ClearExisting = BridgeBody.Boolean(body, "clear_existing", true),
                HeadingPt = BridgeBody.PositiveNumber(body, "heading_pt", 13.0),
            };
            var font = BridgeBody.OptionalText(body, "font");
            var latin = BridgeBody.OptionalText(body, "latin_font");
            options.Font = string.IsNullOrWhiteSpace(font) ? (options.English ? "Times New Roman" : "SimSun") : font!.Trim();
            options.LatinFont = string.IsNullOrWhiteSpace(latin) ? "Times New Roman" : latin!.Trim();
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

            var neat = BridgeBody.Rect(body, "outer_neatline_rect", Array.Empty<double>());
            if (neat.Length == 4)
            {
                options.OuterNeatlineRect = neat;
            }

            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty("panels", out var panelsEl)
                || panelsEl.ValueKind != JsonValueKind.Array || panelsEl.GetArrayLength() == 0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "panels must be a non-empty array of panel definitions");
            }
            var seenNames = new HashSet<string>(StringComparer.Ordinal);
            var index = 0;
            foreach (var item in panelsEl.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Object)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "panels[" + index + "] must be an object");
                }
                var name = BridgeBody.OptionalText(item, "name");
                var panelName = string.IsNullOrWhiteSpace(name) ? "panel_" + (index + 1) : name!.Trim();
                if (!seenNames.Add(panelName))
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "duplicate panel name '" + panelName + "'");
                }
                var mapName = BridgeBody.RequiredText(item, "map_name");
                var rect = BridgeBody.Rect(item, "rect", Array.Empty<double>());
                if (rect.Length != 4)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "panels[" + index + "].rect must be [x, y, width, height]");
                }
                double[]? dataExtent = null;
                var ext = BridgeBody.NumberArray(item, "data_extent", false);
                if (ext.Count > 0)
                {
                    if (ext.Count != 4 || !(ext[2] > ext[0]) || !(ext[3] > ext[1]))
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "panels[" + index + "].data_extent must be [xmin, ymin, xmax, ymax]");
                    }
                    dataExtent = ext.ToArray();
                }
                var edges = BridgeBody.OptionalTextArray(item, "graticule_edges");
                options.Panels.Add(new MultipanelFrameSpec
                {
                    Name = panelName,
                    MapName = mapName,
                    Heading = BridgeBody.OptionalText(item, "heading"),
                    Rect = rect,
                    DataExtent = dataExtent,
                    Graticule = BridgeBody.Boolean(item, "graticule", true),
                    GraticuleEdges = edges?.Select(e => e.ToLowerInvariant()).ToArray(),
                    IsInset = BridgeBody.Boolean(item, "is_inset", false),
                    PadFraction = BridgeBody.PositiveNumber(item, "pad_fraction", 0.04),
                });
                index++;
            }

            if (body.TryGetProperty("legends", out var legendsEl) && legendsEl.ValueKind == JsonValueKind.Array)
            {
                var li = 0;
                foreach (var item in legendsEl.EnumerateArray())
                {
                    if (item.ValueKind != JsonValueKind.Object)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "legends[" + li + "] must be an object");
                    }
                    var rect = BridgeBody.Rect(item, "rect", Array.Empty<double>());
                    if (rect.Length != 4)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "legends[" + li + "].rect must be [x, y, width, height]");
                    }
                    options.Legends.Add(new MultipanelLegendSpec
                    {
                        Name = BridgeBody.OptionalText(item, "name")?.Trim() is { Length: > 0 } n ? n : "legend_" + (li + 1),
                        MapFrameName = BridgeBody.RequiredText(item, "map_frame_name"),
                        Title = BridgeBody.OptionalText(item, "title"),
                        Rect = rect,
                        Columns = BridgeBody.Integer(item, "columns", 1, 1),
                        DrawCard = BridgeBody.Boolean(item, "draw_card", true),
                    });
                    li++;
                }
            }

            ParseSurrounds(body, "scalebars", options.Scalebars, defaultDrawCard: true);
            ParseSurrounds(body, "north_arrows", options.NorthArrows, defaultDrawCard: false);
            ParseConnectorLines(body, options.ConnectorLines);

            var styleOpt = BridgeBody.OptionalObject(body, "template_style");
            if (styleOpt.HasValue)
            {
                var style = styleOpt.Value;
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
                options.TitlePt = BridgeBody.PositiveNumber(style, "title_pt", options.TitlePt);
            }
            return options;
        }

        private static void ParseSurrounds(JsonElement body, string key, List<MultipanelSurroundSpec> target,
                                           bool defaultDrawCard)
        {
            if (!body.TryGetProperty(key, out var arr) || arr.ValueKind != JsonValueKind.Array)
            {
                return;
            }
            var idx = 0;
            foreach (var item in arr.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Object)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              key + "[" + idx + "] must be an object");
                }
                var rect = BridgeBody.Rect(item, "rect", Array.Empty<double>());
                if (rect.Length != 4)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              key + "[" + idx + "].rect must be [x, y, width, height]");
                }
                var style = BridgeBody.TextChoice(item, "style", BridgeContract.NorthArrowStyles, "default");
                target.Add(new MultipanelSurroundSpec
                {
                    Name = BridgeBody.OptionalText(item, "name")?.Trim() is { Length: > 0 } n ? n : key + "_" + (idx + 1),
                    MapFrameName = BridgeBody.RequiredText(item, "map_frame_name"),
                    Rect = rect,
                    Style = style,
                    DrawCard = BridgeBody.Boolean(item, "draw_card", defaultDrawCard),
                });
                idx++;
            }
        }

        internal static void ParseConnectorLines(JsonElement body, List<double[][]> target)
        {
            if (!body.TryGetProperty("connector_lines", out var arr) || arr.ValueKind != JsonValueKind.Array)
            {
                return;
            }
            foreach (var lineEl in arr.EnumerateArray())
            {
                if (lineEl.ValueKind != JsonValueKind.Array || lineEl.GetArrayLength() < 2)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "connector_lines entries must contain at least two [x, y] points");
                }
                var pts = new List<double[]>();
                foreach (var ptEl in lineEl.EnumerateArray())
                {
                    if (ptEl.ValueKind != JsonValueKind.Array || ptEl.GetArrayLength() != 2)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "connector_lines points must be [x, y] pairs");
                    }
                    var coords = ptEl.EnumerateArray().ToArray();
                    if (!coords[0].TryGetDouble(out var x) || !coords[1].TryGetDouble(out var y)
                        || double.IsNaN(x) || double.IsInfinity(x) || double.IsNaN(y) || double.IsInfinity(y))
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "connector_lines coordinates must be finite numbers");
                    }
                    pts.Add(new[] { x, y });
                }
                target.Add(pts.ToArray());
            }
        }
    }

    /// <summary>
    /// Native multi-panel academic layout builder for <c>POST /layout/assemble_multipanel</c>.
    /// Must run inside <c>QueuedTask.Run</c>.
    /// </summary>
    internal static class MultipanelLayoutBuilder
    {
        private static readonly int[] Ink = { 25, 25, 25 };
        /// <summary>Minimum gap between a bottom legend's top edge and the frame's graticule labels.</summary>
        private const double LegendFrameClearanceMm = 6.0;
        /// <summary>Minimum vertical gap between stacked panel rows so headings never sit on the upper frame border.</summary>
        private const double RowHeadingClearanceMm = 10.5;

        public static AcademicLayoutResult Assemble(Layout layout, Dictionary<string, Map> maps,
                                                    MultipanelLayoutOptions options)
        {
            var result = new AcademicLayoutResult();
            var pageW = layout.GetPage().Width;
            var pageH = layout.GetPage().Height;

            var gridPanels = options.Panels.Where(p => !p.IsInset).ToList();
            var effectiveRects = EnsurePanelRowGaps(options.Panels, gridPanels);
            var effectiveEdges = ResolveGraticuleEdges(options.Panels, gridPanels, effectiveRects);

            var titleY = pageH - 10.0;
            var neatlineRect = options.DoubleNeatline && options.OuterNeatlineRect != null
                ? ResolveNeatlineAgainstTitle(options.OuterNeatlineRect, options.Title, options.TitlePt,
                                              pageH, options.Panels, effectiveRects, ref titleY)
                : null;

            if (neatlineRect != null)
            {
                Guarded(result, "neatline_outer", () =>
                {
                    var outer = new[] { neatlineRect[0] - 1.8, neatlineRect[1] - 1.8, neatlineRect[2] + 3.6, neatlineRect[3] + 3.6 };
                    ElementFactory.Instance.CreateGraphicElement(layout, Rect(outer), OutlineSymbol(1.2), "neatline_outer");
                    result.Created.Add("neatline_outer");
                });
                Guarded(result, "neatline_inner", () =>
                {
                    ElementFactory.Instance.CreateGraphicElement(layout, Rect(neatlineRect), OutlineSymbol(0.45), "neatline_inner");
                    result.Created.Add("neatline_inner");
                });
            }

            if (!string.IsNullOrWhiteSpace(options.Title))
            {
                Guarded(result, "title", () =>
                {
                    AddText(layout, "title", options.Title!, pageW / 2.0, titleY, options.TitlePt,
                            bold: true, options.TitleFont, HorizontalAlignment.Center);
                    result.Created.Add("title");
                });
            }

            var createdFrames = new Dictionary<string, MapFrame>(StringComparer.Ordinal);
            foreach (var panel in options.Panels)
            {
                if (!maps.TryGetValue(panel.MapName, out var map))
                {
                    result.Warnings.Add(panel.Name + ": map '" + panel.MapName + "' does not exist");
                    continue;
                }
                var panelRect = effectiveRects[panel.Name];
                var panelEdges = effectiveEdges.TryGetValue(panel.Name, out var resolvedEdges)
                    ? resolvedEdges
                    : panel.GraticuleEdges;
                if (panel.IsInset)
                {
                    Guarded(result, panel.Name + "_bg", () =>
                    {
                        ElementFactory.Instance.CreateGraphicElement(layout, Rect(panelRect), WhiteBoxSymbol(),
                                                                     panel.Name + "_bg");
                        result.Created.Add(panel.Name + "_bg");
                    });
                }
                MapFrame? mf = null;
                Guarded(result, panel.Name, () =>
                {
                    mf = ElementFactory.Instance.CreateMapFrameElement(layout, Rect(panelRect), map, panel.Name);
                    if (mf == null)
                    {
                        throw new InvalidOperationException("map frame could not be created");
                    }
                    Envelope? cam = null;
                    if (panel.DataExtent != null)
                    {
                        var d = panel.DataExtent;
                        cam = EnvelopeBuilderEx.CreateEnvelope(d[0], d[1], d[2], d[3], map.SpatialReference);
                    }
                    else
                    {
                        var full = map.CalculateFullExtent();
                        if (full != null && !full.IsEmpty && full.Width > 0 && full.Height > 0)
                        {
                            var dx = full.Width * panel.PadFraction;
                            var dy = full.Height * panel.PadFraction;
                            cam = EnvelopeBuilderEx.CreateEnvelope(full.XMin - dx, full.YMin - dy,
                                                                   full.XMax + dx, full.YMax + dy, full.SpatialReference);
                        }
                    }
                    if (cam != null)
                    {
                        mf.SetCamera(cam);
                    }
                    createdFrames[panel.Name] = mf;
                    if (string.IsNullOrEmpty(result.MapFrameName))
                    {
                        result.MapFrameName = mf.Name;
                    }
                    result.Created.Add(panel.Name);
                });

                if (mf != null && panel.Graticule && !panel.IsInset && options.GraticuleStyle != "none")
                {
                    Guarded(result, panel.Name + "_graticule", () =>
                    {
                        var style = AcademicLayoutBuilder.FindStylePublic();
                        var gridItem = AcademicLayoutBuilder.SearchItemPublic(
                            style, StyleHelper.SearchGrids,
                            "黑色水平标注经纬网", "Black Horizontal Label Graticule", "Graticule", "经纬网", "");
                        if (gridItem == null)
                        {
                            throw new InvalidOperationException("no graticule style item was found");
                        }
                        mf!.AddGrid(gridItem);
                        ApplyEdgeAwareGraticule(mf, panel, panelEdges, options);
                        result.Created.Add(panel.Name + "_graticule");
                    });
                }

                if (!string.IsNullOrWhiteSpace(panel.Heading))
                {
                    Guarded(result, panel.Name + "_heading", () =>
                    {
                        var hasTopLabels = panel.Graticule && !panel.IsInset && options.GraticuleStyle != "none"
                                           && (panelEdges == null || panelEdges.Contains("top"));
                        var offset = hasTopLabels ? 7.2 : 3.0;
                        var y = panel.IsInset
                            ? panelRect[1] + panelRect[3] - 4.5
                            : panelRect[1] + panelRect[3] + offset;
                        var x = panel.IsInset ? panelRect[0] + panelRect[2] / 2.0 : panelRect[0] + 1.0;
                        var align = panel.IsInset ? HorizontalAlignment.Center : HorizontalAlignment.Left;
                        var size = panel.IsInset ? 10.0 : options.HeadingPt;
                        AddText(layout, panel.Name + "_heading", panel.Heading!, x, y, size,
                                bold: true, options.TitleFont, align);
                        result.Created.Add(panel.Name + "_heading");
                    });
                }
            }

            // Connector lines (e.g. pair layout linking locator box to main panel)
            for (var i = 0; i < options.ConnectorLines.Count; i++)
            {
                var pts = options.ConnectorLines[i];
                var lineName = "connector_" + (i + 1);
                Guarded(result, lineName, () =>
                {
                    var mapPts = pts.Select(p => MapPointBuilderEx.CreateMapPoint(new Coordinate2D(p[0], p[1]))).ToList();
                    var poly = PolylineBuilderEx.CreatePolyline(mapPts);
                    var stroke = SymbolFactory.Instance.ConstructLineSymbol(Rgb(new[] { 55, 55, 55 }), 0.9, SimpleLineStyle.Solid);
                    ElementFactory.Instance.CreateGraphicElement(layout, poly, stroke, lineName);
                    result.Created.Add(lineName);
                });
            }

            // Legends
            foreach (var leg in options.Legends)
            {
                if (!createdFrames.TryGetValue(leg.MapFrameName, out var mf))
                {
                    result.Warnings.Add(leg.Name + ": map frame '" + leg.MapFrameName + "' not found");
                    continue;
                }
                var legendRect = ClearOfFrameGraticule(mf, leg.Rect, result.Warnings, leg.Name);
                if (leg.DrawCard)
                {
                    Guarded(result, leg.Name + "_bg", () =>
                    {
                        ElementFactory.Instance.CreateGraphicElement(layout, Rect(legendRect), WhiteBoxSymbol(), leg.Name + "_bg");
                        result.Created.Add(leg.Name + "_bg");
                    });
                }
                Guarded(result, leg.Name, () =>
                {
                    var styleItem = AcademicLayoutBuilder.SearchItemPublic(
                        AcademicLayoutBuilder.FindStylePublic(), StyleHelper.SearchLegends, "Legend", "图例", "");
                    if (styleItem == null)
                    {
                        throw new InvalidOperationException("no legend style item was found");
                    }
                    var inner = new[]
                    {
                        legendRect[0] + 3.5, legendRect[1] + 3.0,
                        Math.Max(6.0, legendRect[2] - 7.0), Math.Max(6.0, legendRect[3] - 6.0),
                    };
                    var surround = ElementFactory.Instance.CreateMapSurroundElement(
                        layout, Rect(inner), new LegendInfo { MapFrameName = mf.Name, LegendStyleItem = styleItem }, leg.Name);
                    if (surround == null)
                    {
                        throw new InvalidOperationException("legend could not be created");
                    }
                    if (surround.GetDefinition() is CIMLegend def)
                    {
                        def.ShowTitle = true;
                        def.Title = string.IsNullOrWhiteSpace(leg.Title)
                            ? (options.English ? "Legend" : "图 例")
                            : leg.Title!.Trim();
                        def.AutoAdd = false;
                        def.AutoFonts = false;
                        def.FittingStrategy = LegendFittingStrategy.AdjustFrame;
                        var excluded = new HashSet<string>(options.LegendExcludeLayers,
                                                           StringComparer.OrdinalIgnoreCase);
                        def.ExcludedLayers = excluded.ToArray();
                        if (options.LegendColumns.HasValue)
                        {
                            def.Columns = options.LegendColumns.Value;
                            def.FittingStrategy = LegendFittingStrategy.AdjustColumns;
                        }
                        else if (leg.Columns > 1)
                        {
                            def.Columns = leg.Columns;
                            def.FittingStrategy = LegendFittingStrategy.AdjustColumns;
                        }
                        def.TitleSymbol = TextSym(options.LegendTitlePt, true, options.TitleFont, HorizontalAlignment.Center)
                            .MakeSymbolReference();
                        var itemSym = TextSym(options.LegendItemPt, false, options.TitleFont, HorizontalAlignment.Left)
                            .MakeSymbolReference();
                        if (def.Items != null)
                        {
                            var filtered = def.Items
                                .Where(it => !AcademicLayoutBuilder.IsBasemapLegendItemPublic(it?.Name)
                                             && (it?.Name == null || !excluded.Contains(it.Name)))
                                .ToArray();
                            foreach (var it in filtered)
                            {
                                it.ShowLayerName = options.LegendShowLayerName;
                                it.ShowHeading = options.LegendShowHeading;
                                it.ShowDescription = false;
                                it.PatchWidth = 14.0;
                                it.PatchHeight = 7.5;
                                it.LayerNameSymbol = itemSym;
                                it.HeadingSymbol = itemSym;
                                it.LabelSymbol = itemSym;
                            }
                            def.Items = filtered;
                        }
                        surround.SetDefinition(def);
                    }
                    result.Created.Add(leg.Name);
                });
            }

            // Scalebars
            foreach (var sb in options.Scalebars)
            {
                if (!createdFrames.TryGetValue(sb.MapFrameName, out var mf))
                {
                    result.Warnings.Add(sb.Name + ": map frame '" + sb.MapFrameName + "' not found");
                    continue;
                }
                if (sb.DrawCard)
                {
                    Guarded(result, sb.Name + "_bg", () =>
                    {
                        ElementFactory.Instance.CreateGraphicElement(layout, Rect(sb.Rect), WhiteBoxSymbol(), sb.Name + "_bg");
                        result.Created.Add(sb.Name + "_bg");
                    });
                }
                Guarded(result, sb.Name, () =>
                {
                    var styleItem = AcademicLayoutBuilder.SearchItemPublic(
                        AcademicLayoutBuilder.FindStylePublic(), StyleHelper.SearchScaleBars,
                        "公制黑白相间比例尺 1", "Alternating Scale Bar 1 Metric", "Scale Bar", "比例尺", "");
                    if (styleItem == null)
                    {
                        throw new InvalidOperationException("no scale bar style item was found");
                    }
                    var inner = new[]
                    {
                        sb.Rect[0] + 4.0, sb.Rect[1] + 2.0,
                        Math.Max(8.0, sb.Rect[2] - 8.0), Math.Max(4.0, sb.Rect[3] - 4.0),
                    };
                    var surround = ElementFactory.Instance.CreateMapSurroundElement(
                        layout, Rect(inner), new ScaleBarInfo { MapFrameName = mf.Name, ScaleBarStyleItem = styleItem }, sb.Name);
                    if (surround != null && surround.GetDefinition() is CIMScaleBar bar)
                    {
                        var meters = options.ScalebarUnit == "meters";
                        bar.Units = meters ? LinearUnit.Meters : LinearUnit.Kilometers;
                        bar.UnitLabel = meters ? "m" : "km";
                        bar.Divisions = options.ScalebarDivisions;
                        bar.Subdivisions = options.ScalebarSubdivisions;
                        bar.DivisionsBeforeZero = 0;
                        bar.UnitLabelPosition = ScaleBarLabelPosition.AfterLabels;
                        bar.LabelSymbol = TextSym(9.0, false, options.LatinFont, HorizontalAlignment.Center).MakeSymbolReference();
                        bar.UnitLabelSymbol = TextSym(9.0, false, options.LatinFont, HorizontalAlignment.Center).MakeSymbolReference();
                        surround.SetDefinition(bar);
                    }
                    result.Created.Add(sb.Name);
                });
            }

            // North arrows
            foreach (var na in options.NorthArrows)
            {
                if (!createdFrames.TryGetValue(na.MapFrameName, out var mf))
                {
                    result.Warnings.Add(na.Name + ": map frame '" + na.MapFrameName + "' not found");
                    continue;
                }
                Guarded(result, na.Name, () =>
                {
                    var keywords = AcademicLayoutBuilder.NorthArrowKeywords(na.Style);
                    var styleItem = AcademicLayoutBuilder.SearchItemPublic(
                        AcademicLayoutBuilder.FindStylePublic(), StyleHelper.SearchNorthArrows, keywords);
                    if (styleItem == null)
                    {
                        throw new InvalidOperationException("no north arrow style item was found");
                    }
                    ElementFactory.Instance.CreateMapSurroundElement(
                        layout, Rect(na.Rect),
                        new NorthArrowInfo { MapFrameName = mf.Name, NorthArrowStyleItem = styleItem }, na.Name);
                    result.Created.Add(na.Name);
                });
            }

            // Bottom notes
            if (!string.IsNullOrWhiteSpace(options.SourceNote))
            {
                Guarded(result, "source_note", () =>
                {
                    AddText(layout, "source_note", options.SourceNote!, 10.0, 6.0, 9.0, false,
                            options.TitleFont, HorizontalAlignment.Left);
                    result.Created.Add("source_note");
                });
            }
            if (!string.IsNullOrWhiteSpace(options.CrsNote))
            {
                Guarded(result, "crs_note", () =>
                {
                    AddText(layout, "crs_note", options.CrsNote!, pageW - 10.0, 6.0, 9.0, false,
                            options.TitleFont, HorizontalAlignment.Right);
                    result.Created.Add("crs_note");
                });
            }
            AcademicLayoutBuilder.SuppressServiceLayerCredits(layout, pageW, result);
            return result;
        }

        /// <summary>
        /// Keep the double outer neatline cleanly separated from the centered page title so the
        /// neatline strokes never slice through the title text.
        /// </summary>
        private static double[] ResolveNeatlineAgainstTitle(
            double[] rawNeatline, string? title, double titlePt, double pageH,
            List<MultipanelFrameSpec> panels, Dictionary<string, double[]> effectiveRects,
            ref double titleY)
        {
            var r = new[] { rawNeatline[0], rawNeatline[1], rawNeatline[2], rawNeatline[3] };
            if (string.IsNullOrWhiteSpace(title))
            {
                return r;
            }
            var titleHalfH = Math.Max(4.5, titlePt * 0.353 * 0.72);
            var titleBottom = titleY - titleHalfH;
            var outerTop = r[1] + r[3] + 1.8;
            if (outerTop <= titleBottom - 2.5)
            {
                return r;
            }
            var highestContent = r[1] + 20.0;
            foreach (var panel in panels)
            {
                if (panel.IsInset) continue;
                var pr = effectiveRects[panel.Name];
                var top = pr[1] + pr[3] + (string.IsNullOrWhiteSpace(panel.Heading) ? 4.0 : 10.0);
                if (top > highestContent) highestContent = top;
            }
            var targetInnerTop = titleBottom - 4.3;
            if (targetInnerTop >= highestContent && targetInnerTop > r[1] + 20.0)
            {
                r[3] = targetInnerTop - r[1];
                return r;
            }
            // Panels sit high inside a full-page neatline: place the title cleanly inside the frame.
            var innerTop = r[1] + r[3];
            var insideY = innerTop - titleHalfH - 2.5;
            if (insideY >= highestContent + 1.5)
            {
                titleY = insideY;
            }
            else if (targetInnerTop > r[1] + 20.0)
            {
                r[3] = targetInnerTop - r[1];
            }
            return r;
        }

        /// <summary>
        /// Guarantee at least <see cref="RowHeadingClearanceMm"/> between stacked non-inset panel
        /// rows when a lower panel carries a heading, preventing headings from sitting on the upper
        /// row's bottom border.
        /// </summary>
        private static Dictionary<string, double[]> EnsurePanelRowGaps(
            List<MultipanelFrameSpec> allPanels, List<MultipanelFrameSpec> gridPanels)
        {
            var rects = new Dictionary<string, double[]>(StringComparer.Ordinal);
            foreach (var p in allPanels)
            {
                rects[p.Name] = new[] { p.Rect[0], p.Rect[1], p.Rect[2], p.Rect[3] };
            }
            if (gridPanels.Count < 2)
            {
                return rects;
            }
            var trimByPanel = new Dictionary<string, double>(StringComparer.Ordinal);
            foreach (var lower in gridPanels)
            {
                if (string.IsNullOrWhiteSpace(lower.Heading)) continue;
                var lr = rects[lower.Name];
                var lTop = lr[1] + lr[3];
                var minGap = double.PositiveInfinity;
                foreach (var upper in gridPanels)
                {
                    if (ReferenceEquals(lower, upper)) continue;
                    var ur = rects[upper.Name];
                    var xOverlap = ur[0] < lr[0] + lr[2] - 2.0 && ur[0] + ur[2] > lr[0] + 2.0;
                    if (!xOverlap || ur[1] < lTop - 2.0) continue;
                    var gap = ur[1] - lTop;
                    if (gap < minGap) minGap = gap;
                }
                if (minGap < RowHeadingClearanceMm)
                {
                    var deficit = Math.Min(6.5, RowHeadingClearanceMm - minGap);
                    if (lr[3] - deficit >= 20.0)
                    {
                        trimByPanel[lower.Name] = deficit;
                    }
                }
            }
            if (trimByPanel.Count > 0)
            {
                // Snapshot original top Y before mutating so every panel in the same row gets identical trim.
                var origTops = new Dictionary<string, double>(StringComparer.Ordinal);
                foreach (var p in gridPanels)
                {
                    origTops[p.Name] = rects[p.Name][1] + rects[p.Name][3];
                }
                foreach (var panel in gridPanels)
                {
                    var pr = rects[panel.Name];
                    var myTop = origTops[panel.Name];
                    var rowMaxTrim = 0.0;
                    foreach (var kv in trimByPanel)
                    {
                        if (Math.Abs(origTops[kv.Key] - myTop) <= 3.0 && kv.Value > rowMaxTrim)
                        {
                            rowMaxTrim = kv.Value;
                        }
                    }
                    if (rowMaxTrim > 0.0 && pr[3] - rowMaxTrim >= 20.0)
                    {
                        pr[3] -= rowMaxTrim;
                    }
                }
            }
            return rects;
        }

        /// <summary>
        /// When callers omit <c>graticule_edges</c> on a multi-panel grid, automatically restrict
        /// graticule degree labels to exterior edges so neighbouring panels never collide or clip.
        /// </summary>
        private static Dictionary<string, string[]?> ResolveGraticuleEdges(
            List<MultipanelFrameSpec> allPanels, List<MultipanelFrameSpec> gridPanels,
            Dictionary<string, double[]> rects)
        {
            var resolved = new Dictionary<string, string[]?>(StringComparer.Ordinal);
            foreach (var p in allPanels)
            {
                if (p.GraticuleEdges is { Length: > 0 } || p.IsInset || gridPanels.Count < 2)
                {
                    resolved[p.Name] = p.GraticuleEdges;
                    continue;
                }
                var pr = rects[p.Name];
                var hasLeft = false;
                var hasRight = false;
                var hasTop = false;
                var hasBottom = false;
                foreach (var other in gridPanels)
                {
                    if (ReferenceEquals(p, other)) continue;
                    var or = rects[other.Name];
                    var yOverlap = or[1] < pr[1] + pr[3] - 2.0 && or[1] + or[3] > pr[1] + 2.0;
                    var xOverlap = or[0] < pr[0] + pr[2] - 2.0 && or[0] + or[2] > pr[0] + 2.0;
                    if (yOverlap)
                    {
                        if (or[0] + or[2] <= pr[0] + 4.0) hasLeft = true;
                        if (or[0] >= pr[0] + pr[2] - 4.0) hasRight = true;
                    }
                    if (xOverlap)
                    {
                        if (or[1] >= pr[1] + pr[3] - 4.0) hasTop = true;
                        if (or[1] + or[3] <= pr[1] + 4.0) hasBottom = true;
                    }
                }
                var edges = new List<string>();
                if (!hasLeft) edges.Add("left");
                if (!hasRight) edges.Add("right");
                if (!hasTop) edges.Add("top");
                if (!hasBottom) edges.Add("bottom");
                resolved[p.Name] = edges.ToArray();
            }
            return resolved;
        }

        private static void ApplyEdgeAwareGraticule(MapFrame mapFrame, MultipanelFrameSpec panel,
                                                    string[]? edges, MultipanelLayoutOptions options)
        {
            var grids = mapFrame.GetGrids();
            if (grids == null)
            {
                return;
            }
            var gridList = grids.ToList();
            if (gridList.Count == 0)
            {
                return;
            }
            var interval = ComputeInterval(mapFrame, panel.DataExtent);
            var labelSym = TextSym(8.0, false, options.LatinFont, HorizontalAlignment.Center).MakeSymbolReference();
            var tickLine = SymbolFactory.Instance.ConstructLineSymbol(Rgb(Ink), 0.5, SimpleLineStyle.Solid).MakeSymbolReference();
            var faintLine = SymbolFactory.Instance.ConstructLineSymbol(Rgb(new[] { 185, 185, 185 }), 0.3, SimpleLineStyle.Solid).MakeSymbolReference();

            int[]? ewAffinity = null;
            int[]? nsAffinity = null;
            if (edges != null)
            {
                var ew = new List<int>();
                var ns = new List<int>();
                foreach (var edge in edges)
                {
                    if (edge == "left") ew.Add(0);
                    else if (edge == "right") ew.Add(2);
                    else if (edge == "top") ns.Add(1);
                    else if (edge == "bottom") ns.Add(3);
                }
                ewAffinity = ew.ToArray();
                nsAffinity = ns.ToArray();
            }

            foreach (var grid in gridList)
            {
                if (grid is not CIMGraticule graticule || graticule.GridLines == null)
                {
                    continue;
                }
                graticule.IsAutoScaled = false;
                if (edges != null)
                {
                    graticule.MapGridEdges = Enumerable.Range(0, 4)
                        .Select(i => new CIMMapGridEdge { PartIndex = 0, SegmentIndices = new[] { i } })
                        .ToArray();
                }
                var kept = new List<CIMGridLine>();
                var seenLine = new HashSet<GridLineOrientation>();
                var seenTick = new HashSet<GridLineOrientation>();
                var seenLabel = new HashSet<GridLineOrientation>();
                foreach (var line in graticule.GridLines)
                {
                    if (line.ElementType == GridElementType.Line)
                    {
                        if (options.GraticuleStyle == "ticks_only" || !seenLine.Add(line.GridLineOrientation))
                        {
                            continue;
                        }
                        line.Symbol = faintLine;
                        if (line.Pattern != null) line.Pattern.Interval = interval;
                        kept.Add(line);
                    }
                    else if (line.ElementType == GridElementType.Tick)
                    {
                        if (!seenTick.Add(line.GridLineOrientation)) continue;
                        line.Symbol = null;
                        if (line.Pattern != null) line.Pattern.Interval = interval;
                        StyleTick(line.FromTick, tickLine, null, line.GridLineOrientation, null);
                        StyleTick(line.ToTick, tickLine, null, line.GridLineOrientation, null);
                        kept.Add(line);
                    }
                    else if (line.ElementType == GridElementType.Label)
                    {
                        if (!seenLabel.Add(line.GridLineOrientation)) continue;
                        var aff = line.GridLineOrientation == GridLineOrientation.EastWest ? ewAffinity : nsAffinity;
                        // Omitting a label grid-line completely when its edge affinity is empty prevents
                        // ArcGIS Pro from falling back to drawing interior labels on middle-column panels.
                        if (aff != null && aff.Length == 0) continue;
                        line.Symbol = null;
                        if (line.Pattern != null) line.Pattern.Interval = interval;
                        StyleTick(line.FromTick, null, labelSym, line.GridLineOrientation, aff);
                        StyleTick(line.ToTick, null, labelSym, line.GridLineOrientation, aff);
                        kept.Add(line);
                    }
                }
                graticule.GridLines = kept.ToArray();
            }
            mapFrame.SetGrids(gridList.ToArray());
        }

        private static void StyleTick(CIMExteriorTick? tick, CIMSymbolReference? tickSym,
                                      CIMSymbolReference? labelSym, GridLineOrientation orientation, int[]? edgeAffinity)
        {
            if (tick == null) return;
            if (tickSym != null) tick.Symbol = tickSym;
            if (edgeAffinity != null) tick.EdgeAffinity = edgeAffinity;
            if (tick.GridEndpoint != null && labelSym != null)
            {
                tick.GridEndpoint.DrawLabelsParallel = false;
                tick.GridEndpoint.Offset = 2.8;
                if (tick.GridEndpoint.GridLabelTemplate is CIMSimpleGridLabelTemplate simple)
                {
                    var suffix = orientation == GridLineOrientation.EastWest ? "N" : "E";
                    simple.DynamicStringTemplate =
                        "<dyn type=\"grid\" units=\"dms\" decimalPlaces=\"0\" showDirections=\"False\" "
                        + "showZeroMinutes=\"True\" showZeroSeconds=\"False\"/>" + suffix;
                    simple.Symbol = labelSym;
                }
            }
        }

        private static double ComputeInterval(MapFrame mapFrame, double[]? dataExtent)
        {
            try
            {
                Envelope? env = dataExtent != null && mapFrame.Map != null
                    ? EnvelopeBuilderEx.CreateEnvelope(dataExtent[0], dataExtent[1], dataExtent[2], dataExtent[3],
                                                       mapFrame.Map.SpatialReference)
                    : mapFrame.Map?.CalculateFullExtent();
                if (env == null || env.IsEmpty) return 1.0;
                var wgs = env.SpatialReference != null && !env.SpatialReference.IsGeographic
                    ? GeometryEngine.Instance.Project(env, SpatialReferences.WGS84) as Envelope
                    : env;
                var span = wgs != null ? Math.Max(wgs.Width, wgs.Height) : 0.0;
                double[] steps = { 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0 };
                var target = span / 4.5;
                foreach (var s in steps)
                {
                    if (s >= target) return s;
                }
                return 10.0;
            }
            catch (Exception)
            {
                return 1.0;
            }
        }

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

        /// <summary>
        /// Push a bottom legend slightly down when its top edge would sit on the frame's longitude
        /// labels, keeping a 6 mm clearance without pushing the legend through the page bottom.
        /// </summary>
        private static double[] ClearOfFrameGraticule(MapFrame frame, double[] rect,
                                                      List<string> warnings, string name)
        {
            if (rect == null || rect.Length != 4)
            {
                return rect ?? Array.Empty<double>();
            }
            var bounds = frame.GetBounds(true);
            var left = rect[0];
            var right = rect[0] + rect[2];
            if (right <= bounds.XMin || left >= bounds.XMax)
            {
                return rect;                                  // legend beside the frame, not underneath
            }
            var top = rect[1] + rect[3];
            if (rect[1] > bounds.YMin)
            {
                return rect;                                  // inset/overlay legend inside the frame
            }
            var requiredTop = bounds.YMin - LegendFrameClearanceMm;
            if (top <= requiredTop)
            {
                return rect;
            }
            var newY = rect[1] + (requiredTop - top);
            if (newY < 0.0)
            {
                newY = 0.0;                                   // never push the legend through the page bottom
            }
            var actualGap = bounds.YMin - (newY + rect[3]);
            if (actualGap + 1e-6 < LegendFrameClearanceMm)
            {
                warnings.Add(name + ": page bottom reached; graticule clearance is only "
                             + actualGap.ToString("0.0", CultureInfo.InvariantCulture) + " mm");
            }
            return new[] { rect[0], newY, rect[2], rect[3] };
        }

        private static Envelope Rect(double[] r) => EnvelopeBuilderEx.CreateEnvelope(r[0], r[1], r[0] + r[2], r[1] + r[3]);
        private static CIMRGBColor Rgb(int[] rgb, double alpha = 100.0) =>
            new CIMRGBColor { Values = new[] { (double)rgb[0], rgb[1], rgb[2], alpha } };

        private static CIMPolygonSymbol OutlineSymbol(double width) => new CIMPolygonSymbol
        {
            SymbolLayers = new CIMSymbolLayer[]
            {
                new CIMSolidFill { Color = new CIMRGBColor { Values = new[] { 0.0, 0.0, 0.0, 0.0 } }, Enable = true },
                new CIMSolidStroke { Color = Rgb(Ink), Width = width, Enable = true },
            },
        };

        private static CIMPolygonSymbol WhiteBoxSymbol() => new CIMPolygonSymbol
        {
            SymbolLayers = new CIMSymbolLayer[]
            {
                new CIMSolidFill { Color = new CIMRGBColor { Values = new[] { 255.0, 255.0, 255.0, 95.0 } }, Enable = true },
                new CIMSolidStroke { Color = Rgb(new[] { 60, 60, 60 }), Width = 0.65, Enable = true },
            },
        };

        private static CIMTextSymbol TextSym(double size, bool bold, string font, HorizontalAlignment align)
        {
            var s = SymbolFactory.Instance.ConstructTextSymbol(Rgb(Ink), size, font, bold ? "Bold" : "Regular");
            s.HorizontalAlignment = align;
            return s;
        }

        private static void AddText(Layout layout, string name, string text, double x, double y, double size,
                                    bool bold, string font, HorizontalAlignment align)
        {
            var pt = MapPointBuilderEx.CreateMapPoint(new Coordinate2D(x, y));
            ElementFactory.Instance.CreateTextGraphicElement(layout, TextType.PointText, pt,
                                                            TextSym(size, bold, font, align), text, name);
        }
    }
}
