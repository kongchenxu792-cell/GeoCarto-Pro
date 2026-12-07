using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using ArcGIS.Core.CIM;
using ArcGIS.Core.Geometry;
using ArcGIS.Desktop.Layouts;
using ArcGIS.Desktop.Mapping;

namespace GeoCartoBridge
{
    /// <summary>
    /// One parsed in-place layout edit.  Every field is optional; the selector fields are used only
    /// by <c>POST /layout/batch_tweak</c>.  All validation happens before a QueuedTask is opened.
    /// </summary>
    public sealed class LayoutEdit
    {
        public double? Dx { get; private set; }
        public double? Dy { get; private set; }
        public double? X { get; private set; }
        public double? Y { get; private set; }
        public double? Width { get; private set; }
        public double? Height { get; private set; }
        public string? Text { get; private set; }
        public bool? Visible { get; private set; }
        public bool IncludeBackground { get; private set; } = true;

        public string? FontName { get; private set; }
        public double? FontSizePt { get; private set; }
        public bool? Bold { get; private set; }
        public bool? Italic { get; private set; }
        public int[]? ColorRgb { get; private set; }

        public string? ScalebarStyle { get; private set; }
        public string? ScalebarUnit { get; private set; }
        public int? ScalebarDivisions { get; private set; }
        public int? ScalebarSubdivisions { get; private set; }
        public string? NorthArrowStyle { get; private set; }

        public string? LegendTitle { get; private set; }
        public double? LegendTitlePt { get; private set; }
        public double? LegendItemPt { get; private set; }
        public int? LegendColumns { get; private set; }
        public bool? LegendShowLayerName { get; private set; }
        public bool? LegendShowHeading { get; private set; }
        public List<string>? LegendExcludeLayers { get; private set; }
        public double? PatchWidthPt { get; private set; }
        public double? PatchHeightPt { get; private set; }

        public double? GraticuleSizePt { get; private set; }
        public string? GraticuleFont { get; private set; }
        public double? GraticuleInterval { get; private set; }
        public bool? GraticuleVisible { get; private set; }

        public string? ElementName { get; private set; }
        public List<string>? ElementNames { get; private set; }
        public string? MatchKind { get; private set; }
        public string? MatchPrefix { get; private set; }
        public string? MatchSuffix { get; private set; }

        public bool HasAnyEdit =>
            Dx != null || Dy != null || X != null || Y != null || Width != null || Height != null
            || Text != null || Visible != null || FontName != null || FontSizePt != null
            || Bold != null || Italic != null || ColorRgb != null || ScalebarStyle != null
            || ScalebarUnit != null || ScalebarDivisions != null || ScalebarSubdivisions != null
            || NorthArrowStyle != null || LegendTitle != null || LegendTitlePt != null
            || LegendItemPt != null || LegendColumns != null || LegendShowLayerName != null
            || LegendShowHeading != null || LegendExcludeLayers != null || PatchWidthPt != null
            || PatchHeightPt != null || GraticuleSizePt != null || GraticuleFont != null
            || GraticuleInterval != null || GraticuleVisible != null;

        public bool HasSelector => ElementName != null || ElementNames != null || MatchKind != null;

        public void SetMatchKind(string kind)
        {
            MatchKind = kind;
        }

