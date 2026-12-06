using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using GeoCartoBridge;

namespace GeoCartoBridge.SelfCheck
{
    /// <summary>
    /// Hosts the real <see cref="HttpBridgeServer"/> with an in-memory executor.  Usage:
    /// <c>dotnet GeoCartoBridge.SelfCheck.dll [port] [token] [state-dir]</c>; port 0 (the default)
    /// lets the OS pick a free loopback port.  It prints "LISTENING &lt;port&gt;" once the listener is
    /// up and stops when its standard input is closed.
    /// </summary>
    internal static class Program
    {
        private static async Task<int> Main(string[] args)
        {
            var port = args.Length > 0 && int.TryParse(args[0], out var parsed) ? parsed : 0;
            var token = args.Length > 1 && args[1].Length > 0 ? args[1] : null;
            var stateDirectory = args.Length > 2 && args[2].Length > 0
                ? args[2]
                : Path.Combine(Path.GetTempPath(), "GeoCartoBridge-selfcheck-" + Guid.NewGuid().ToString("N"));
            var options = new BridgeOptions
            {
                Port = port,
                Token = token == null ? null : System.Text.Encoding.UTF8.GetBytes(token),
                StateDirectory = stateDirectory,
            };
            using var server = new HttpBridgeServer(new FakeExecutor(), options);
            if (!server.Start())
            {
                Console.Error.WriteLine("START FAILED: " + server.LastError);
                return 2;
            }
            Console.Out.WriteLine("LISTENING " + server.Port);
            Console.Out.Flush();
            await Console.In.ReadLineAsync();       // returns null when the Python side closes stdin
            return 0;
        }
    }

    /// <summary>In-memory stand-in for <c>ProOperations</c> with the same validation and error codes.</summary>
    internal sealed class FakeExecutor : IProOperationExecutor
    {
        private static readonly string[] Actions = { "clip", "project", "build_pyramids", "calculate_statistics" };
        private readonly Dictionary<string, List<Dictionary<string, object?>>> _maps = new(StringComparer.Ordinal);
        private readonly Dictionary<string, double[]> _layouts = new(StringComparer.Ordinal);
        private readonly Dictionary<string, int> _layoutElementCounts = new(StringComparer.Ordinal);
        private readonly Dictionary<string, Dictionary<string, FakeElement>> _layoutElements =
            new(StringComparer.Ordinal);
        private readonly Dictionary<string, List<Dictionary<string, object?>>> _pictures =
            new(StringComparer.Ordinal);
        private bool _projectOpen;
        private string? _projectPath;

        /// <summary>In-memory element used by the /layout/tweak_element self-check.</summary>
        private sealed class FakeElement
        {
            public double X { get; set; }
            public double Y { get; set; }
            public double Width { get; set; }
            public double Height { get; set; }
            public bool Visible { get; set; } = true;
            public bool IsText { get; set; }
            public string? Text { get; set; }
        }

