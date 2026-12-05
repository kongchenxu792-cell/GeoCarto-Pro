using System;
using System.Collections.Generic;
using System.IO;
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
        private bool _projectOpen;
        private string? _projectPath;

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
            RequireProject();
            var created = !_maps.ContainsKey(name);
            _maps.TryAdd(name, new List<Dictionary<string, object?>>());
            return Task.FromResult((object)new Dictionary<string, object?>
            {
                ["map"] = name,
                ["created"] = created,
                ["clear_default_basemaps"] = clear,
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
            else if (styleKind == "point_symbol" || styleKind == "line_symbol")
            {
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