        public static LayoutEdit Parse(JsonElement body, bool requireEdit)
        {
            var edit = new LayoutEdit
            {
                Dx = BridgeBody.OptionalNumber(body, "dx_mm"),
                Dy = BridgeBody.OptionalNumber(body, "dy_mm"),
                X = BridgeBody.OptionalNumber(body, "x_mm"),
                Y = BridgeBody.OptionalNumber(body, "y_mm"),
                Width = BridgeBody.OptionalNumber(body, "width_mm"),
                Height = BridgeBody.OptionalNumber(body, "height_mm"),
                Text = BridgeBody.OptionalText(body, "text"),
                Visible = BridgeBody.OptionalBoolean(body, "visible"),
                IncludeBackground = BridgeBody.Boolean(body, "include_background", true),
                FontName = BridgeBody.OptionalText(body, "font_name"),
                FontSizePt = BridgeBody.OptionalNumber(body, "font_size_pt"),
                Bold = BridgeBody.OptionalBoolean(body, "bold"),
                Italic = BridgeBody.OptionalBoolean(body, "italic"),
                ScalebarStyle = BridgeBody.OptionalText(body, "scalebar_style"),
                ScalebarUnit = BridgeBody.OptionalText(body, "scalebar_unit"),
                NorthArrowStyle = BridgeBody.OptionalText(body, "north_arrow_style"),
                LegendTitle = BridgeBody.OptionalText(body, "legend_title"),
                LegendTitlePt = BridgeBody.OptionalNumber(body, "legend_title_pt"),
                LegendItemPt = BridgeBody.OptionalNumber(body, "legend_item_pt"),
                GraticuleFont = BridgeBody.OptionalText(body, "graticule_font"),
                GraticuleInterval = BridgeBody.OptionalNumber(body, "graticule_interval"),
                GraticuleVisible = BridgeBody.OptionalBoolean(body, "graticule_visible"),
                ElementName = BridgeBody.OptionalText(body, "element_name"),
                ElementNames = BridgeBody.OptionalTextArray(body, "element_names"),
                MatchKind = BridgeBody.OptionalText(body, "match_kind"),
                MatchPrefix = BridgeBody.OptionalText(body, "match_prefix"),
                MatchSuffix = BridgeBody.OptionalText(body, "match_suffix"),
            };
            edit.Width = edit.Width ?? BridgeBody.OptionalNumber(body, "width_mm");
            edit.Height = edit.Height ?? BridgeBody.OptionalNumber(body, "height_mm");
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("color_rgb", out var color)
                && color.ValueKind != JsonValueKind.Null)
            {
                edit.ColorRgb = BridgeBody.Rgb(body, "color_rgb", new[] { 0, 0, 0 });
            }
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("scalebar_divisions", out var sd)
                && sd.ValueKind != JsonValueKind.Null)
            {
                edit.ScalebarDivisions = BridgeBody.Integer(body, "scalebar_divisions", 1, 1);
            }
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("scalebar_subdivisions", out var ss)
                && ss.ValueKind != JsonValueKind.Null)
            {
                edit.ScalebarSubdivisions = BridgeBody.Integer(body, "scalebar_subdivisions", 0, 0);
            }
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("legend_columns", out var lc)
                && lc.ValueKind != JsonValueKind.Null)
            {
                edit.LegendColumns = BridgeBody.Integer(body, "legend_columns", 1, 1);
            }
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("legend_show_layer_name", out var sl)
                && sl.ValueKind != JsonValueKind.Null)
            {
                edit.LegendShowLayerName = BridgeBody.OptionalBoolean(body, "legend_show_layer_name");
            }
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("legend_show_heading", out var sh)
                && sh.ValueKind != JsonValueKind.Null)
            {
                edit.LegendShowHeading = BridgeBody.OptionalBoolean(body, "legend_show_heading");
            }
            edit.LegendExcludeLayers = BridgeBody.OptionalTextArray(body, "legend_exclude_layers");
            edit.PatchWidthPt = BridgeBody.OptionalNumber(body, "patch_width_pt");
            edit.PatchHeightPt = BridgeBody.OptionalNumber(body, "patch_height_pt");
            edit.GraticuleSizePt = BridgeBody.OptionalNumber(body, "graticule_size_pt");

            if (edit.Width.HasValue && edit.Width.Value <= 0.0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "width_mm must be positive");
            }
            if (edit.Height.HasValue && edit.Height.Value <= 0.0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "height_mm must be positive");
            }
            foreach (var pair in new (string Name, double? Value)[]
                     {
                         ("font_size_pt", edit.FontSizePt), ("legend_title_pt", edit.LegendTitlePt),
                         ("legend_item_pt", edit.LegendItemPt), ("patch_width_pt", edit.PatchWidthPt),
                         ("patch_height_pt", edit.PatchHeightPt),
                         ("graticule_size_pt", edit.GraticuleSizePt),
                         ("graticule_interval", edit.GraticuleInterval),
                     })
            {
                if (pair.Value.HasValue && pair.Value.Value <= 0.0)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              pair.Name + " must be positive");
                }
            }
            if (edit.ScalebarUnit != null)
            {
                var unit = edit.ScalebarUnit.Trim().ToLowerInvariant();
                if (unit != "kilometers" && unit != "meters")
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "scalebar_unit must be one of kilometers, meters");
                }
                edit.ScalebarUnit = unit;
            }
            if (requireEdit && !edit.HasAnyEdit)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "at least one position, text, visibility or style field is required");
            }
            return edit;
        }
    }

    /// <summary>Reads and edits existing layout elements without rebuilding the map or layout.</summary>
    internal static class LayoutEditEngine
    {
        private static readonly string[] Kinds =
        {
            "text", "legend", "scalebar", "north_arrow", "map_frame", "picture", "graphic", "other",
        };

        public static string Kind(Element element)
        {
            if (element is TextElement) return "text";
            if (element is Legend) return "legend";
            if (element is ScaleBar) return "scalebar";
            if (element is NorthArrow) return "north_arrow";
            if (element is MapFrame) return "map_frame";
            if (element is PictureElement) return "picture";
            if (element is GraphicElement) return "graphic";
            return "other";
        }

        public static Dictionary<string, object?> Describe(Layout layout, Element element)
        {
            var bounds = element.GetBounds(true);
            var data = new Dictionary<string, object?>
            {
                ["name"] = element.Name,
                ["kind"] = Kind(element),
                ["visible"] = element.IsVisible,
                ["rect"] = new[] { bounds.XMin, bounds.YMin, bounds.Width, bounds.Height },
            };
            switch (element)
            {
                case TextElement:
                {
                    var graphic = (element as GraphicElement)?.GetGraphic() as CIMTextGraphic;
                    var symbol = graphic?.Symbol?.Symbol as CIMTextSymbol;
                    data["text"] = graphic?.Text;
                    data["font_name"] = symbol?.FontFamilyName;
                    data["font_size_pt"] = symbol?.Height;
                    var style = symbol?.FontStyleName ?? string.Empty;
                    data["bold"] = style.IndexOf("Bold", StringComparison.OrdinalIgnoreCase) >= 0;
                    data["italic"] = style.IndexOf("Italic", StringComparison.OrdinalIgnoreCase) >= 0;
                    data["color_rgb"] = ReadColor(symbol);
                    break;
                }
                case ScaleBar scaleBar:
                {
                    var definition = scaleBar.GetDefinition() as CIMScaleBar;
                    var symbol = definition?.LabelSymbol?.Symbol as CIMTextSymbol;
                    data["map_frame"] = scaleBar.MapFrame?.Name;
                    data["unit"] = UnitName(definition?.Units);
                    data["divisions"] = definition?.Divisions ?? 0;
                    data["subdivisions"] = definition?.Subdivisions ?? 0;
                    data["font_name"] = symbol?.FontFamilyName;
                    data["font_size_pt"] = symbol?.Height;
                    break;
                }
                case Legend legend:
                {
                    var definition = legend.GetDefinition() as CIMLegend;
                    var titleSymbol = definition?.TitleSymbol?.Symbol as CIMTextSymbol;
                    var itemSymbol = definition?.DefaultLegendItem?.LabelSymbol?.Symbol as CIMTextSymbol;
                    data["map_frame"] = legend.MapFrame?.Name;
                    data["title"] = definition?.Title;
                    data["columns"] = definition?.Columns ?? 1;
                    data["title_size_pt"] = titleSymbol?.Height;
                    data["item_size_pt"] = itemSymbol?.Height;
                    data["items"] = definition?.Items?
                        .Select(item => item.Name ?? string.Empty)
                        .Where(name => !string.IsNullOrWhiteSpace(name)).ToList()
                        ?? new List<string>();
                    break;
                }
                case NorthArrow northArrow:
                    data["map_frame"] = northArrow.MapFrame?.Name;
                    break;
                case MapFrame mapFrame:
                    data["map"] = mapFrame.Map?.Name;
                    data["has_graticule"] = mapFrame.GetGrids()?
                        .OfType<CIMGraticule>().Any(grid => grid.IsVisible) ?? false;
                    break;
            }
            return data;
        }

        public static Element Apply(Layout layout, Element element, LayoutEdit edit, List<string> warnings)
        {
            var current = element;
            var textElement = current as TextElement;
            if (edit.Text != null && textElement == null)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "'" + current.Name + "' is not a text element");
            }

            // 1) frame / position first, exactly like the legacy tweak path
            var bounds = current.GetBounds(true);
            var targetX = bounds.XMin;
            var targetY = bounds.YMin;
            var targetWidth = bounds.Width;
            var targetHeight = bounds.Height;
            if (edit.Dx.HasValue) targetX += edit.Dx.Value;
            if (edit.Dy.HasValue) targetY += edit.Dy.Value;
            if (edit.X.HasValue) targetX = edit.X.Value;
            if (edit.Y.HasValue) targetY = edit.Y.Value;
            if (edit.Width.HasValue) targetWidth = edit.Width.Value;
            if (edit.Height.HasValue) targetHeight = edit.Height.Value;
            if (Math.Abs(targetWidth - bounds.Width) > 1e-6) current.SetWidth(targetWidth);
            if (Math.Abs(targetHeight - bounds.Height) > 1e-6) current.SetHeight(targetHeight);
            var deltaX = targetX - bounds.XMin;
            var deltaY = targetY - bounds.YMin;
            if (Math.Abs(deltaX) > 1e-6) current.SetX(targetX);
            if (Math.Abs(deltaY) > 1e-6) current.SetY(targetY);

            // 2) text content + text style
            if (textElement != null)
            {
                var graphic = ((GraphicElement)textElement).GetGraphic() as CIMTextGraphic;
                if (graphic == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Text element '" + current.Name + "' has no text graphic");
                }
                if (edit.Text != null)
                {
                    graphic.Text = edit.Text;
                }
                var symbol = graphic.Symbol?.Symbol as CIMTextSymbol;
                if (symbol == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Text element '" + current.Name + "' has no text symbol");
                }
                var changed = false;
                if (edit.FontName != null) { symbol.FontFamilyName = edit.FontName; changed = true; }
                if (edit.FontSizePt.HasValue) { symbol.Height = edit.FontSizePt.Value; changed = true; }
                if (edit.Bold.HasValue || edit.Italic.HasValue) { ApplyFontStyle(symbol, edit.Bold, edit.Italic); changed = true; }
                if (edit.ColorRgb != null)
                {
                    symbol.Symbol = new CIMPolygonSymbol
                    {
                        SymbolLayers = new CIMSymbolLayer[]
                        {
                            new CIMSolidFill
                            {
                                Color = new CIMRGBColor
                                {
                                    Values = new double[] { edit.ColorRgb[0], edit.ColorRgb[1], edit.ColorRgb[2], 100.0 },
                                },
                                Enable = true,
                            },
                        },
                    };
                    changed = true;
                }
                if (changed || edit.Text != null)
                {
                    graphic.Symbol = symbol.MakeSymbolReference();
                    ((GraphicElement)current).SetGraphic(graphic);
                }
            }
            else if (edit.Bold.HasValue || edit.Italic.HasValue || edit.ColorRgb != null)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "bold, italic and color_rgb only apply to text elements");
            }

            // 3) scale bar style / units
            if (current is ScaleBar scaleBar)
            {
                if (edit.NorthArrowStyle != null || edit.LegendTitle != null || edit.LegendColumns != null
                    || edit.GraticuleInterval != null)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "one or more style fields do not apply to a scale bar");
                }
                if (edit.ScalebarStyle != null)
                {
                    current = ReplaceScaleBar(layout, scaleBar, edit);
                    scaleBar = (ScaleBar)current;
                }
                if (edit.ScalebarUnit != null || edit.ScalebarDivisions.HasValue
                    || edit.ScalebarSubdivisions.HasValue || edit.FontName != null || edit.FontSizePt.HasValue)
                {
                    var definition = scaleBar.GetDefinition() as CIMScaleBar
                                     ?? throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                                                  "Scale bar '" + scaleBar.Name + "' has no definition");
                    if (edit.ScalebarUnit != null)
                    {
                        var meters = edit.ScalebarUnit == "meters";
                        definition.Units = meters ? LinearUnit.Meters : LinearUnit.Kilometers;
                        definition.UnitLabel = meters ? "m" : "km";
                    }
                    if (edit.ScalebarDivisions.HasValue) definition.Divisions = edit.ScalebarDivisions.Value;
                    if (edit.ScalebarSubdivisions.HasValue) definition.Subdivisions = edit.ScalebarSubdivisions.Value;
                    if (edit.FontName != null || edit.FontSizePt.HasValue)
                    {
                        if (definition.LabelSymbol?.Symbol is CIMTextSymbol labelSymbol)
                        {
                            if (edit.FontName != null) labelSymbol.FontFamilyName = edit.FontName;
                            if (edit.FontSizePt.HasValue) labelSymbol.Height = edit.FontSizePt.Value;
                            definition.LabelSymbol = labelSymbol.MakeSymbolReference();
                        }
                        if (definition.UnitLabelSymbol?.Symbol is CIMTextSymbol unitSymbol)
                        {
                            if (edit.FontName != null) unitSymbol.FontFamilyName = edit.FontName;
                            if (edit.FontSizePt.HasValue) unitSymbol.Height = edit.FontSizePt.Value;
                            definition.UnitLabelSymbol = unitSymbol.MakeSymbolReference();
                        }
                    }
                    scaleBar.SetDefinition(definition);
                }
            }

            // 4) north arrow style
            if (current is NorthArrow northArrow)
            {
                if (edit.ScalebarStyle != null || edit.LegendTitle != null || edit.GraticuleInterval != null)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "one or more style fields do not apply to a north arrow");
                }
                if (edit.NorthArrowStyle != null)
                {
                    current = ReplaceNorthArrow(layout, northArrow, edit.NorthArrowStyle);
                }
            }

            // 5) legend definition
            if (current is Legend legend)
            {
                if (edit.ScalebarStyle != null || edit.NorthArrowStyle != null || edit.GraticuleInterval != null)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "one or more style fields do not apply to a legend");
                }
                ApplyLegend(legend, edit);
            }

            // 6) map frame graticule
            if (current is MapFrame mapFrame)
            {
                if (edit.ScalebarStyle != null || edit.NorthArrowStyle != null || edit.LegendTitle != null
                    || edit.LegendColumns != null)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "one or more style fields do not apply to a map frame");
                }
                ApplyGraticule(mapFrame, edit);
            }
            else if (edit.GraticuleSizePt != null || edit.GraticuleFont != null
                     || edit.GraticuleInterval != null || edit.GraticuleVisible != null)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "graticule fields only apply to a map frame");
            }

            // 7) visibility after styling
            if (edit.Visible.HasValue) current.SetVisible(edit.Visible.Value);
            if (edit.IncludeBackground)
            {
                var background = layout.FindElement(current.Name + "_background")
                                 ?? layout.FindElement(current.Name + "_bg");
                if (background != null)
                {
                    var backgroundBounds = background.GetBounds(true);
                    if (Math.Abs(deltaX) > 1e-6 || Math.Abs(deltaY) > 1e-6)
                    {
                        background.SetX(backgroundBounds.XMin + deltaX);
                        background.SetY(backgroundBounds.YMin + deltaY);
                    }
                    if (edit.Visible.HasValue) background.SetVisible(edit.Visible.Value);
                }
            }
            return current;
        }

        private static void ApplyLegend(Legend legend, LayoutEdit edit)
        {
            var definition = legend.GetDefinition() as CIMLegend
                             ?? throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                                          "Legend '" + legend.Name + "' has no definition");
            if (edit.LegendTitle != null) definition.Title = edit.LegendTitle;
            if (edit.LegendTitlePt.HasValue && definition.TitleSymbol?.Symbol is CIMTextSymbol title)
            {
                title.Height = edit.LegendTitlePt.Value;
                definition.TitleSymbol = title.MakeSymbolReference();
            }
            if (edit.LegendColumns.HasValue)
            {
                definition.Columns = edit.LegendColumns.Value;
                if (edit.LegendColumns.Value > 1) definition.FittingStrategy = LegendFittingStrategy.AdjustColumns;
            }
            if (edit.FontName != null || edit.FontSizePt.HasValue)
            {
                ApplySymbolFont(definition.TitleSymbol, edit.FontName, edit.FontSizePt);
            }
            var defaultItem = definition.DefaultLegendItem;
            if (defaultItem != null)
            {
                if (edit.LegendShowLayerName.HasValue) defaultItem.ShowLayerName = edit.LegendShowLayerName.Value;
                if (edit.LegendShowHeading.HasValue) defaultItem.ShowHeading = edit.LegendShowHeading.Value;
            }
            if (edit.LegendExcludeLayers != null)
            {
                var excluded = new HashSet<string>(edit.LegendExcludeLayers, StringComparer.OrdinalIgnoreCase);
                definition.ExcludedLayers = edit.LegendExcludeLayers.ToArray();
                if (definition.Items != null)
                {
                    definition.Items = definition.Items
                        .Where(item => item?.Name == null || !excluded.Contains(item.Name)).ToArray();
                }
            }
            if (edit.PatchWidthPt.HasValue) definition.DefaultPatchWidth = edit.PatchWidthPt.Value;
            if (edit.PatchHeightPt.HasValue) definition.DefaultPatchHeight = edit.PatchHeightPt.Value;
            if (definition.Items != null)
            {
                foreach (var item in definition.Items)
                {
                    if (item == null) continue;
                    if (edit.LegendShowLayerName.HasValue) item.ShowLayerName = edit.LegendShowLayerName.Value;
                    if (edit.LegendShowHeading.HasValue) item.ShowHeading = edit.LegendShowHeading.Value;
                    if (edit.PatchWidthPt.HasValue) item.PatchWidth = edit.PatchWidthPt.Value;
                    if (edit.PatchHeightPt.HasValue) item.PatchHeight = edit.PatchHeightPt.Value;
                    if (edit.LegendItemPt.HasValue)
                    {
                        ResizeSymbol(item.LabelSymbol, edit.LegendItemPt.Value);
                        ResizeSymbol(item.HeadingSymbol, edit.LegendItemPt.Value);
                        ResizeSymbol(item.LayerNameSymbol, edit.LegendItemPt.Value);
                    }
                    if (edit.FontName != null || edit.FontSizePt.HasValue)
                    {
                        ApplySymbolFont(item.LabelSymbol, edit.FontName, edit.FontSizePt);
                        ApplySymbolFont(item.HeadingSymbol, edit.FontName, edit.FontSizePt);
                        ApplySymbolFont(item.LayerNameSymbol, edit.FontName, edit.FontSizePt);
                    }
                }
            }
            legend.SetDefinition(definition);
        }

        private static void ApplyGraticule(MapFrame mapFrame, LayoutEdit edit)
        {
            if (edit.GraticuleSizePt == null && edit.GraticuleFont == null
                && edit.GraticuleInterval == null && edit.GraticuleVisible == null)
            {
                return;
            }
            var grids = mapFrame.GetGrids();
            if (grids == null || grids.Length == 0)
            {
                return;
            }
            foreach (var grid in grids.OfType<CIMGraticule>())
            {
                if (edit.GraticuleVisible.HasValue) grid.IsVisible = edit.GraticuleVisible.Value;
                if (edit.GraticuleInterval.HasValue)
                {
                    grid.IsAutoScaled = false;
                    foreach (var line in grid.GridLines ?? Array.Empty<CIMGridLine>())
                    {
                        if (line.Pattern != null) line.Pattern.Interval = edit.GraticuleInterval.Value;
                    }
                }
                if (edit.GraticuleSizePt.HasValue || edit.GraticuleFont != null)
                {
                    foreach (var line in grid.GridLines ?? Array.Empty<CIMGridLine>())
                    {
                        ApplyGraticuleLabel(line.FromTick, edit);
                        ApplyGraticuleLabel(line.ToTick, edit);
                    }
                }
            }
            mapFrame.SetGrids(grids);
        }

        private static void ApplyGraticuleLabel(CIMExteriorTick? tick, LayoutEdit edit)
        {
            if (tick?.GridEndpoint?.GridLabelTemplate is CIMSimpleGridLabelTemplate template
                && template.Symbol?.Symbol is CIMTextSymbol symbol)
            {
                if (edit.GraticuleFont != null) symbol.FontFamilyName = edit.GraticuleFont;
                if (edit.GraticuleSizePt.HasValue) symbol.Height = edit.GraticuleSizePt.Value;
                template.Symbol = symbol.MakeSymbolReference();
            }
        }

        private static Element ReplaceScaleBar(Layout layout, ScaleBar old, LayoutEdit edit)
        {
            var bounds = old.GetBounds(true);
            var name = old.Name;
            var frame = old.MapFrame?.Name;
            var previous = old.GetDefinition() as CIMScaleBar;
            var item = FindScaleBarStyle(edit.ScalebarStyle!);
            if (item == null)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "scalebar_style '" + edit.ScalebarStyle + "' did not match any Pro scale bar style");
            }
            layout.DeleteElement(old);
            var created = ElementFactory.Instance.CreateMapSurroundElement(
                layout, EnvelopeBuilderEx.CreateEnvelope(bounds.XMin, bounds.YMin, bounds.XMax, bounds.YMax),
                new ScaleBarInfo { MapFrameName = frame ?? string.Empty, ScaleBarStyleItem = item }, name) as ScaleBar;
            if (created == null)
            {
                throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                          "The replacement scale bar could not be created");
            }
            if (previous != null && created.GetDefinition() is CIMScaleBar definition)
            {
                definition.Units = previous.Units;
                definition.UnitLabel = previous.UnitLabel;
                definition.Divisions = previous.Divisions;
                definition.Subdivisions = previous.Subdivisions;
                if (previous.LabelSymbol != null) definition.LabelSymbol = previous.LabelSymbol;
                if (previous.UnitLabelSymbol != null) definition.UnitLabelSymbol = previous.UnitLabelSymbol;
                created.SetDefinition(definition);
            }
            return created;
        }

        private static Element ReplaceNorthArrow(Layout layout, NorthArrow old, string style)
        {
            var bounds = old.GetBounds(true);
            var name = old.Name;
            var frame = old.MapFrame?.Name;
            var item = FindNorthArrowStyle(style);
            if (item == null)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "north_arrow_style '" + style + "' did not match any Pro north arrow style");
            }
            layout.DeleteElement(old);
            var created = ElementFactory.Instance.CreateMapSurroundElement(
                layout, EnvelopeBuilderEx.CreateEnvelope(bounds.XMin, bounds.YMin, bounds.XMax, bounds.YMax),
                new NorthArrowInfo { MapFrameName = frame ?? string.Empty, NorthArrowStyleItem = item }, name);
            if (created == null)
            {
                throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                          "The replacement north arrow could not be created");
            }
            return created;
        }

        private static ScaleBarStyleItem? FindScaleBarStyle(string style)
        {
            var key = style.Trim().ToLowerInvariant();
            var keywords = key switch
            {
                "alternating_1" => new[] { "Alternating Scale Bar 1 Metric", "公制黑白相间比例尺 1", "Alternating Scale Bar 1", "Alternating" },
                "alternating_2" => new[] { "Alternating Scale Bar 2 Metric", "公制黑白相间比例尺 2", "Alternating Scale Bar 2" },
                "single_line" => new[] { "Single Division Scale Bar", "单级比例尺", "Scale Line 1", "Single" },
                "double_line" => new[] { "Double Alternating Scale Bar 1 Metric", "双组交替比例尺", "Double" },
                "stepped" => new[] { "Stepped Scale Line", "阶梯比例尺", "Stepped" },
                "hollow" => new[] { "Hollow Scale Bar", "空心比例尺", "Hollow" },
                _ => new[] { style, style.Replace('_', ' ') },
            };
            return AcademicLayoutBuilder.SearchItemPublic(
                AcademicLayoutBuilder.FindStylePublic(), StyleHelper.SearchScaleBars, keywords);
        }

        private static NorthArrowStyleItem? FindNorthArrowStyle(string style)
        {
            var key = style.Trim().ToLowerInvariant();
            var keywords = key switch
            {
                "default" => new[] { "ArcGIS North Arrow 3", "指北针 3", "North Arrow 3", "North Arrow" },
                "compass" => new[] { "Compass North 1", "罗盘北 1", "Compass" },
                "compass_rose" => new[] { "EVC Compass Rose", "EVC 罗盘玫瑰", "Compass Rose", "Compass" },
                "simple" => new[] { "ArcGIS North Arrow 1", "指北针 1", "North Arrow 1", "North Arrow" },
                _ => new[] { style, style.Replace('_', ' ') },
            };
            return AcademicLayoutBuilder.SearchItemPublic(
                AcademicLayoutBuilder.FindStylePublic(), StyleHelper.SearchNorthArrows, keywords);
        }

        private static void ApplyFontStyle(CIMTextSymbol symbol, bool? bold, bool? italic)
        {
            var style = symbol.FontStyleName ?? string.Empty;
            var isBold = style.IndexOf("Bold", StringComparison.OrdinalIgnoreCase) >= 0;
            var isItalic = style.IndexOf("Italic", StringComparison.OrdinalIgnoreCase) >= 0;
            if (bold.HasValue) isBold = bold.Value;
            if (italic.HasValue) isItalic = italic.Value;
            symbol.FontStyleName = isBold && isItalic ? "Bold Italic"
                : isBold ? "Bold" : isItalic ? "Italic" : "Regular";
        }

        private static void ApplySymbolFont(CIMSymbolReference? reference, string? fontName, double? size)
        {
            if (reference?.Symbol is CIMTextSymbol symbol)
            {
                if (fontName != null) symbol.FontFamilyName = fontName;
                if (size.HasValue) symbol.Height = size.Value;
                reference.Symbol = symbol;
            }
        }

        private static void ResizeSymbol(CIMSymbolReference? reference, double size)
        {
            if (reference?.Symbol is CIMTextSymbol symbol)
            {
                symbol.Height = size;
                reference.Symbol = symbol;
            }
        }

        private static int[]? ReadColor(CIMTextSymbol? symbol)
        {
            if (symbol?.Symbol is CIMPolygonSymbol polygon)
            {
                foreach (var layer in polygon.SymbolLayers ?? Array.Empty<CIMSymbolLayer>())
                {
                    if (layer is CIMSolidFill fill && fill.Color is CIMRGBColor rgb && rgb.Values != null
                        && rgb.Values.Length >= 3)
                    {
                        return new[]
                        {
                            (int)Math.Round(rgb.Values[0]),
                            (int)Math.Round(rgb.Values[1]),
                            (int)Math.Round(rgb.Values[2]),
                        };
                    }
                }
            }
            return null;
        }

        private static string? UnitName(Unit? units)
        {
            if (units == null) return null;
            var name = units.Name ?? units.ToString() ?? string.Empty;
            if (name.IndexOf("Kilometer", StringComparison.OrdinalIgnoreCase) >= 0) return "kilometers";
            if (name.IndexOf("Meter", StringComparison.OrdinalIgnoreCase) >= 0) return "meters";
            return name.ToLowerInvariant();
        }
    }
}