        public Task<object> HealthAsync()
        {
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["api_version"] = BridgeContract.ApiVersion,
                ["pro_version"] = "selfcheck-host",
                ["addin_version"] = BridgeContract.AddInVersion,
                ["project_open"] = _projectOpen,
            });
        }

        public Task<object> StatusAsync()
        {
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["project_open"] = _projectOpen,
                ["project_path"] = _projectPath,
                ["maps"] = new List<string>(_maps.Keys),
                ["layouts"] = new List<string>(_layouts.Keys),
                ["active_view"] = null,
            });
        }

        public Task<object> EnsureProjectAsync(JsonElement body)
        {
            var aprxPath = BridgeBody.OptionalText(body, "aprx_path");
            var create = BridgeBody.Boolean(body, "create_if_missing", false);
            var switchProject = BridgeBody.Boolean(body, "switch_project", false);
            if (switchProject && string.IsNullOrWhiteSpace(aprxPath))
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "switch_project=true requires aprx_path");
            }
            if (_projectOpen)
            {
                if (switchProject && !string.IsNullOrWhiteSpace(aprxPath)
                    && !string.Equals(aprxPath, _projectPath, StringComparison.OrdinalIgnoreCase))
                {
                    _projectPath = aprxPath;
                    return Task.FromResult(Result(true, false, false, true));
                }
                return Task.FromResult(Result(true, false, false));
            }
            if (string.IsNullOrEmpty(aprxPath) && !create)
            {
                throw new BridgeException(409, BridgeContract.Codes.NoOpenProject,
                                          "No project is open; pass aprx_path or create_if_missing=true");
            }
            _projectPath = string.IsNullOrEmpty(aprxPath) ? "selfcheck_untitled.aprx" : aprxPath;
            _projectOpen = true;
            return Task.FromResult(Result(true, true, create));
        }

        public Task<object> CreateMapAsync(JsonElement body)
        {
            var name = BridgeBody.RequiredText(body, "name");
            var clear = BridgeBody.Boolean(body, "clear_default_basemaps", true);
            var basemap = BridgeBody.TextChoice(body, "basemap", BridgeContract.BasemapKinds, "none");
            RequireProject();
            var created = !_maps.ContainsKey(name);
            _maps.TryAdd(name, new List<Dictionary<string, object?>>());
            string? basemapLayer = null;
            if (basemap != "none" && _maps.TryGetValue(name, out var layers))
            {
                basemapLayer = basemap == "world_hillshade_light" ? "World Hillshade" : basemap;
                layers.Add(new Dictionary<string, object?>
                {
                    ["name"] = basemapLayer,
                    ["data_path"] = "basemap://" + basemap,
                    ["visible"] = true,
                });
            }
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["map"] = name,
                ["created"] = created,
                ["clear_default_basemaps"] = clear,
                ["basemap"] = basemap,
                ["basemap_layer"] = basemapLayer,
                ["warnings"] = new List<string>(),
                ["maps"] = new List<string>(_maps.Keys),
            });
        }

        public Task<object> AddLayerAsync(JsonElement body)
        {
            var mapName = BridgeBody.RequiredText(body, "map_name");
            var dataPath = BridgeBody.RequiredText(body, "data_path");
            var layerName = BridgeBody.OptionalText(body, "layer_name");
            var visible = BridgeBody.Boolean(body, "visible", true);
            RequireProject();
            if (!_maps.TryGetValue(mapName, out var layers))
            {
                throw new BridgeException(404, BridgeContract.Codes.MapNotFound, "Map '" + mapName + "' does not exist");
            }
            var name = string.IsNullOrEmpty(layerName) ? Path.GetFileName(dataPath) : layerName;
            var layer = new Dictionary<string, object?> { ["name"] = name, ["data_path"] = dataPath, ["visible"] = visible };
            layers.Add(layer);
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["map"] = mapName,
                ["layer"] = name,
                ["data_path"] = dataPath,
                ["visible"] = visible,
                ["layers"] = new List<Dictionary<string, object?>>(layers),
            });
        }

        public Task<object> CreateLayoutAsync(JsonElement body)
        {
            var name = BridgeBody.RequiredText(body, "name");
            var width = BridgeBody.PositiveNumber(body, "width_mm", 420.0);
            var height = BridgeBody.PositiveNumber(body, "height_mm", 297.0);
            var openView = BridgeBody.Boolean(body, "open_view", true);
            var template = BridgeBody.OptionalText(body, "template_pagx");
            if (!string.IsNullOrWhiteSpace(template) && !File.Exists(template))
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "template_pagx does not exist: " + template);
            }
            RequireProject();
            var created = !_layouts.ContainsKey(name);
            _layouts[name] = new[] { width, height };
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["layout"] = name,
                ["width_mm"] = width,
                ["height_mm"] = height,
                ["open_view"] = openView,
                ["template_pagx"] = string.IsNullOrWhiteSpace(template) ? null : template,
                ["created"] = created,
                ["layouts"] = new List<string>(_layouts.Keys),
            });
        }

        public Task<object> SaveLayoutTemplateAsync(JsonElement body)
        {
            var layoutName = BridgeBody.RequiredText(body, "layout_name");
            var outputPath = BridgeBody.RequiredText(body, "output_path");
            RequireProject();
            if (!_layouts.ContainsKey(layoutName))
            {
                throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                          "Layout '" + layoutName + "' does not exist");
            }
            try
            {
                var target = new FileInfo(outputPath);
                target.Directory?.Create();
                File.WriteAllBytes(target.FullName, System.Text.Encoding.UTF8.GetBytes(
                    "SELFCHECK pagx template of " + layoutName + "\n"));
                return Task.FromResult((object)new Dictionary<string, object?>
                {
                    ["layout"] = layoutName,
                    ["output_path"] = outputPath,
                    ["saved"] = true,
                    ["bytes"] = target.Length,
                });
            }
            catch (Exception ex) when (ex is IOException || ex is UnauthorizedAccessException)
            {
                throw new BridgeException(500, BridgeContract.Codes.ExportFailed,
                                          "The layout template could not be saved: " + ex.Message);
            }
        }

        public Task<object> ExportLayoutAsync(JsonElement body)
        {
            var layoutName = BridgeBody.RequiredText(body, "layout_name");
            var outputPath = BridgeBody.RequiredText(body, "output_path");
            var dpi = BridgeBody.PositiveNumber(body, "dpi", 300.0);
            RequireProject();
            if (!_layouts.ContainsKey(layoutName))
            {
                throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                          "Layout '" + layoutName + "' does not exist");
            }
            try
            {
                var target = new FileInfo(outputPath);
                target.Directory?.Create();
                File.WriteAllBytes(target.FullName, System.Text.Encoding.UTF8.GetBytes(
                    "SELFCHECK export of " + layoutName + " at " + dpi + " dpi\n"));
                var bytes = target.Length;
                return Task.FromResult((object)new Dictionary<string, object?>
                {
                    ["layout"] = layoutName,
                    ["output_path"] = outputPath,
                    ["dpi"] = dpi,
                    ["exported"] = true,
                    ["bytes"] = bytes,
                });
            }
            catch (Exception ex) when (ex is IOException || ex is UnauthorizedAccessException)
            {
                throw new BridgeException(500, BridgeContract.Codes.ExportFailed, "Export failed: " + ex.Message);
            }
        }

        public Task<object> SaveProjectAsync()
        {
            RequireProject();
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["saved"] = true,
                ["project_path"] = _projectPath,
            });
        }

        public Task<object> RunArcpyAsync(JsonElement body)
        {
            var action = BridgeBody.RequiredText(body, "action");
            var parameters = BridgeBody.Object(body, "params");
            RequireProject();
            var known = Array.FindIndex(Actions, a => string.Equals(a, action, StringComparison.OrdinalIgnoreCase)) >= 0;
            if (!known)
            {
                throw new BridgeException(400, BridgeContract.Codes.UnsupportedAction,
                                          "Unsupported action '" + action + "'; allowed: " + string.Join(", ", Actions));
            }
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["action"] = action,
                ["params"] = parameters.Clone(),
                ["result"] = new Dictionary<string, object?>
                {
                    ["action"] = action,
                    ["status"] = "ok",
                    ["mock"] = true,
                },
            });
        }

        public Task<object> StyleLayerAsync(JsonElement body)
        {
            var mapName = BridgeBody.RequiredText(body, "map_name");
            var layerName = BridgeBody.RequiredText(body, "layer_name");
            var styleKind = BridgeBody.RequiredText(body, "style_kind").ToLowerInvariant();
            if (Array.IndexOf(BridgeContract.StyleKinds, styleKind) < 0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "style_kind must be one of " + string.Join(", ", BridgeContract.StyleKinds));
            }
            RequireProject();
            if (!_maps.TryGetValue(mapName, out var layers))
            {
                throw new BridgeException(404, BridgeContract.Codes.MapNotFound,
                                          "Map '" + mapName + "' does not exist");
            }
            if (!layers.Exists(layer => string.Equals(layer["name"] as string, layerName, StringComparison.Ordinal)))
            {
                throw new BridgeException(404, BridgeContract.Codes.LayerNotFound,
                                          "Layer '" + layerName + "' does not exist in map '" + mapName + "'");
            }
            var classes = 1;
            if (styleKind == "raster_classify")
            {
                var breaks = BridgeBody.NumberArray(body, "breaks", true, 2);
                for (var index = 1; index < breaks.Count; index++)
                {
                    if (!(breaks[index] > breaks[index - 1]))
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "breaks must be strictly increasing");
                    }
                }
                BridgeBody.RgbArray(body, "colors", breaks.Count - 1);
                var labels = BridgeBody.OptionalTextArray(body, "labels");
                if (labels != null && labels.Count != breaks.Count - 1)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "labels must hold " + (breaks.Count - 1) + " labels");
                }
                classes = breaks.Count - 1;
            }
            else if (styleKind == "raster_unique")
            {
                classes = BridgeBody.UniqueValues(body, "unique_values").Count;
            }
            else if (styleKind == "polygon_unique")
            {
                BridgeBody.RequiredText(body, "field");
                classes = BridgeBody.UniqueValues(body, "unique_values").Count;
            }
            else if (styleKind == "polygon_graduated")
            {
                BridgeBody.RequiredText(body, "field");
                var breaks = BridgeBody.NumberArray(body, "breaks", true, 2);
                BridgeBody.RgbArray(body, "colors", breaks.Count - 1);
                classes = breaks.Count - 1;
            }
            else if (styleKind == "raster_stretch")
            {
                BridgeBody.RgbArrayAtLeast(body, "colors", 2);
                var minimum = BridgeBody.OptionalNumber(body, "min_value");
                var maximum = BridgeBody.OptionalNumber(body, "max_value");
                if (minimum.HasValue != maximum.HasValue)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "min_value and max_value must be provided together");
                }
                if (minimum.HasValue && maximum.HasValue && !(maximum.Value > minimum.Value))
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "max_value must be greater than min_value");
                }
                BridgeBody.OptionalText(body, "label_low");
                BridgeBody.OptionalText(body, "label_high");
            }
            else if (styleKind == "polygon_hatch")
            {
                BridgeBody.Rgb(body, "hatch_rgb", BridgeBody.Rgb(body, "outline_rgb", new[] { 25, 25, 25 }));
                BridgeBody.Number(body, "hatch_angle_deg", 45.0);
                BridgeBody.PositiveNumber(body, "hatch_separation_pt", 4.5);
                BridgeBody.PositiveNumber(body, "hatch_width_pt", 0.8);
                BridgeBody.PositiveNumber(body, "outline_width_pt", 1.0);
            }
            else if (styleKind == "point_symbol" || styleKind == "line_symbol")
            {
                if (styleKind == "point_symbol")
                {
                    var marker = (BridgeBody.OptionalText(body, "marker_style") ?? "circle").Trim().ToLowerInvariant();
                    if (Array.IndexOf(BridgeContract.MarkerStyles, marker) < 0)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "marker_style must be one of " + string.Join(", ", BridgeContract.MarkerStyles));
                    }
                }
                var fld = BridgeBody.OptionalText(body, "field");
                if (!string.IsNullOrWhiteSpace(fld))
                {
                    classes = styleKind == "point_symbol"
                        ? BridgeBody.UniqueValues(body, "unique_values").Count
                        : BridgeBody.NumberArray(body, "breaks", true, 2).Count - 1;
                }
            }
            else
            {
                BridgeBody.Rgb(body, "outline_rgb", new[] { 25, 25, 25 });
                BridgeBody.PositiveNumber(body, "outline_width_pt", 1.2);
            }
            var transparency = BridgeBody.Number(body, "transparency", 0.0);
            if (transparency < 0.0 || transparency > 100.0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "transparency must be a number in 0..100");
            }
            BridgeBody.OptionalText(body, "legend_heading");
            var resamplingText = BridgeBody.OptionalText(body, "resampling");
            string? resampling = string.IsNullOrWhiteSpace(resamplingText)
                ? null
                : resamplingText!.Trim().ToLowerInvariant();
            if (resampling != null && Array.IndexOf(BridgeContract.ResamplingModes, resampling) < 0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "resampling must be one of " + string.Join(", ", BridgeContract.ResamplingModes));
            }
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["map"] = mapName,
                ["layer"] = layerName,
                ["style_kind"] = styleKind,
                ["classes"] = classes,
                ["styled"] = true,
            });
        }

        public Task<object> AssembleAcademicLayoutAsync(JsonElement body)
        {
            var options = AcademicLayoutOptions.Parse(body);
            RequireProject();
            if (!_layouts.ContainsKey(options.LayoutName))
            {
                throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                          "Layout '" + options.LayoutName + "' does not exist");
            }
            if (!_maps.ContainsKey(options.MapName))
            {
                throw new BridgeException(404, BridgeContract.Codes.MapNotFound,
                                          "Map '" + options.MapName + "' does not exist");
            }
            var created = new List<string> { "neatline_outer", "neatline_inner", "map_frame_border", "map_frame" };
            var warnings = new List<string>();
            if (!string.IsNullOrWhiteSpace(options.LocatorMapName) && !_maps.ContainsKey(options.LocatorMapName!))
            {
                warnings.Add("locator_map: map '" + options.LocatorMapName + "' does not exist");
            }
            else if (!string.IsNullOrWhiteSpace(options.LocatorMapName))
            {
                created.Add("locator_frame");
            }
            created.Add("title");
            if (!string.IsNullOrWhiteSpace(options.SourceNote))
            {
                created.Add("source_note");
            }
            if (!string.IsNullOrWhiteSpace(options.CrsNote))
            {
                created.Add("crs_note");
            }
            if (options.Placements.ContainsKey("legend"))
            {
                created.Add("legend");
            }
            if (options.Placements.ContainsKey("scalebar"))
            {
                created.Add("scalebar");
            }
            if (options.Placements.ContainsKey("north_arrow"))
            {
                created.Add("north_arrow");
            }
            SeedAcademicElements(options, created);
            var cleared = options.ClearExisting && _layoutElementCounts.TryGetValue(options.LayoutName, out var previous)
                ? previous
                : 0;
            _layoutElementCounts[options.LayoutName] = created.Count;
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["layout"] = options.LayoutName,
                ["map"] = options.MapName,
                ["map_frame"] = "selfcheck_map_frame",
                ["elements_created"] = created,
                ["cleared_elements"] = cleared,
                ["warnings"] = warnings,
                ["assembled"] = true,
            });
        }

        public Task<object> AssembleMultipanelLayoutAsync(JsonElement body)
        {
            var options = MultipanelLayoutOptions.Parse(body);
            RequireProject();
            if (!_layouts.ContainsKey(options.LayoutName))
            {
                throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                          "Layout '" + options.LayoutName + "' does not exist");
            }
            var created = new List<string>();
            var warnings = new List<string>();
            foreach (var panel in options.Panels)
            {
                if (!_maps.ContainsKey(panel.MapName))
                {
                    warnings.Add(panel.Name + ": map '" + panel.MapName + "' does not exist");
                }
                else
                {
                    created.Add(panel.Name);
                }
            }
            foreach (var leg in options.Legends) created.Add(leg.Name);
            foreach (var sb in options.Scalebars) created.Add(sb.Name);
            foreach (var na in options.NorthArrows) created.Add(na.Name);
            for (var i = 0; i < options.ConnectorLines.Count; i++) created.Add("connector_" + (i + 1));
            SeedMultipanelElements(options);
            var cleared = options.ClearExisting && _layoutElementCounts.TryGetValue(options.LayoutName, out var previous)
                ? previous
                : 0;
            _layoutElementCounts[options.LayoutName] = created.Count;
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["layout"] = options.LayoutName,
                ["panels"] = options.Panels.Count,
                ["map_frame"] = options.Panels[0].Name,
                ["elements_created"] = created,
                ["cleared_elements"] = cleared,
                ["warnings"] = warnings,
                ["assembled"] = true,
            });
        }

        public Task<object> TweakLayoutElementAsync(JsonElement body)
        {
            var layoutName = BridgeBody.RequiredText(body, "layout_name");
            var elementName = BridgeBody.RequiredText(body, "element_name");
            var includeBackground = BridgeBody.Boolean(body, "include_background", true);
            var dx = BridgeBody.OptionalNumber(body, "dx_mm");
            var dy = BridgeBody.OptionalNumber(body, "dy_mm");
            var absoluteX = BridgeBody.OptionalNumber(body, "x_mm");
            var absoluteY = BridgeBody.OptionalNumber(body, "y_mm");
            var absoluteWidth = BridgeBody.OptionalNumber(body, "width_mm");
            var absoluteHeight = BridgeBody.OptionalNumber(body, "height_mm");
            var text = BridgeBody.OptionalText(body, "text");
            var visible = BridgeBody.OptionalBoolean(body, "visible");
            if (dx == null && dy == null && absoluteX == null && absoluteY == null
                && absoluteWidth == null && absoluteHeight == null && text == null && visible == null)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "at least one of dx_mm, dy_mm, x_mm, y_mm, width_mm, height_mm, text, visible is required");
            }
            if ((absoluteWidth.HasValue && absoluteWidth.Value <= 0.0)
                || (absoluteHeight.HasValue && absoluteHeight.Value <= 0.0))
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "width_mm and height_mm must be positive");
            }
            RequireProject();
            if (!_layouts.ContainsKey(layoutName))
            {
                throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                          "Layout '" + layoutName + "' does not exist");
            }
            if (!_layoutElements.TryGetValue(layoutName, out var elements)
                || !elements.TryGetValue(elementName, out var element))
            {
                var available = _layoutElements.TryGetValue(layoutName, out var known)
                    ? string.Join(", ", known.Keys.Take(12))
                    : string.Empty;
                throw new BridgeException(404, BridgeContract.Codes.ElementNotFound,
                                          "Element '" + elementName + "' does not exist in layout '"
                                          + layoutName + "'."
                                          + (available.Length == 0 ? string.Empty : " Available elements: " + available));
            }
            var oldX = element.X;
            var oldY = element.Y;
            var x = element.X;
            var y = element.Y;
            var width = element.Width;
            var height = element.Height;
            if (dx.HasValue) x += dx.Value;
            if (dy.HasValue) y += dy.Value;
            if (absoluteX.HasValue) x = absoluteX.Value;
            if (absoluteY.HasValue) y = absoluteY.Value;
            if (absoluteWidth.HasValue) width = absoluteWidth.Value;
            if (absoluteHeight.HasValue) height = absoluteHeight.Value;
            if (text != null && !element.IsText)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "'" + elementName + "' is not a text element; text can only be changed on title/source_note/crs_note elements");
            }
            var deltaX = x - oldX;
            var deltaY = y - oldY;
            element.X = x;
            element.Y = y;
            element.Width = width;
            element.Height = height;
            if (text != null) element.Text = text;
            if (visible.HasValue) element.Visible = visible.Value;
            if (includeBackground)
            {
                if (!elements.TryGetValue(elementName + "_background", out var background))
                {
                    elements.TryGetValue(elementName + "_bg", out background);
                }
                if (background != null)
                {
                    background.X += deltaX;
                    background.Y += deltaY;
                    if (visible.HasValue) background.Visible = visible.Value;
                }
            }
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["layout"] = layoutName,
                ["element"] = elementName,
                ["x_mm"] = element.X,
                ["y_mm"] = element.Y,
                ["width_mm"] = element.Width,
                ["height_mm"] = element.Height,
                ["visible"] = element.Visible,
                ["text"] = element.Text,
                ["tweaked"] = true,
            });
        }

        public Task<object> AddLayoutPictureAsync(JsonElement body)
        {
            var layoutName = BridgeBody.RequiredText(body, "layout_name");
            var imageText = BridgeBody.RequiredText(body, "image_path");
            var imagePath = Path.GetFullPath(imageText.Trim());
            var rect = BridgeBody.Rect(body, "rect", Array.Empty<double>());
            if (rect.Length != 4)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "rect must be [x_mm, y_mm, width_mm, height_mm]");
            }
            var nameRaw = BridgeBody.OptionalText(body, "name");
            var elementName = string.IsNullOrWhiteSpace(nameRaw) ? "picture" : nameRaw!.Trim();
            var extension = Path.GetExtension(imagePath).ToLowerInvariant();
            if (extension != ".png" && extension != ".jpg" && extension != ".jpeg"
                && extension != ".bmp" && extension != ".tif" && extension != ".tiff")
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "image_path must be a PNG, JPG, BMP or TIFF file");
            }
            if (!File.Exists(imagePath))
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "image_path does not exist: " + imagePath);
            }
            var hasCard = HasProperty(body, "border_rgb") || HasProperty(body, "border_width_pt")
                          || HasProperty(body, "background_rgb");
            BridgeBody.Rgb(body, "border_rgb", new[] { 90, 90, 90 });
            BridgeBody.PositiveNumber(body, "border_width_pt", 0.8);
            BridgeBody.Rgb(body, "background_rgb", new[] { 255, 255, 255 });
            RequireProject();
            if (!_layouts.ContainsKey(layoutName))
            {
                throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                          "Layout '" + layoutName + "' does not exist");
            }
            if (!_pictures.TryGetValue(layoutName, out var pictures))
            {
                pictures = new List<Dictionary<string, object?>>();
                _pictures[layoutName] = pictures;
            }
            pictures.RemoveAll(row => string.Equals(row["element"] as string, elementName, StringComparison.Ordinal));
            pictures.Add(new Dictionary<string, object?>
            {
                ["element"] = elementName,
                ["image_path"] = imagePath,
                ["rect"] = rect,
            });
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["layout"] = layoutName,
                ["element"] = elementName,
                ["image_path"] = imagePath,
                ["rect"] = rect,
                ["card"] = hasCard,
                ["created"] = true,
            });
        }

        private static bool HasProperty(JsonElement body, string key)
        {
            return body.ValueKind == JsonValueKind.Object && body.TryGetProperty(key, out var value)
                   && value.ValueKind != JsonValueKind.Null;
        }

        private static FakeElement ElementFromRect(double[] rect, double fallbackWidth, double fallbackHeight)
        {
            if (rect == null || rect.Length != 4)
            {
                return new FakeElement { X = 20.0, Y = 20.0, Width = fallbackWidth, Height = fallbackHeight };
            }
            return new FakeElement
            {
                X = rect[0],
                Y = rect[1],
                Width = rect[2],
                Height = rect[3],
            };
        }

        private static FakeElement CloneElement(FakeElement source)
        {
            return new FakeElement
            {
                X = source.X, Y = source.Y, Width = source.Width, Height = source.Height,
                Visible = source.Visible, IsText = source.IsText, Text = source.Text,
            };
        }

        private void SeedAcademicElements(AcademicLayoutOptions options, List<string> created)
        {
            var elements = new Dictionary<string, FakeElement>(StringComparer.Ordinal);
            foreach (var name in created)
            {
                elements[name] = new FakeElement { X = 20.0, Y = 20.0, Width = 60.0, Height = 30.0 };
            }
            elements["map_frame"] = ElementFromRect(options.FrameRect, 368.4, 242.4);
            elements["title"] = new FakeElement
            {
                X = options.FrameRect[0] + options.FrameRect[2] / 2.0,
                Y = options.FrameRect[1] + options.FrameRect[3],
                Width = 200.0, Height = 14.0, IsText = true, Text = options.Title,
            };
            if (!string.IsNullOrWhiteSpace(options.SourceNote))
            {
                elements["source_note"] = new FakeElement
                {
                    X = options.FrameRect[0], Y = options.FrameRect[1] - 11.0,
                    Width = 150.0, Height = 8.0, IsText = true, Text = options.SourceNote,
                };
            }
            if (!string.IsNullOrWhiteSpace(options.CrsNote))
            {
                elements["crs_note"] = new FakeElement
                {
                    X = options.FrameRect[0] + options.FrameRect[2] - 150.0,
                    Y = options.FrameRect[1] - 11.0,
                    Width = 150.0, Height = 8.0, IsText = true, Text = options.CrsNote,
                };
            }
            SeedPlacement(elements, options.Placements, "legend", "legend", 68.0, 72.0);
            SeedPlacement(elements, options.Placements, "scalebar", "scalebar", 72.0, 16.0);
            SeedPlacement(elements, options.Placements, "north_arrow", "north_arrow", 12.0, 22.0);
            SeedPlacement(elements, options.Placements, "locator", "locator_frame", 60.0, 50.0);
            foreach (var name in new[] { "legend", "scalebar", "locator_frame" })
            {
                if (elements.TryGetValue(name, out var source))
                {
                    elements[name + "_background"] = CloneElement(source);
                }
            }
            _layoutElements[options.LayoutName] = elements;
        }

        private void SeedMultipanelElements(MultipanelLayoutOptions options)
        {
            var elements = new Dictionary<string, FakeElement>(StringComparer.Ordinal);
            foreach (var panel in options.Panels)
            {
                elements[panel.Name] = ElementFromRect(panel.Rect, 100.0, 80.0);
            }
            foreach (var legend in options.Legends)
            {
                var element = ElementFromRect(legend.Rect, 68.0, 72.0);
                elements[legend.Name] = element;
                elements[legend.Name + "_bg"] = CloneElement(element);
            }
            foreach (var scalebar in options.Scalebars)
            {
                var element = ElementFromRect(scalebar.Rect, 60.0, 16.0);
                elements[scalebar.Name] = element;
                elements[scalebar.Name + "_bg"] = CloneElement(element);
            }
            foreach (var arrow in options.NorthArrows)
            {
                elements[arrow.Name] = ElementFromRect(arrow.Rect, 12.0, 22.0);
            }
            elements["map_frame"] = options.Panels.Count > 0
                ? CloneElement(elements[options.Panels[0].Name])
                : new FakeElement();
            if (!string.IsNullOrWhiteSpace(options.Title))
            {
                elements["title"] = new FakeElement
                {
                    X = 150.0, Y = 270.0, Width = 120.0, Height = 14.0,
                    IsText = true, Text = options.Title,
                };
            }
            _layoutElements[options.LayoutName] = elements;
        }

        private static void SeedPlacement(Dictionary<string, FakeElement> elements,
                                          Dictionary<string, double[]> placements, string key,
                                          string elementName, double width, double height)
        {
            if (placements.TryGetValue(key, out var rect) && rect.Length == 4)
            {
                elements[elementName] = ElementFromRect(rect, width, height);
            }
        }

        private object Result(bool open, bool opened, bool created, bool switched = false)
        {
            return new Dictionary<string, object?>
            {
                ["project_open"] = open,
                ["project_path"] = _projectPath,
                ["opened"] = opened,
                ["created"] = created,
                ["switched"] = switched,
            };
        }

        private void RequireProject()
        {
            if (!_projectOpen)
            {
                throw new BridgeException(409, BridgeContract.Codes.NoOpenProject,
                                          "ArcGIS Pro is running but no project is open");
            }
        }
    }
}
