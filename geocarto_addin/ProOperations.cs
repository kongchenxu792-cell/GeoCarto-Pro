using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using System.Threading.Tasks;
using ArcGIS.Core.CIM;
using ArcGIS.Core.Geometry;
using ArcGIS.Desktop.Core;
using ArcGIS.Desktop.Core.Geoprocessing;
using ArcGIS.Desktop.Framework.Threading.Tasks;
using ArcGIS.Desktop.Layouts;
using ArcGIS.Desktop.Mapping;

namespace GeoCartoBridge
{
    /// <summary>
    /// The nine bridge operations implemented with the ArcGIS Pro SDK.  Access to Pro objects happens
    /// inside <c>QueuedTask.Run</c> (the Main CIM Thread); UI panes are opened through
    /// <c>ProApp.Panes</c> from there, as the Pro SDK samples do.  The exception is opening or creating
    /// a project (<see cref="EnsureProjectAsync"/>), which runs on the Pro UI thread.  Failures are
    /// reported as <see cref="BridgeException"/> with a protocol error code; the HTTP layer never sees
    /// a raw SDK exception.
    /// </summary>
    public sealed class ProOperations : IProOperationExecutor
    {
        /// <summary>Action -> geoprocessing tool and the request keys mapped to its parameters, in order.</summary>
        public static readonly IReadOnlyDictionary<string, GpAction> AllowedActions =
            new Dictionary<string, GpAction>(StringComparer.OrdinalIgnoreCase)
            {
                ["clip"] = new GpAction("Clip_analysis", "in_features", "clip_features", "out_feature_class"),
                ["project"] = new GpAction("Project_management", "in_dataset", "out_dataset", "out_coordinate_system"),
                ["build_pyramids"] = new GpAction("BuildPyramids_management", "in_raster_dataset"),
                ["calculate_statistics"] = new GpAction("CalculateStatistics_management", "in_raster_dataset", "xdim", "ydim"),
            };

        private static readonly TimeSpan PaneTimeout = TimeSpan.FromSeconds(3);
        private static string? _proVersion;

        /// <summary>One whitelisted geoprocessing action.</summary>
        public sealed class GpAction
        {
            public GpAction(string tool, params string[] keys)
            {
                Tool = tool;
                Keys = keys;
            }

            public string Tool { get; }
            public IReadOnlyList<string> Keys { get; }
        }

        // ------------------------------------------------------------------------------ health ----
        public Task<object> HealthAsync()
        {
            return QueuedTask.Run<object>(() =>
            {
                var data = new Dictionary<string, object?>
                {
                    ["status"] = "ok",
                    ["api_version"] = BridgeContract.ApiVersion,
                    ["pro_version"] = ProVersion,
                    ["addin_version"] = BridgeContract.AddInVersion,
                    ["project_open"] = Project.Current != null,
                };
                return data;
            });
        }

        // ------------------------------------------------------------------------------ status ----
        public Task<object> StatusAsync()
        {
            return QueuedTask.Run<object>(() =>
            {
                var project = Project.Current;      // null while Pro shows the start page
                var data = new Dictionary<string, object?>
                {
                    ["project_open"] = project != null,
                    ["project_path"] = ProjectPath(project),
                    ["maps"] = project == null ? new List<string>() : ItemNames<MapProjectItem>(project),
                    ["layouts"] = project == null ? new List<string>() : ItemNames<LayoutProjectItem>(project),
                    ["active_view"] = ActiveViewCaption(),
                };
                return data;
            });
        }

        // ----------------------------------------------------------------------- project/ensure ----
        /// <summary>
        /// Ensures a project is open.  A project that is already open is reported as it is unless the
        /// caller explicitly passes <c>switch_project=true</c> with a different <c>aprx_path</c>.  An
        /// authorised switch opens the existing .aprx (or creates it when <c>create_if_missing=true</c>)
        /// on the Pro UI thread and reports <c>switched=true</c>.  Only while Pro is on the start page
        /// does the request decide: 409 <c>NO_OPEN_PROJECT</c> when neither <c>aprx_path</c> nor
        /// <c>create_if_missing</c> is given, otherwise the project is created or opened.
        /// </summary>
        public Task<object> EnsureProjectAsync(JsonElement body)
        {
            var aprxPath = BridgeBody.OptionalText(body, "aprx_path");
            var createIfMissing = BridgeBody.Boolean(body, "create_if_missing", false);
            var switchProject = BridgeBody.Boolean(body, "switch_project", false);
            if (switchProject && string.IsNullOrWhiteSpace(aprxPath))
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "switch_project=true requires aprx_path");
            }
            return OnUiThreadAsync(async () =>
            {
                var project = Project.Current;
                var opened = false;
                var created = false;
                var switched = false;
                string? targetPath = null;
                if (switchProject)
                {
                    try
                    {
                        targetPath = Path.GetFullPath(aprxPath!.Trim());
                    }
                    catch (Exception ex)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "aprx_path is not a valid file path: " + ex.Message);
                    }
                }
                if (switchProject && targetPath != null && !IsCurrentProject(project, targetPath))
                {
                    try
                    {
                        if (File.Exists(targetPath))
                        {
                            project = await OpenProjectAtAsync(targetPath);
                            opened = true;
                        }
                        else if (createIfMissing)
                        {
                            project = await CreateProjectAtAsync(targetPath);
                            created = true;
                        }
                        else
                        {
                            throw new BridgeException(404, BridgeContract.Codes.NotFound,
                                                      "aprx_path does not exist: " + targetPath
                                                      + "; pass create_if_missing=true to create and switch to it");
                        }
                        project = Project.Current;
                        switched = true;
                    }
                    catch (Exception ex) when (!(ex is BridgeException))
                    {
                        throw new BridgeException(500, BridgeContract.Codes.ProjectFailed,
                                                  "Project could not be switched: " + ex.Message);
                    }
                }
                else if (project == null)
                {
                    if (string.IsNullOrWhiteSpace(aprxPath) && !createIfMissing)
                    {
                        throw new BridgeException(409, BridgeContract.Codes.NoOpenProject,
                                                  "No project is open; pass aprx_path or create_if_missing=true");
                    }
                    try
                    {
                        if (createIfMissing)
                        {
                            project = await CreateProjectAtAsync(aprxPath);
                            created = true;
                        }
                        else
                        {
                            project = await OpenProjectAtAsync(aprxPath!);
                            opened = true;
                        }
                        project = Project.Current;
                    }
                    catch (Exception ex) when (!(ex is BridgeException))
                    {
                        throw new BridgeException(500, BridgeContract.Codes.ProjectFailed,
                                                  "Project could not be " + (createIfMissing ? "created" : "opened") + ": " + ex.Message);
                    }
                }
                return new Dictionary<string, object?>
                {
                    ["project_open"] = project != null,
                    ["project_path"] = ProjectPath(project),
                    ["opened"] = opened,
                    ["created"] = created,
                    ["switched"] = switched,
                };
            });
        }

        // --------------------------------------------------------------------------- map/create ----
        public Task<object> CreateMapAsync(JsonElement body)
        {
            var name = BridgeBody.RequiredText(body, "name");
            var clearBasemaps = BridgeBody.Boolean(body, "clear_default_basemaps", true);
            var basemap = BridgeBody.TextChoice(body, "basemap", BridgeContract.BasemapKinds, "none");
            return QueuedTask.Run<object>(async () =>
            {
                var project = RequireProject();
                var map = MapFactory.Instance.CreateMap(name);
                if (map == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError, "Map could not be created");
                }
                if ((clearBasemaps || basemap != "none") && map.Layers.Count > 0)
                {
                    map.RemoveLayers(map.Layers.ToList());
                }
                var warnings = new List<string>();
                string? basemapLayer = null;
                if (basemap != "none")
                {
                    try
                    {
                        var layer = LayerFactory.Instance.CreateLayer(
                            new Uri(BasemapUrl(basemap)), map, map.Layers.Count, BasemapLayerName(basemap));
                        if (layer == null)
                        {
                            throw new InvalidOperationException("the basemap layer could not be created");
                        }
                        if (basemap == "world_hillshade_light")
                        {
                            layer.SetTransparency(50.0);
                        }
                        basemapLayer = layer.Name;
                    }
                    catch (Exception ex)
                    {
                        // A flaky network or a blocked arcgisonline.com must never fail map creation.
                        warnings.Add("basemap '" + basemap + "' could not be loaded: " + ex.Message);
                        BridgeLog.Error("basemap could not be loaded", ex);
                    }
                }
                try
                {
                    // The pane belongs to the WPF UI thread; QueuedTask.Run is the Main CIM Thread.
                    await OnUiThreadAsync(() => ProApp.Panes.CreateMapPaneAsync(map));
                }
                catch (Exception ex)
                {
                    BridgeLog.Error("map pane could not be opened", ex);
                }
                return new Dictionary<string, object?>
                {
                    ["map"] = map.Name,
                    ["created"] = true,
                    ["clear_default_basemaps"] = clearBasemaps,
                    ["basemap"] = basemap,
                    ["basemap_layer"] = basemapLayer,
                    ["warnings"] = warnings,
                    ["maps"] = ItemNames<MapProjectItem>(project),
                };
            });
        }

        private static string BasemapUrl(string basemap)
        {
            return basemap switch
            {
                "world_hillshade_light" =>
                    "https://services.arcgisonline.com/ArcGIS/rest/services/Elevation/World_Hillshade/MapServer",
                "light_gray" =>
                    "https://services.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer",
                "world_topo" =>
                    "https://services.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer",
                _ => string.Empty,
            };
        }

        private static string BasemapLayerName(string basemap)
        {
            return basemap switch
            {
                "world_hillshade_light" => "World Hillshade",
                "light_gray" => "Light Gray Canvas",
                "world_topo" => "World Topographic Map",
                _ => "Basemap",
            };
        }

        // ------------------------------------------------------------------------ map/add_layer ----
        public Task<object> AddLayerAsync(JsonElement body)
        {
            var mapName = BridgeBody.RequiredText(body, "map_name");
            var dataPath = BridgeBody.RequiredText(body, "data_path");
            var layerName = BridgeBody.OptionalText(body, "layer_name");
            var visible = BridgeBody.Boolean(body, "visible", true);
            var position = BridgeBody.TextChoice(body, "position", BridgeContract.LayerPositions, "top");
            double? transparency = null;
            if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("transparency", out var transProp)
                && transProp.ValueKind != JsonValueKind.Null)
            {
                var value = BridgeBody.Number(body, "transparency", 0.0);
                if (value < 0.0 || value > 100.0)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "transparency must be a number in 0..100");
                }
                transparency = value;
            }
            var legendHeadingRaw = BridgeBody.OptionalText(body, "legend_heading");
            var legendHeading = string.IsNullOrWhiteSpace(legendHeadingRaw) ? null : legendHeadingRaw!.Trim();
            var blendText = BridgeBody.OptionalText(body, "blend_mode");
            string? blendMode = string.IsNullOrWhiteSpace(blendText)
                ? null
                : blendText!.Trim().ToLowerInvariant();
            if (blendMode != null && blendMode != "normal" && blendMode != "multiply"
                && blendMode != "screen" && blendMode != "overlay" && blendMode != "darken"
                && blendMode != "lighten")
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "blend_mode must be one of normal, multiply, screen, overlay, darken, lighten");
            }
            return QueuedTask.Run<object>(() =>
            {
                var project = RequireProject();
                var item = project.GetItems<MapProjectItem>().FirstOrDefault(i => i.Name == mapName);
                if (item == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.MapNotFound,
                                              "Map '" + mapName + "' does not exist");
                }
                var map = item.GetMap();
                if (map == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Map '" + mapName + "' could not be opened");
                }
                var finalName = string.IsNullOrWhiteSpace(layerName)
                    ? (Path.GetFileName(dataPath) is { Length: > 0 } leaf ? leaf : dataPath)
                    : layerName!;
                Layer? layer;
                var layerIndex = position == "bottom" ? -1 : 0;
                try
                {
                    layer = LayerFactory.Instance.CreateLayer(DataUri(dataPath), map, layerIndex, finalName);
                }
                catch (Exception ex)
                {
                    throw new BridgeException(500, BridgeContract.Codes.LayerCreateFailed,
                                              "Layer could not be created from '" + dataPath + "': " + ex.Message);
                }
                if (layer == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.LayerCreateFailed,
                                              "Layer could not be created from '" + dataPath + "'");
                }
                layer.SetName(finalName);
                layer.SetVisibility(visible);
                if ((transparency.HasValue || blendMode != null) && layer.GetDefinition() is CIMBaseLayer baseLayer)
                {
                    if (transparency.HasValue)
                    {
                        baseLayer.Transparency = transparency.Value;
                    }
                    if (blendMode != null)
                    {
                        baseLayer.BlendingMode = ParseBlendMode(blendMode);
                    }
                    layer.SetDefinition(baseLayer);
                }
                return new Dictionary<string, object?>
                {
                    ["map"] = mapName,
                    ["layer"] = layer.Name,
                    ["data_path"] = dataPath,
                    ["visible"] = visible,
                    ["layers"] = map.Layers.Select(DescribeLayer).ToList(),
                };
            });
        }

        // ---------------------------------------------------------------------- layout/create ----
        /// <summary>
        /// Creates a layout, either from the A3 page size or from an imported <c>.pagx</c> template
        /// (<c>template_pagx</c>, 400 INVALID_REQUEST when the file does not exist).  The live layout
        /// view is opened on the WPF UI thread so Pro never warns "Needs to run on the GUI thread".
        /// </summary>
        public Task<object> CreateLayoutAsync(JsonElement body)
        {
            var name = BridgeBody.RequiredText(body, "name");
            var width = BridgeBody.PositiveNumber(body, "width_mm", 420.0);
            var height = BridgeBody.PositiveNumber(body, "height_mm", 297.0);
            var openView = BridgeBody.Boolean(body, "open_view", true);
            var templateText = BridgeBody.OptionalText(body, "template_pagx");
            var templatePath = string.IsNullOrWhiteSpace(templateText)
                ? null
                : Path.GetFullPath(templateText!.Trim());
            if (templatePath != null && !File.Exists(templatePath))
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "template_pagx does not exist: " + templatePath);
            }
            return QueuedTask.Run<object>(async () =>
            {
                var project = RequireProject();
                var layout = templatePath != null
                    ? CreateLayoutFromTemplate(project, templatePath)
                    : LayoutFactory.Instance.CreateLayout(width, height, LinearUnit.Millimeters);
                if (layout == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError, "Layout could not be created");
                }
                layout.SetName(name);
                if (openView)
                {
                    try
                    {
                        await OnUiThreadAsync(() => ProApp.Panes.CreateLayoutPaneAsync(layout));
                    }
                    catch (Exception ex)
                    {
                        BridgeLog.Error("layout pane could not be opened", ex);
                    }
                }
                return new Dictionary<string, object?>
                {
                    ["layout"] = layout.Name,
                    ["width_mm"] = width,
                    ["height_mm"] = height,
                    ["open_view"] = openView,
                    ["template_pagx"] = templatePath,
                    ["created"] = true,
                    ["layouts"] = ItemNames<LayoutProjectItem>(project),
                };
            });
        }

        /// <summary>
        /// Import a .pagx as a new layout item: ItemFactory creates the project item, AddItem imports it
        /// into the project, then the new LayoutProjectItem is looked up by its physical path.
        /// </summary>
        private static Layout? CreateLayoutFromTemplate(Project project, string fullPath)
        {
            var existing = project.GetItems<LayoutProjectItem>().Select(item => item.Name).ToList();
            Item? created;
            try
            {
                created = ItemFactory.Instance.Create(fullPath, ItemFactory.ItemType.PathItem);
            }
            catch (Exception ex)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "template_pagx could not be read: " + ex.Message);
            }
            if (created == null)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "template_pagx could not be imported: " + fullPath);
            }
            IProjectItem? importedItem = null;
            try
            {
                if (created is IProjectMultiItem multi)
                {
                    // An import may add more than one project item (a .pagx adds one layout).
                    var results = project.ImportItem(multi)?.ToList();
                    importedItem = results?.OfType<LayoutProjectItem>().FirstOrDefault()
                                   ?? results?.FirstOrDefault();
                }
                else if (created is IProjectItem single)
                {
                    if (!project.AddItem(single))
                    {
                        throw new InvalidOperationException("the project refused the imported item");
                    }
                    importedItem = single;
                }
                else
                {
                    throw new InvalidOperationException("the .pagx item cannot be added to a project");
                }
            }
            catch (Exception ex)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "template_pagx could not be imported: " + ex.Message);
            }
            var items = project.GetItems<LayoutProjectItem>().ToList();
            var imported = importedItem as LayoutProjectItem
                           ?? items.FirstOrDefault(item => SamePath(item.Path, fullPath)
                                                           || SamePath(item.PhysicalPath, fullPath))
                           ?? items.FirstOrDefault(item => !existing.Contains(item.Name))
                           ?? items.LastOrDefault();
            return imported?.GetLayout();
        }

        private static bool SamePath(string? left, string right)
        {
            return !string.IsNullOrEmpty(left) && string.Equals(left, right, StringComparison.OrdinalIgnoreCase);
        }

        // ---------------------------------------------------------------------- layout/export ----
        public Task<object> ExportLayoutAsync(JsonElement body)
        {
            var layoutName = BridgeBody.RequiredText(body, "layout_name");
            var outputPath = BridgeBody.RequiredText(body, "output_path");
            var dpi = BridgeBody.PositiveNumber(body, "dpi", 300.0);
            return QueuedTask.Run<object>(() =>
            {
                var project = RequireProject();
                var item = project.GetItems<LayoutProjectItem>().FirstOrDefault(i => i.Name == layoutName);
                if (item == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                              "Layout '" + layoutName + "' does not exist");
                }
                var layout = item.GetLayout();
                if (layout == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Layout '" + layoutName + "' could not be opened");
                }
                var fullPath = Path.GetFullPath(outputPath);
                var folder = Path.GetDirectoryName(fullPath);
                if (!string.IsNullOrEmpty(folder))
                {
                    Directory.CreateDirectory(folder);
                }
                var extension = Path.GetExtension(fullPath).ToLowerInvariant();
                ExportFormat format = extension == ".pdf"
                    ? new PDFFormat()
                    : new PNGFormat();
                format.OutputFileName = fullPath;
                format.Resolution = (int)Math.Round(dpi);
                try
                {
                    layout.Export(format);
                }
                catch (Exception ex)
                {
                    throw new BridgeException(500, BridgeContract.Codes.ExportFailed,
                                              "Export failed: " + ex.Message);
                }
                var info = new FileInfo(fullPath);
                var bytes = info.Exists ? info.Length : 0L;
                if (bytes == 0L)
                {
                    throw new BridgeException(500, BridgeContract.Codes.ExportFailed,
                                              "Export produced no file at " + fullPath);
                }
                return new Dictionary<string, object?>
                {
                    ["layout"] = layoutName,
                    ["output_path"] = outputPath,
                    ["dpi"] = dpi,
                    ["exported"] = true,
                    ["bytes"] = bytes,
                };
            });
        }

        // ------------------------------------------------------------------------ project/save ----
        public Task<object> SaveProjectAsync()
        {
            return OnUiThreadAsync(async () =>
            {
                var project = RequireProject();
                try
                {
                    await project.SaveAsync();          // UI-thread call: avoids cross-thread WPF ownership error
                }
                catch (Exception ex)
                {
                    throw new BridgeException(500, BridgeContract.Codes.ProjectFailed,
                                              "Project could not be saved: " + ex.Message);
                }
                return new Dictionary<string, object?>
                {
                    ["saved"] = true,
                    ["project_path"] = ProjectPath(project),
                };
            });
        }

        // --------------------------------------------------------------------------- arcpy/run ----
        /// <summary>
        /// Run one whitelisted geoprocessing tool.  The request only names the action and the values
        /// of its declared parameters; the tool path is taken from <see cref="AllowedActions"/>, so no
        /// script, command or arbitrary tool name can ever reach Pro.
        /// </summary>
        public Task<object> RunArcpyAsync(JsonElement body)
        {
            var action = BridgeBody.RequiredText(body, "action");
            var parameters = BridgeBody.Object(body, "params");
            if (!AllowedActions.TryGetValue(action, out var gp))
            {
                throw new BridgeException(400, BridgeContract.Codes.UnsupportedAction,
                                          "Unsupported action '" + action + "'; allowed: "
                                          + string.Join(", ", AllowedActions.Keys.OrderBy(k => k, StringComparer.OrdinalIgnoreCase)));
            }
            var values = new List<string>();
            foreach (var key in gp.Keys)
            {
                if (!parameters.TryGetProperty(key, out var value) || value.ValueKind == JsonValueKind.Null)
                {
                    continue;                                           // optional parameter left at its default
                }
                values.Add(ParameterText(key, value));
            }
            var captured = values.ToList();
            return QueuedTask.Run<object>(async () =>
            {
                RequireProject();
                IGPResult result;
                try
                {
                    result = await Geoprocessing.ExecuteToolAsync(gp.Tool, captured);
                }
                catch (Exception ex)
                {
                    throw new BridgeException(500, BridgeContract.Codes.GpFailed,
                                              "Geoprocessing tool " + gp.Tool + " could not run: " + ex.Message);
                }
                var messages = result.Messages?.Select(m => m.Text).ToList() ?? new List<string>();
                var status = result.IsFailed ? "error" : "ok";
                return new Dictionary<string, object?>
                {
                    ["action"] = action,
                    ["params"] = parameters.Clone(),
                    ["result"] = new Dictionary<string, object?>
                    {
                        ["action"] = action,
                        ["status"] = status,
                        ["tool"] = gp.Tool,
                        ["return_value"] = result.ReturnValue,
                        ["values"] = result.Values?.ToList() ?? new List<string>(),
                        ["error_code"] = result.ErrorCode,
                        ["messages"] = messages,
                    },
                };
            });
        }

        // ------------------------------------------------------------------------ layer/style ----
        /// <summary>
        /// Applies a classified, unique-value or hollow-outline style to a layer with the native Pro
        /// CIM (<c>Layer.GetDefinition</c> / <c>SetDefinition</c>).  The request is validated before
        /// the Pro thread is entered; the layer itself must exist (404 LAYER_NOT_FOUND).
        /// </summary>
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
            var legendHeadingRaw = BridgeBody.OptionalText(body, "legend_heading");
            var legendHeading = string.IsNullOrWhiteSpace(legendHeadingRaw) ? null : legendHeadingRaw!.Trim();
            var blendText = BridgeBody.OptionalText(body, "blend_mode");
            string? blendMode = string.IsNullOrWhiteSpace(blendText)
                ? null
                : blendText!.Trim().ToLowerInvariant();
            if (blendMode != null && blendMode != "normal" && blendMode != "multiply"
                && blendMode != "screen" && blendMode != "overlay" && blendMode != "darken"
                && blendMode != "lighten")
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "blend_mode must be one of normal, multiply, screen, overlay, darken, lighten");
            }
            List<double>? breaks = null;
            List<string>? labels = null;
            List<int[]>? colors = null;
            List<BridgeBody.UniqueValueEntry>? uniqueValues = null;
            string? field = null;
            var outline = new[] { 25, 25, 25 };
            var outlineWidth = 1.2;
            int[]? fillRgb = null;
            var fillAlpha = 100.0;
            string? labelField = null;
            var labelFont = "SimSun";
            var labelSizePt = 9.5;
            var labelColorRgb = new[] { 18, 18, 18 };
            var markerStyle = "circle";
            var sizePt = 7.0;
            List<double>? dashPattern = null;
            List<double>? lineWidths = null;
            var hatchRgb = new[] { 90, 90, 90 };
            var hatchAngle = 45.0;
            var hatchSeparationPt = 4.5;
            var hatchWidthPt = 0.8;
            double? stretchMin = null;
            double? stretchMax = null;
            string? stretchLabelLow = null;
            string? stretchLabelHigh = null;
            var classes = 1;

            // Optional shared vector labeling / outline controls
            if (styleKind is "polygon_outline" or "polygon_unique" or "polygon_graduated"
                or "polygon_hatch" or "point_symbol" or "line_symbol")
            {
                outline = BridgeBody.Rgb(body, "outline_rgb", new[] { 25, 25, 25 });
                outlineWidth = BridgeBody.PositiveNumber(body, "outline_width_pt",
                    styleKind is "polygon_unique" or "polygon_graduated" ? 0.5 : 1.2);
                if (body.ValueKind == JsonValueKind.Object && body.TryGetProperty("fill_rgb", out var fillProp)
                    && fillProp.ValueKind != JsonValueKind.Null)
                {
                    fillRgb = BridgeBody.Rgb(body, "fill_rgb", new[] { 215, 38, 38 });
                }
                fillAlpha = BridgeBody.Number(body, "fill_alpha", 100.0);
                if (fillAlpha < 0.0 || fillAlpha > 100.0)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "fill_alpha must be a number in 0..100");
                }
                var labelFieldRaw = BridgeBody.OptionalText(body, "label_field");
                labelField = string.IsNullOrWhiteSpace(labelFieldRaw) ? null : labelFieldRaw!.Trim();
                var labelFontRaw = BridgeBody.OptionalText(body, "label_font");
                if (!string.IsNullOrWhiteSpace(labelFontRaw))
                {
                    labelFont = labelFontRaw!.Trim();
                }
                labelSizePt = BridgeBody.PositiveNumber(body, "label_size_pt", 9.5);
                labelColorRgb = BridgeBody.Rgb(body, "label_color_rgb", new[] { 18, 18, 18 });
            }

            switch (styleKind)
            {
                case "raster_classify":
                    breaks = BridgeBody.NumberArray(body, "breaks", true, 2);
                    for (var index = 1; index < breaks.Count; index++)
                    {
                        if (!(breaks[index] > breaks[index - 1]))
                        {
                            throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                      "breaks must be strictly increasing");
                        }
                    }
                    colors = BridgeBody.RgbArray(body, "colors", breaks.Count - 1);
                    labels = BridgeBody.OptionalTextArray(body, "labels");
                    if (labels != null && labels.Count != breaks.Count - 1)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "labels must hold " + (breaks.Count - 1) + " labels");
                    }
                    labels ??= DefaultLabels(breaks);
                    classes = breaks.Count - 1;
                    break;
                case "raster_unique":
                    uniqueValues = BridgeBody.UniqueValues(body, "unique_values");
                    classes = uniqueValues.Count;
                    break;
                case "raster_stretch":
                    colors = BridgeBody.RgbArrayAtLeast(body, "colors", 2);
                    stretchMin = BridgeBody.OptionalNumber(body, "min_value");
                    stretchMax = BridgeBody.OptionalNumber(body, "max_value");
                    if (stretchMin.HasValue != stretchMax.HasValue)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "min_value and max_value must be provided together");
                    }
                    if (stretchMin.HasValue && stretchMax.HasValue && !(stretchMax.Value > stretchMin.Value))
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "max_value must be greater than min_value");
                    }
                    var lowRaw = BridgeBody.OptionalText(body, "label_low");
                    var highRaw = BridgeBody.OptionalText(body, "label_high");
                    stretchLabelLow = string.IsNullOrWhiteSpace(lowRaw) ? null : lowRaw!.Trim();
                    stretchLabelHigh = string.IsNullOrWhiteSpace(highRaw) ? null : highRaw!.Trim();
                    resampling ??= "bilinear";
                    classes = 1;
                    break;
                case "polygon_unique":
                    field = BridgeBody.RequiredText(body, "field");
                    uniqueValues = BridgeBody.UniqueValues(body, "unique_values");
                    classes = uniqueValues.Count;
                    break;
                case "polygon_graduated":
                    field = BridgeBody.RequiredText(body, "field");
                    breaks = BridgeBody.NumberArray(body, "breaks", true, 2);
                    for (var index = 1; index < breaks.Count; index++)
                    {
                        if (!(breaks[index] > breaks[index - 1]))
                        {
                            throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                      "breaks must be strictly increasing");
                        }
                    }
                    colors = BridgeBody.RgbArray(body, "colors", breaks.Count - 1);
                    labels = BridgeBody.OptionalTextArray(body, "labels");
                    if (labels != null && labels.Count != breaks.Count - 1)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "labels must hold " + (breaks.Count - 1) + " labels");
                    }
                    labels ??= DefaultLabels(breaks);
                    classes = breaks.Count - 1;
                    break;
                case "polygon_hatch":
                    outlineWidth = BridgeBody.PositiveNumber(body, "outline_width_pt", 1.0);
                    hatchRgb = BridgeBody.Rgb(body, "hatch_rgb", outline);
                    hatchAngle = BridgeBody.Number(body, "hatch_angle_deg", 45.0);
                    hatchSeparationPt = BridgeBody.PositiveNumber(body, "hatch_separation_pt", 4.5);
                    hatchWidthPt = BridgeBody.PositiveNumber(body, "hatch_width_pt", 0.8);
                    fillAlpha = BridgeBody.Number(body, "fill_alpha", 0.0);
                    if (fillAlpha < 0.0 || fillAlpha > 100.0)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "fill_alpha must be a number in 0..100");
                    }
                    classes = 1;
                    break;
                case "point_symbol":
                    markerStyle = (BridgeBody.OptionalText(body, "marker_style") ?? "circle").Trim().ToLowerInvariant();
                    if (Array.IndexOf(BridgeContract.MarkerStyles, markerStyle) < 0)
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "marker_style must be one of " + string.Join(", ", BridgeContract.MarkerStyles));
                    }
                    sizePt = BridgeBody.PositiveNumber(body, "size_pt", 7.0);
                    field = BridgeBody.OptionalText(body, "field");
                    if (!string.IsNullOrWhiteSpace(field))
                    {
                        field = field!.Trim();
                        uniqueValues = BridgeBody.UniqueValues(body, "unique_values");
                        classes = uniqueValues.Count;
                    }
                    break;
                case "line_symbol":
                    var dash = BridgeBody.NumberArray(body, "dash_pattern", false);
                    if (dash.Count > 0) dashPattern = dash;
                    field = BridgeBody.OptionalText(body, "field");
                    if (!string.IsNullOrWhiteSpace(field))
                    {
                        field = field!.Trim();
                        breaks = BridgeBody.NumberArray(body, "breaks", true, 2);
                        colors = BridgeBody.RgbArray(body, "colors", breaks.Count - 1);
                        labels = BridgeBody.OptionalTextArray(body, "labels") ?? DefaultLabels(breaks);
                        var widths = BridgeBody.NumberArray(body, "line_widths", false);
                        if (widths.Count == breaks.Count - 1) lineWidths = widths;
                        classes = breaks.Count - 1;
                    }
                    break;
                default:
                    break;
            }
            var payloadBreaks = breaks;
            var payloadLabels = labels;
            var payloadColors = colors;
            var payloadUnique = uniqueValues;
            var payloadField = field;
            var payloadOutline = outline;
            var payloadWidth = outlineWidth;
            var payloadFill = fillRgb;
            var payloadFillAlpha = fillAlpha;
            var payloadLabelField = labelField;
            var payloadLabelFont = labelFont;
            var payloadLabelSize = labelSizePt;
            var payloadLabelColor = labelColorRgb;
            var payloadLegendHeading = legendHeading;
            var payloadMarkerStyle = markerStyle;
            var payloadSizePt = sizePt;
            var payloadDash = dashPattern;
            var payloadLineWidths = lineWidths;
            var payloadHatchRgb = hatchRgb;
            var payloadHatchAngle = hatchAngle;
            var payloadHatchSeparation = hatchSeparationPt;
            var payloadHatchWidth = hatchWidthPt;
            var payloadStretchMin = stretchMin;
            var payloadStretchMax = stretchMax;
            var payloadStretchLow = stretchLabelLow;
            var payloadStretchHigh = stretchLabelHigh;
            var payloadClasses = classes;
            return QueuedTask.Run<object>(() =>
            {
                var project = RequireProject();
                var map = RequireMap(project, mapName);
                var layer = map.GetLayersAsFlattenedList()
                    .FirstOrDefault(item => string.Equals(item.Name, layerName, StringComparison.Ordinal));
                if (layer == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayerNotFound,
                                              "Layer '" + layerName + "' does not exist in map '" + mapName + "'");
                }
                try
                {
                    ApplyLayerStyle(layer, styleKind, payloadField, payloadBreaks, payloadLabels, payloadColors,
                                    payloadUnique, payloadOutline, payloadWidth, payloadFill, payloadFillAlpha,
                                    payloadLabelField, payloadLabelFont, payloadLabelSize, payloadLabelColor,
                                    payloadMarkerStyle, payloadSizePt, payloadDash, payloadLineWidths,
                                    payloadHatchRgb, payloadHatchAngle, payloadHatchSeparation, payloadHatchWidth,
                                    payloadStretchMin, payloadStretchMax, payloadStretchLow, payloadStretchHigh,
                                    payloadLegendHeading, transparency, resampling, blendMode);
                }
                catch (BridgeException)
                {
                    throw;
                }
                catch (Exception ex)
                {
                    throw new BridgeException(500, BridgeContract.Codes.StyleFailed,
                                              "The layer could not be styled: " + ex.Message);
                }
                return new Dictionary<string, object?>
                {
                    ["map"] = map.Name,
                    ["layer"] = layer.Name,
                    ["style_kind"] = styleKind,
                    ["classes"] = payloadClasses,
                    ["styled"] = true,
                };
            });
        }

        // ----------------------------------------------------------- layout/assemble_academic ----
        /// <summary>
        /// Builds the native academic layout on an existing layout: neatlines, map frame with camera
        /// and graticule, title, notes, legend, scale bar, north arrow and an optional locator map.
        /// Every decoration is guarded separately; failures land in the result's warnings.
        /// </summary>
        public Task<object> AssembleAcademicLayoutAsync(JsonElement body)
        {
            var options = AcademicLayoutOptions.Parse(body);
            return QueuedTask.Run<object>(async () =>
            {
                var project = RequireProject();
                var layoutItem = project.GetItems<LayoutProjectItem>().FirstOrDefault(i => i.Name == options.LayoutName);
                if (layoutItem == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                              "Layout '" + options.LayoutName + "' does not exist");
                }
                var layout = layoutItem.GetLayout();
                if (layout == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Layout '" + options.LayoutName + "' could not be opened");
                }
                var map = RequireMap(project, options.MapName);
                Map? locator = null;
                if (!string.IsNullOrWhiteSpace(options.LocatorMapName))
                {
                    var locatorItem = project.GetItems<MapProjectItem>()
                        .FirstOrDefault(i => i.Name == options.LocatorMapName);
                    locator = locatorItem?.GetMap();
                }
                // Ghost legends from a previous run must never bleed through the new assembly.
                var cleared = ClearLayoutElements(layout, options.ClearExisting);
                var result = AcademicLayoutBuilder.Assemble(layout, map, locator, options);
                if (locator == null && !string.IsNullOrWhiteSpace(options.LocatorMapName))
                {
                    result.Warnings.Add("locator_map: map '" + options.LocatorMapName + "' does not exist");
                }
                if (options.OpenView)
                {
                    try
                    {
                        await OnUiThreadAsync(() => ProApp.Panes.CreateLayoutPaneAsync(layout));
                    }
                    catch (Exception ex)
                    {
                        result.Warnings.Add("open_view: " + ex.Message);
                    }
                }
                return new Dictionary<string, object?>
                {
                    ["layout"] = layout.Name,
                    ["map"] = map.Name,
                    ["map_frame"] = result.MapFrameName,
                    ["elements_created"] = result.Created,
                    ["cleared_elements"] = cleared,
                    ["warnings"] = result.Warnings,
                    ["assembled"] = true,
                };
            });
        }

        // ------------------------------------------------------------- layout/save_template ----
        /// <summary>
        /// Save a layout as an ArcGIS Pro <c>.pagx</c> template with the native
        /// <c>Layout.SaveAsFile(path, overwrite: true)</c>.  Returns the real file size; a missing layout
        /// is a 404, a write failure or a zero-byte file a 500 EXPORT_FAILED.
        /// </summary>
        public Task<object> SaveLayoutTemplateAsync(JsonElement body)
        {
            var layoutName = BridgeBody.RequiredText(body, "layout_name");
            var outputPath = BridgeBody.RequiredText(body, "output_path");
            var fullPath = Path.GetFullPath(outputPath);
            return QueuedTask.Run<object>(() =>
            {
                var project = RequireProject();
                var item = project.GetItems<LayoutProjectItem>().FirstOrDefault(i => i.Name == layoutName);
                if (item == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                              "Layout '" + layoutName + "' does not exist");
                }
                var layout = item.GetLayout();
                if (layout == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Layout '" + layoutName + "' could not be opened");
                }
                var folder = Path.GetDirectoryName(fullPath);
                if (!string.IsNullOrEmpty(folder))
                {
                    Directory.CreateDirectory(folder);
                }
                try
                {
                    layout.SaveAsFile(fullPath, true);
                }
                catch (Exception ex)
                {
                    throw new BridgeException(500, BridgeContract.Codes.ExportFailed,
                                              "The layout template could not be saved: " + ex.Message);
                }
                // SaveAsFile appends ".pagx" when the requested name has no such suffix.
                if (!File.Exists(fullPath) && File.Exists(fullPath + ".pagx"))
                {
                    fullPath += ".pagx";
                }
                var info = new FileInfo(fullPath);
                var bytes = info.Exists ? info.Length : 0L;
                if (bytes == 0L)
                {
                    throw new BridgeException(500, BridgeContract.Codes.ExportFailed,
                                              "Saving the layout template produced no file at " + fullPath);
                }
                return new Dictionary<string, object?>
                {
                    ["layout"] = layoutName,
                    ["output_path"] = fullPath,
                    ["saved"] = true,
                    ["bytes"] = bytes,
                };
            });
        }

        // --------------------------------------------------------- layout/assemble_multipanel ----
        public Task<object> AssembleMultipanelLayoutAsync(JsonElement body)
        {
            var options = MultipanelLayoutOptions.Parse(body);
            return QueuedTask.Run<object>(async () =>
            {
                var project = RequireProject();
                var layoutItem = project.GetItems<LayoutProjectItem>()
                    .FirstOrDefault(item => item.Name == options.LayoutName);
                if (layoutItem == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                              "Layout '" + options.LayoutName + "' does not exist");
                }
                var layout = layoutItem.GetLayout();
                if (layout == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Layout '" + options.LayoutName + "' could not be opened");
                }
                var maps = new Dictionary<string, Map>(StringComparer.Ordinal);
                foreach (var item in project.GetItems<MapProjectItem>())
                {
                    var m = item.GetMap();
                    if (m != null)
                    {
                        maps[item.Name] = m;
                    }
                }
                AcademicLayoutResult assembled;
                var cleared = ClearLayoutElements(layout, options.ClearExisting);
                try
                {
                    assembled = MultipanelLayoutBuilder.Assemble(layout, maps, options);
                }
                catch (BridgeException)
                {
                    throw;
                }
                catch (Exception ex)
                {
                    throw new BridgeException(500, BridgeContract.Codes.LayoutAssembleFailed,
                                              "The multipanel layout could not be assembled: " + ex.Message);
                }
                if (options.OpenView)
                {
                    try
                    {
                        await OnUiThreadAsync(() => ProApp.Panes.CreateLayoutPaneAsync(layout));
                    }
                    catch (Exception ex)
                    {
                        assembled.Warnings.Add("open_view: " + ex.Message);
                    }
                }
                return new Dictionary<string, object?>
                {
                    ["layout"] = layout.Name,
                    ["panels"] = options.Panels.Count,
                    ["map_frame"] = assembled.MapFrameName,
                    ["elements_created"] = assembled.Created,
                    ["cleared_elements"] = cleared,
                    ["warnings"] = assembled.Warnings,
                    ["assembled"] = true,
                };
            });
        }

        // ------------------------------------------------------------ layout/tweak_element ----
        /// <summary>
        /// Nudge one existing layout element without re-assembling the page: relative or absolute
        /// millimetre placement/size, text content and visibility.  Runs on the MCT and optionally
        /// mirrors relative moves and visibility onto an existing "&lt;name&gt;_background" box.
        /// </summary>
        // ---------------------------------------------------------------- layout/inspect ----
        /// <summary>
        /// Read every element of an existing layout (or the active layout view when no name is given)
        /// with its kind, page rectangle and the type-specific properties needed for an in-place edit.
        /// </summary>
        public Task<object> InspectLayoutAsync(JsonElement body)
        {
            var layoutName = BridgeBody.OptionalText(body, "layout_name");
            return QueuedTask.Run<object>(async () =>
            {
                var project = RequireProject();
                Layout? layout = null;
                if (!string.IsNullOrWhiteSpace(layoutName))
                {
                    var item = project.GetItems<LayoutProjectItem>()
                        .FirstOrDefault(i => i.Name == layoutName!.Trim());
                    layout = item?.GetLayout();
                }
                else
                {
                    layout = await OnUiThreadFuncAsync(() => LayoutView.Active?.Layout);
                }
                if (layout == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                              string.IsNullOrWhiteSpace(layoutName)
                                                  ? "No active layout view and no layout_name was provided"
                                                  : "Layout '" + layoutName + "' does not exist");
                }
                var page = layout.GetPage();
                var elements = layout.GetElementsAsFlattenedList()
                    .Select(element => LayoutEditEngine.Describe(layout, element)).ToList();
                return new Dictionary<string, object?>
                {
                    ["layout"] = layout.Name,
                    ["page_width_mm"] = page.Width,
                    ["page_height_mm"] = page.Height,
                    ["element_count"] = elements.Count,
                    ["elements"] = elements,
                };
            });
        }

        // ---------------------------------------------------------------- layout/batch_tweak ----
        /// <summary>
        /// Apply a list of in-place edits to the same layout inside one QueuedTask transaction.
        /// Every edit can select one name, a name array, or a kind/prefix/suffix filter.
        /// </summary>
        public Task<object> BatchTweakLayoutAsync(JsonElement body)
        {
            var layoutName = BridgeBody.RequiredText(body, "layout_name");
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty("edits", out var editsElement)
                || editsElement.ValueKind != JsonValueKind.Array || editsElement.GetArrayLength() == 0)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "edits must be a non-empty array");
            }
            var edits = new List<LayoutEdit>();
            var index = 0;
            foreach (var editElement in editsElement.EnumerateArray())
            {
                if (editElement.ValueKind != JsonValueKind.Object)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "edits[" + index + "] must be an object");
                }
                var edit = LayoutEdit.Parse(editElement, true);
                var selectorCount = (edit.ElementName != null ? 1 : 0)
                                    + (edit.ElementNames != null ? 1 : 0)
                                    + (edit.MatchKind != null ? 1 : 0);
                if (selectorCount != 1)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "edits[" + index + "] needs exactly one of element_name, element_names or match_kind");
                }
                if (edit.MatchKind == null && (edit.MatchPrefix != null || edit.MatchSuffix != null))
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "edits[" + index + "].match_prefix/suffix require match_kind");
                }
                if (edit.MatchKind != null)
                {
                    var kind = edit.MatchKind.Trim().ToLowerInvariant();
                    if (kind != "text" && kind != "legend" && kind != "scalebar" && kind != "north_arrow"
                        && kind != "map_frame" && kind != "picture" && kind != "graphic")
                    {
                        throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                                  "edits[" + index + "].match_kind is not a supported element kind");
                    }
                    edit.SetMatchKind(kind);
                }
                if (edit.ElementNames != null && edit.ElementNames.Count == 0)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "edits[" + index + "].element_names must not be empty");
                }
                edits.Add(edit);
                index++;
            }
            return QueuedTask.Run<object>(() =>
            {
                var project = RequireProject();
                var item = project.GetItems<LayoutProjectItem>().FirstOrDefault(i => i.Name == layoutName);
                if (item == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                              "Layout '" + layoutName + "' does not exist");
                }
                var layout = item.GetLayout();
                if (layout == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Layout '" + layoutName + "' could not be opened");
                }
                var results = new List<Dictionary<string, object?>>();
                var warnings = new List<string>();
                var touched = new HashSet<string>(StringComparer.Ordinal);
                var editIndex = 0;
                foreach (var edit in edits)
                {
                    var targets = ResolveBatchTargets(layout, edit, editIndex, warnings);
                    if (targets.Count == 0)
                    {
                        warnings.Add("edit " + editIndex + " matched no layout elements");
                        editIndex++;
                        continue;
                    }
                    foreach (var target in targets)
                    {
                        var edited = LayoutEditEngine.Apply(layout, target, edit, warnings);
                        var bounds = edited.GetBounds(true);
                        results.Add(new Dictionary<string, object?>
                        {
                            ["element"] = edited.Name,
                            ["kind"] = LayoutEditEngine.Kind(edited),
                            ["x_mm"] = bounds.XMin,
                            ["y_mm"] = bounds.YMin,
                            ["width_mm"] = bounds.Width,
                            ["height_mm"] = bounds.Height,
                            ["visible"] = edited.IsVisible,
                            ["tweaked"] = true,
                        });
                        touched.Add(edited.Name);
                    }
                    editIndex++;
                }
                return new Dictionary<string, object?>
                {
                    ["layout"] = layout.Name,
                    ["tweaked_count"] = touched.Count,
                    ["results"] = results,
                    ["warnings"] = warnings,
                };
            });
        }

        private static List<Element> ResolveBatchTargets(Layout layout, LayoutEdit edit, int editIndex,
                                                         List<string> warnings)
        {
            var all = layout.GetElementsAsFlattenedList().ToList();
            if (edit.ElementName != null)
            {
                var exact = layout.FindElement(edit.ElementName);
                if (exact == null)
                {
                    warnings.Add("edit " + editIndex + ": element '" + edit.ElementName + "' does not exist");
                    return new List<Element>();
                }
                return new List<Element> { exact };
            }
            if (edit.ElementNames != null)
            {
                var found = new List<Element>();
                foreach (var name in edit.ElementNames)
                {
                    var exact = layout.FindElement(name);
                    if (exact == null)
                    {
                        warnings.Add("edit " + editIndex + ": element '" + name + "' does not exist");
                        continue;
                    }
                    found.Add(exact);
                }
                return found;
            }
            if (edit.MatchKind == null)
            {
                return new List<Element>();
            }
            return all.Where(element =>
            {
                if (!string.Equals(LayoutEditEngine.Kind(element), edit.MatchKind, StringComparison.OrdinalIgnoreCase))
                {
                    return false;
                }
                var name = element.Name ?? string.Empty;
                if (edit.MatchPrefix != null
                    && !name.StartsWith(edit.MatchPrefix, StringComparison.OrdinalIgnoreCase)) return false;
                if (edit.MatchSuffix != null
                    && !name.EndsWith(edit.MatchSuffix, StringComparison.OrdinalIgnoreCase)) return false;
                return true;
            }).ToList();
        }

        // -------------------------------------------------------------- layout/tweak_element ----
        public Task<object> TweakLayoutElementAsync(JsonElement body)
        {
            var layoutName = BridgeBody.RequiredText(body, "layout_name");
            var elementName = BridgeBody.RequiredText(body, "element_name");
            var edit = LayoutEdit.Parse(body, true);
            return QueuedTask.Run<object>(() =>
            {
                var project = RequireProject();
                var item = project.GetItems<LayoutProjectItem>().FirstOrDefault(i => i.Name == layoutName);
                if (item == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                              "Layout '" + layoutName + "' does not exist");
                }
                var layout = item.GetLayout();
                if (layout == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Layout '" + layoutName + "' could not be opened");
                }
                var element = layout.FindElement(elementName);
                if (element == null)
                {
                    var available = layout.Elements.Select(e => e.Name)
                        .Where(name => !string.IsNullOrWhiteSpace(name)).Take(12).ToList();
                    var suffix = available.Count == 0 ? string.Empty : " Available elements: " + string.Join(", ", available);
                    throw new BridgeException(404, BridgeContract.Codes.ElementNotFound,
                                              "Element '" + elementName + "' does not exist in layout '"
                                              + layout.Name + "'." + suffix);
                }
                var warnings = new List<string>();
                var edited = LayoutEditEngine.Apply(layout, element, edit, warnings);
                var finalBounds = edited.GetBounds(true);
                string? currentText = null;
                if (edited is TextElement)
                {
                    currentText = (edited as GraphicElement)?.GetGraphic() is CIMTextGraphic textGraphic ? textGraphic.Text : null;
                }
                return new Dictionary<string, object?>
                {
                    ["layout"] = layout.Name,
                    ["element"] = edited.Name,
                    ["x_mm"] = finalBounds.XMin,
                    ["y_mm"] = finalBounds.YMin,
                    ["width_mm"] = finalBounds.Width,
                    ["height_mm"] = finalBounds.Height,
                    ["visible"] = edited.IsVisible,
                    ["text"] = currentText,
                    ["tweaked"] = true,
                };
            });
        }

        // -------------------------------------------------------------- layout/add_picture ----
        /// <summary>
        /// Insert a local PNG/JPG/BMP/TIFF (elevation profile, statistics inset) into a live layout,
        /// optionally behind a white card with a thin border.  Runs on the MCT; an existing element
        /// with the same name is replaced so agent retries stay idempotent.
        /// </summary>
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
            var borderRgb = BridgeBody.Rgb(body, "border_rgb", new[] { 90, 90, 90 });
            var borderWidth = BridgeBody.PositiveNumber(body, "border_width_pt", 0.8);
            var backgroundRgb = BridgeBody.Rgb(body, "background_rgb", new[] { 255, 255, 255 });
            return QueuedTask.Run<object>(() =>
            {
                var project = RequireProject();
                var item = project.GetItems<LayoutProjectItem>().FirstOrDefault(i => i.Name == layoutName);
                if (item == null)
                {
                    throw new BridgeException(404, BridgeContract.Codes.LayoutNotFound,
                                              "Layout '" + layoutName + "' does not exist");
                }
                var layout = item.GetLayout();
                if (layout == null)
                {
                    throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                              "Layout '" + layoutName + "' could not be opened");
                }
                try
                {
                    var existing = layout.FindElement(elementName);
                    if (existing != null)
                    {
                        layout.DeleteElement(existing);
                    }
                    var cardName = elementName + "_background";
                    var existingCard = layout.FindElement(cardName);
                    if (existingCard != null)
                    {
                        layout.DeleteElement(existingCard);
                    }
                    var envelope = EnvelopeBuilderEx.CreateEnvelope(rect[0], rect[1],
                                                                    rect[0] + rect[2], rect[1] + rect[3]);
                    if (hasCard)
                    {
                        // The card is slightly larger than the picture so its border stays visible.
                        const double cardPaddingMm = 1.5;
                        var cardEnvelope = EnvelopeBuilderEx.CreateEnvelope(
                            rect[0] - cardPaddingMm, rect[1] - cardPaddingMm,
                            rect[0] + rect[2] + cardPaddingMm, rect[1] + rect[3] + cardPaddingMm);
                        var cardSymbol = new CIMPolygonSymbol
                        {
                            SymbolLayers = new CIMSymbolLayer[]
                            {
                                new CIMSolidFill { Color = RgbColor(backgroundRgb), Enable = true },
                                new CIMSolidStroke { Color = RgbColor(borderRgb), Width = borderWidth, Enable = true },
                            },
                        };
                        ElementFactory.Instance.CreateGraphicElement(layout, cardEnvelope, cardSymbol, cardName);
                    }
                    ElementFactory.Instance.CreatePictureGraphicElement(layout, envelope, imagePath,
                                                                       elementName, false);
                }
                catch (BridgeException)
                {
                    throw;
                }
                catch (Exception ex)
                {
                    throw new BridgeException(500, BridgeContract.Codes.PictureFailed,
                                              "The layout picture could not be inserted: " + ex.Message);
                }
                return new Dictionary<string, object?>
                {
                    ["layout"] = layout.Name,
                    ["element"] = elementName,
                    ["image_path"] = imagePath,
                    ["rect"] = rect,
                    ["card"] = hasCard,
                    ["created"] = true,
                };
            });
        }

        private static bool HasProperty(JsonElement body, string key)
        {
            return body.ValueKind == JsonValueKind.Object && body.TryGetProperty(key, out var value)
                   && value.ValueKind != JsonValueKind.Null;
        }

        // ------------------------------------------------------------------ style helpers ----
        private static void ApplyLayerStyle(Layer layer, string styleKind, string? field, List<double>? breaks,
                                            List<string>? labels, List<int[]>? colors,
                                            List<BridgeBody.UniqueValueEntry>? uniqueValues, int[] outline,
                                            double outlineWidth, int[]? fillRgb, double fillAlpha,
                                            string? labelField, string labelFont, double labelSizePt,
                                            int[] labelColorRgb, string markerStyle, double sizePt,
                                            List<double>? dashPattern, List<double>? lineWidths,
                                            int[] hatchRgb, double hatchAngle, double hatchSeparationPt,
                                            double hatchWidthPt, double? stretchMin, double? stretchMax,
                                            string? stretchLabelLow, string? stretchLabelHigh,
                                            string? legendHeading, double transparency, string? resampling,
                                            string? blendMode)
        {
            if (styleKind is "polygon_outline" or "polygon_unique" or "polygon_graduated"
                or "polygon_hatch" or "point_symbol" or "line_symbol")
            {
                if (layer is not FeatureLayer)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              styleKind + " needs a feature layer");
                }
                if (layer.GetDefinition() is not CIMFeatureLayer definition)
                {
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "the layer has no feature layer definition");
                }
                if (styleKind == "polygon_outline")
                {
                    var fillColor = fillRgb != null
                        ? new CIMRGBColor { Values = new[] { (double)fillRgb[0], fillRgb[1], fillRgb[2], fillAlpha } }
                        : new CIMRGBColor { Values = new[] { 0.0, 0.0, 0.0, 0.0 } };
                    var symbol = BuildPolygonSymbol(fillColor, outline, outlineWidth);
                    definition.Renderer = new CIMSimpleRenderer { Symbol = symbol.MakeSymbolReference(), Label = layer.Name };
                }
                else if (styleKind == "polygon_unique")
                {
                    var uvClasses = new CIMUniqueValueClass[uniqueValues!.Count];
                    for (var i = 0; i < uvClasses.Length; i++)
                    {
                        var entry = uniqueValues[i];
                        var sym = BuildPolygonSymbol(RgbColor(entry.Rgb, fillAlpha), outline, outlineWidth);
                        uvClasses[i] = new CIMUniqueValueClass
                        {
                            Values = new[] { new CIMUniqueValue { FieldValues = new[] { entry.Code } } },
                            Label = entry.Label,
                            Symbol = sym.MakeSymbolReference(),
                            Visible = true,
                            Editable = true,
                        };
                    }
                    definition.Renderer = new CIMUniqueValueRenderer
                    {
                        Fields = new[] { field! },
                        UseDefaultSymbol = false,
                        Groups = new[] { new CIMUniqueValueGroup { Classes = uvClasses } },
                    };
                }
                else if (styleKind == "polygon_graduated")
                {
                    var cbClasses = new CIMClassBreak[colors!.Count];
                    for (var i = 0; i < cbClasses.Length; i++)
                    {
                        var sym = BuildPolygonSymbol(RgbColor(colors[i], fillAlpha), outline, outlineWidth);
                        cbClasses[i] = new CIMClassBreak
                        {
                            UpperBound = breaks![i + 1],
                            Label = labels![i],
                            Symbol = sym.MakeSymbolReference(),
                        };
                    }
                    definition.Renderer = new CIMClassBreaksRenderer
                    {
                        Field = field!,
                        ClassificationMethod = ClassificationMethod.Manual,
                        MinimumBreak = breaks![0],
                        ShowInAscendingOrder = true,
                        Breaks = cbClasses,
                    };
                }
                else if (styleKind == "polygon_hatch")
                {
                    var hatchFillColor = fillRgb != null
                        ? RgbColor(fillRgb, fillAlpha)
                        : new CIMRGBColor { Values = new[] { 0.0, 0.0, 0.0, 0.0 } };
                    var hatchSymbol = BuildHatchPolygonSymbol(hatchFillColor, hatchRgb, outline, outlineWidth,
                                                              hatchAngle, hatchSeparationPt, hatchWidthPt);
                    definition.Renderer = new CIMSimpleRenderer
                    {
                        Symbol = hatchSymbol.MakeSymbolReference(),
                        Label = layer.Name,
                    };
                }
                else if (styleKind == "point_symbol")
                {
                    if (!string.IsNullOrWhiteSpace(field) && uniqueValues != null)
                    {
                        var uvClasses = new CIMUniqueValueClass[uniqueValues.Count];
                        for (var i = 0; i < uvClasses.Length; i++)
                        {
                            var entry = uniqueValues[i];
                            var sym = BuildPointSymbol(markerStyle, entry.Rgb, outline, sizePt);
                            uvClasses[i] = new CIMUniqueValueClass
                            {
                                Values = new[] { new CIMUniqueValue { FieldValues = new[] { entry.Code } } },
                                Label = entry.Label,
                                Symbol = sym.MakeSymbolReference(),
                                Visible = true,
                                Editable = true,
                            };
                        }
                        definition.Renderer = new CIMUniqueValueRenderer
                        {
                            Fields = new[] { field! },
                            UseDefaultSymbol = false,
                            Groups = new[] { new CIMUniqueValueGroup { Classes = uvClasses } },
                        };
                    }
                    else
                    {
                        var sym = BuildPointSymbol(markerStyle, fillRgb ?? new[] { 200, 30, 30 }, outline, sizePt);
                        definition.Renderer = new CIMSimpleRenderer { Symbol = sym.MakeSymbolReference(), Label = layer.Name };
                    }
                }
                else if (styleKind == "line_symbol")
                {
                    if (!string.IsNullOrWhiteSpace(field) && breaks != null && colors != null)
                    {
                        var cbClasses = new CIMClassBreak[colors.Count];
                        for (var i = 0; i < cbClasses.Length; i++)
                        {
                            var w = lineWidths != null && i < lineWidths.Count ? lineWidths[i] : outlineWidth + i * 0.45;
                            var sym = BuildLineSymbol(colors[i], w, dashPattern);
                            cbClasses[i] = new CIMClassBreak
                            {
                                UpperBound = breaks[i + 1],
                                Label = labels![i],
                                Symbol = sym.MakeSymbolReference(),
                            };
                        }
                        definition.Renderer = new CIMClassBreaksRenderer
                        {
                            Field = field!,
                            ClassificationMethod = ClassificationMethod.Manual,
                            MinimumBreak = breaks[0],
                            ShowInAscendingOrder = true,
                            Breaks = cbClasses,
                        };
                    }
                    else
                    {
                        var sym = BuildLineSymbol(outline, outlineWidth, dashPattern);
                        definition.Renderer = new CIMSimpleRenderer { Symbol = sym.MakeSymbolReference(), Label = layer.Name };
                    }
                }
                definition.Transparency = transparency;
                if (blendMode != null)
                {
                    definition.BlendingMode = ParseBlendMode(blendMode);
                }
                if (!string.IsNullOrWhiteSpace(labelField))
                {
                    var featureType = styleKind switch
                    {
                        "point_symbol" => LabelFeatureType.Point,
                        "line_symbol" => LabelFeatureType.Line,
                        _ => LabelFeatureType.Polygon,
                    };
                    ApplyVectorLabels(definition, labelField!, labelFont, labelSizePt, featureType, labelColorRgb);
                }
                else
                {
                    // Re-styling without label_field must turn the previous run's labels off instead of
                    // leaving stale station / sample-point annotations on the map.
                    definition.LabelClasses = null;
                    definition.LabelVisibility = false;
                }
                layer.SetDefinition(definition);
                return;
            }
            if (layer is not RasterLayer)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          styleKind + " needs a raster layer");
            }
            if (layer.GetDefinition() is not CIMRasterLayer raster)
            {
                throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                          "the layer has no raster layer definition");
            }
            CIMRasterColorizer colorizer;
            if (styleKind == "raster_classify")
            {
                var classBreaks = new CIMRasterClassBreak[colors!.Count];
                for (var index = 0; index < classBreaks.Length; index++)
                {
                    classBreaks[index] = new CIMRasterClassBreak
                    {
                        UpperBound = breaks![index + 1],
                        Label = labels![index],
                        Color = RgbColor(colors[index]),
                    };
                }
                colorizer = new CIMRasterClassifyColorizer
                {
                    Field = "Value",
                    Heading = legendHeading ?? layer.Name,
                    ClassificationMethod = ClassificationMethod.Manual,
                    MinimumBreak = breaks![0],
                    ClassBreaks = classBreaks,
                    ShowInAscendingOrder = true,
                };
            }
            else if (styleKind == "raster_stretch")
            {
                var segments = new CIMColorRamp[colors!.Count - 1];
                for (var index = 0; index < segments.Length; index++)
                {
                    segments[index] = new CIMLinearContinuousColorRamp
                    {
                        FromColor = RgbColor(colors[index]),
                        ToColor = RgbColor(colors[index + 1]),
                    };
                }
                var stretch = new CIMRasterStretchColorizer
                {
                    Heading = legendHeading ?? layer.Name,
                    ColorRamp = new CIMMultipartColorRamp
                    {
                        ColorRamps = segments,
                        Weights = Enumerable.Repeat(1.0, segments.Length).ToArray(),
                    },
                    StretchType = stretchMin.HasValue || stretchMax.HasValue
                        ? RasterStretchType.Custom
                        : RasterStretchType.MinimumMaximum,
                    UseCustomStretchMinMax = stretchMin.HasValue || stretchMax.HasValue,
                    CustomStretchMin = stretchMin ?? 0.0,
                    CustomStretchMax = stretchMax ?? 0.0,
                    UseAdvancedLabeling = stretchLabelLow != null || stretchLabelHigh != null,
                };
                if (stretchLabelLow != null || stretchLabelHigh != null)
                {
                    var stretchClasses = new List<CIMRasterStretchClass>();
                    if (stretchLabelLow != null)
                    {
                        stretchClasses.Add(new CIMRasterStretchClass
                        {
                            Value = stretchMin ?? 0.0,
                            Label = stretchLabelLow,
                        });
                    }
                    if (stretchLabelHigh != null)
                    {
                        stretchClasses.Add(new CIMRasterStretchClass
                        {
                            Value = stretchMax ?? 0.0,
                            Label = stretchLabelHigh,
                        });
                    }
                    stretch.StretchClasses = stretchClasses.ToArray();
                }
                colorizer = stretch;
            }
            else
            {
                var classes = new CIMRasterUniqueValueClass[uniqueValues!.Count];
                for (var index = 0; index < classes.Length; index++)
                {
                    classes[index] = new CIMRasterUniqueValueClass
                    {
                        Values = new[] { uniqueValues[index].Code },
                        Label = uniqueValues[index].Label,
                        Color = RgbColor(uniqueValues[index].Rgb),
                        Visible = true,
                        Editable = true,
                    };
                }
                colorizer = new CIMRasterUniqueValueColorizer
                {
                    FieldName = "Value",
                    Groups = new[] { new CIMRasterUniqueValueGroup { Classes = classes } },
                };
            }
            if (resampling != null)
            {
                colorizer.ResamplingType = resampling switch
                {
                    "nearest" => RasterResamplingType.NearestNeighbor,
                    "cubic" => RasterResamplingType.CubicConvolution,
                    _ => RasterResamplingType.BilinearInterpolation,
                };
            }
            raster.Colorizer = colorizer;
            raster.Transparency = transparency;
            if (blendMode != null)
            {
                raster.BlendingMode = ParseBlendMode(blendMode);
            }
            layer.SetDefinition(raster);
        }

        private static BlendingMode ParseBlendMode(string mode)
        {
            return mode switch
            {
                "multiply" => BlendingMode.Multiply,
                "screen" => BlendingMode.Screen,
                "overlay" => BlendingMode.Overlay,
                "darken" => BlendingMode.Darken,
                "lighten" => BlendingMode.Lighten,
                _ => BlendingMode.None,
            };
        }

        private static CIMRGBColor RgbColor(int[] rgb, double alpha = 100.0)
        {
            return new CIMRGBColor { Values = new[] { (double)rgb[0], rgb[1], rgb[2], alpha } };
        }

        private static CIMPolygonSymbol BuildPolygonSymbol(CIMColor fillColor, int[] outline, double outlineWidth)
        {
            return new CIMPolygonSymbol
            {
                SymbolLayers = new CIMSymbolLayer[]
                {
                    new CIMSolidFill { Color = fillColor, Enable = true },
                    new CIMSolidStroke { Color = RgbColor(outline), Width = outlineWidth, Enable = true },
                },
            };
        }

        private static CIMPolygonSymbol BuildHatchPolygonSymbol(CIMColor fillColor, int[] hatchRgb, int[] outline,
                                                                double outlineWidth, double angleDeg,
                                                                double separationPt, double hatchWidthPt)
        {
            var hatchLine = new CIMLineSymbol
            {
                SymbolLayers = new CIMSymbolLayer[]
                {
                    new CIMSolidStroke { Color = RgbColor(hatchRgb), Width = hatchWidthPt, Enable = true },
                },
            };
            return new CIMPolygonSymbol
            {
                SymbolLayers = new CIMSymbolLayer[]
                {
                    new CIMSolidFill { Color = fillColor, Enable = true },
                    new CIMHatchFill
                    {
                        LineSymbol = hatchLine,
                        Rotation = angleDeg,
                        Separation = separationPt,
                        Enable = true,
                    },
                    new CIMSolidStroke { Color = RgbColor(outline), Width = outlineWidth, Enable = true },
                },
            };
        }

        private static CIMLineSymbol BuildLineSymbol(int[] rgb, double widthPt, List<double>? dashPattern)
        {
            var stroke = new CIMSolidStroke { Color = RgbColor(rgb), Width = widthPt, Enable = true };
            if (dashPattern is { Count: > 0 })
            {
                stroke.Effects = new CIMGeometricEffect[]
                {
                    new CIMGeometricEffectDashes { DashTemplate = dashPattern.ToArray() },
                };
            }
            return new CIMLineSymbol { SymbolLayers = new CIMSymbolLayer[] { stroke } };
        }

        private static CIMPointSymbol BuildPointSymbol(string markerStyle, int[] fillRgb, int[] outlineRgb, double sizePt)
        {
            if (markerStyle is "city_seat" or "double_circle")
            {
                // Double-ring symbol: white outer halo + dark ring + coloured inner dot.
                var outer = SymbolFactory.Instance.ConstructPointSymbol(RgbColor(new[] { 255, 255, 255 }), sizePt + 3.0, SimpleMarkerStyle.Circle);
                var ring = SymbolFactory.Instance.ConstructPointSymbol(RgbColor(outlineRgb), sizePt + 1.8, SimpleMarkerStyle.Circle);
                var inner = SymbolFactory.Instance.ConstructPointSymbol(RgbColor(fillRgb), Math.Max(2.5, sizePt * 0.55), SimpleMarkerStyle.Circle);
                var layers = new List<CIMSymbolLayer>();
                if (outer.SymbolLayers != null) layers.AddRange(outer.SymbolLayers);
                if (ring.SymbolLayers != null) layers.AddRange(ring.SymbolLayers);
                if (inner.SymbolLayers != null) layers.AddRange(inner.SymbolLayers);
                return new CIMPointSymbol { SymbolLayers = layers.ToArray() };
            }
            var simpleStyle = markerStyle switch
            {
                "square" => SimpleMarkerStyle.Square,
                "triangle" => SimpleMarkerStyle.Triangle,
                "diamond" => SimpleMarkerStyle.Diamond,
                "star" => SimpleMarkerStyle.Star,
                "cross" => SimpleMarkerStyle.X,
                "plus" => SimpleMarkerStyle.Cross,
                _ => SimpleMarkerStyle.Circle,
            };
            return SymbolFactory.Instance.ConstructPointSymbol(RgbColor(fillRgb), sizePt, simpleStyle);
        }

        private static void ApplyVectorLabels(CIMFeatureLayer definition, string labelField, string labelFont,
                                              double labelSizePt, LabelFeatureType featureType, int[] labelColorRgb)
        {
            var escaped = labelField.Replace("\\", "\\\\").Replace("\"", "\\\"");
            var haloSymbol = new CIMPolygonSymbol
            {
                SymbolLayers = new CIMSymbolLayer[]
                {
                    new CIMSolidFill { Color = new CIMRGBColor { Values = new[] { 255.0, 255.0, 255.0, 92.0 } }, Enable = true },
                },
            };
            var textSymbol = SymbolFactory.Instance.ConstructTextSymbol(
                RgbColor(labelColorRgb), labelSizePt, labelFont, "Regular");
            textSymbol.HaloSize = 0.9;
            textSymbol.HaloSymbol = haloSymbol;
            var standard = new CIMStandardLabelPlacementProperties { FeatureType = featureType };
            if (featureType == LabelFeatureType.Polygon)
            {
                standard.PolygonPlacementMethod = StandardPolygonPlacementMethod.AlwaysHorizontal;
            }
            var maplex = new CIMMaplexLabelPlacementProperties { FeatureType = featureType };
            if (featureType == LabelFeatureType.Polygon)
            {
                maplex.PolygonPlacementMethod = MaplexPolygonPlacementMethod.HorizontalInPolygon;
            }
            else if (featureType == LabelFeatureType.Line)
            {
                // Rivers follow the channel: curved, aligned to the line direction.
                maplex.LinePlacementMethod = MaplexLinePlacementMethod.CenteredCurvedOnLine;
                maplex.AlignLabelToLineDirection = true;
            }
            var labelClass = new CIMLabelClass
            {
                Name = "Default",
                Visibility = true,
                ExpressionEngine = LabelExpressionEngine.Arcade,
                Expression = "$feature[\"" + escaped + "\"]",
                TextSymbol = textSymbol.MakeSymbolReference(),
                StandardLabelPlacementProperties = standard,
                MaplexLabelPlacementProperties = maplex,
            };
            definition.LabelClasses = new[] { labelClass };
            definition.LabelVisibility = true;
        }

        private static List<string> DefaultLabels(List<double> breaks)
        {
            var labels = new List<string>();
            for (var index = 0; index + 1 < breaks.Count; index++)
            {
                labels.Add(FormatBreak(breaks[index]) + "\u2013" + FormatBreak(breaks[index + 1]));
            }
            return labels;
        }

        private static string FormatBreak(double value)
        {
            return Math.Abs(value) < 1e15 && value == Math.Floor(value)
                ? ((long)value).ToString(CultureInfo.InvariantCulture)
                : value.ToString("0.###", CultureInfo.InvariantCulture);
        }

        private static Map RequireMap(Project project, string mapName)
        {
            var item = project.GetItems<MapProjectItem>().FirstOrDefault(i => i.Name == mapName);
            if (item == null)
            {
                throw new BridgeException(404, BridgeContract.Codes.MapNotFound,
                                          "Map '" + mapName + "' does not exist");
            }
            var map = item.GetMap();
            if (map == null)
            {
                throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                          "Map '" + mapName + "' could not be opened");
            }
            return map;
        }

        private static string ParameterText(string key, JsonElement value)
        {
            switch (value.ValueKind)
            {
                case JsonValueKind.String:
                    return value.GetString() ?? string.Empty;
                case JsonValueKind.Number:
                    return value.GetDouble().ToString("R", CultureInfo.InvariantCulture);
                case JsonValueKind.True:
                    return "true";
                case JsonValueKind.False:
                    return "false";
                default:
                    throw new BridgeException(400, BridgeContract.Codes.InvalidRequest,
                                              "params." + key + " must be a string, number or boolean");
            }
        }

        // ------------------------------------------------------------------------------ helpers ----
        private static Project RequireProject()
        {
            var project = Project.Current;
            if (project == null)
            {
                throw new BridgeException(409, BridgeContract.Codes.NoOpenProject,
                                          "ArcGIS Pro is running but no project is open");
            }
            return project;
        }

        private static string? ProjectPath(Project? project)
        {
            var path = project?.Path;
            return string.IsNullOrEmpty(path) ? null : path;
        }

        /// <summary>Open an existing .aprx.  Only ever called from the Pro UI thread.</summary>
        private static async Task<Project> OpenProjectAtAsync(string aprxPath)
        {
            var openedProject = await Project.OpenAsync(aprxPath);
            if (openedProject == null)
            {
                throw new InvalidOperationException("Pro could not open " + aprxPath);
            }
            return openedProject;
        }

        /// <summary>Create a project at <paramref name="aprxPath"/> (or Pro's default).  UI thread only.</summary>
        private static async Task<Project> CreateProjectAtAsync(string? aprxPath)
        {
            var settings = new CreateProjectSettings();
            if (!string.IsNullOrWhiteSpace(aprxPath))
            {
                settings.Name = Path.GetFileNameWithoutExtension(aprxPath);
                var folder = Path.GetDirectoryName(aprxPath);
                if (!string.IsNullOrEmpty(folder))
                {
                    settings.LocationPath = folder;
                    settings.CreateNewProjectFolder = false;
                }
            }
            var createdProject = await Project.CreateAsync(settings);
            if (createdProject == null)
            {
                throw new InvalidOperationException("Pro declined to create the project " + aprxPath);
            }
            return createdProject;
        }

        /// <summary>True when the open project already points at <paramref name="targetPath"/>.</summary>
        private static bool IsCurrentProject(Project? project, string targetPath)
        {
            if (project == null)
            {
                return false;
            }
            var current = project.URI?.ToString();          // file URI or path, depending on the Pro build
            return string.Equals(NormalizeProjectPath(current), NormalizeProjectPath(targetPath),
                                 StringComparison.OrdinalIgnoreCase);
        }

        private static string NormalizeProjectPath(string? value)
        {
            if (string.IsNullOrWhiteSpace(value))
            {
                return string.Empty;
            }
            var text = value!.Trim();
            if (Uri.TryCreate(text, UriKind.Absolute, out var uri) && uri.IsFile)
            {
                text = uri.LocalPath;
            }
            try
            {
                return Path.GetFullPath(text);
            }
            catch (Exception)
            {
                return text;
            }
        }

        /// <summary>
        /// Delete every element of a layout when <c>clear_existing</c> is enabled.  Runs on the MCT
        /// inside QueuedTask.Run, before the new elements are created, and returns the removed count
        /// for the response's <c>cleared_elements</c>.
        /// </summary>
        private static int ClearLayoutElements(Layout layout, bool clearExisting)
        {
            if (!clearExisting)
            {
                return 0;
            }
            var existing = layout.Elements.ToList();
            if (existing.Count == 0)
            {
                return 0;
            }
            try
            {
                layout.DeleteElements(existing);
            }
            catch (Exception ex)
            {
                throw new BridgeException(500, BridgeContract.Codes.LayoutAssembleFailed,
                                          "Existing layout elements could not be cleared: " + ex.Message);
            }
            return existing.Count;
        }

        private static List<string> ItemNames<T>(Project project) where T : ArcGIS.Desktop.Core.Item
        {
            return project.GetItems<T>().Select(item => item.Name).ToList();
        }

        private static Dictionary<string, object?> DescribeLayer(Layer layer)
        {
            return new Dictionary<string, object?>
            {
                ["name"] = layer.Name,
                ["data_path"] = layer.URI,
                ["visible"] = layer.IsVisible,
            };
        }

        /// <summary>
        /// Runs <paramref name="action"/> on the Pro UI thread and completes with its result.
        /// <c>Project.OpenAsync</c> / <c>Project.CreateAsync</c> belong on the UI thread: called from
        /// inside <c>QueuedTask.Run</c> they can deadlock or raise <c>CalledOnWrongThreadException</c>.
        /// </summary>
        private static Task<object> OnUiThreadAsync(Func<Task<object>> action)
        {
            var application = ProApp.Current;
            if (application == null)
            {
                throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                          "The ArcGIS Pro UI thread is not available");
            }
            return application.Dispatcher.InvokeAsync(action).Task.Unwrap();
        }

        /// <summary>
        /// Runs a UI-only action (creating a map or layout pane, for instance) on the Pro WPF UI thread.
        /// Calling <c>ProApp.Panes.CreateMapPaneAsync</c> from the Main CIM Thread makes Pro log
        /// "Needs to run on the GUI thread"; dispatching through the Dispatcher removes that warning.
        /// </summary>
        private static async Task OnUiThreadAsync(Func<Task> action)
        {
            var application = ProApp.Current;
            if (application == null)
            {
                throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                          "The ArcGIS Pro UI thread is not available");
            }
            await application.Dispatcher.InvokeAsync(action).Task.Unwrap();
        }

        private static Task<T> OnUiThreadFuncAsync<T>(Func<T> func)
        {
            var application = ProApp.Current;
            if (application == null)
            {
                throw new BridgeException(500, BridgeContract.Codes.InternalError,
                                          "The ArcGIS Pro UI thread is not available");
            }
            return application.Dispatcher.InvokeAsync(func).Task;
        }

        /// <summary>
        /// URI of a layer data source.  http, https and file URIs are used as given.  Anything else is a
        /// path (<c>C:\data\a.shp</c> or relative such as <c>.\data\a.shp</c>) and is made absolute
        /// first, because <c>new Uri()</c> rejects relative paths.
        /// </summary>
        internal static Uri DataUri(string dataPath)
        {
            if (Uri.TryCreate(dataPath, UriKind.Absolute, out var absolute))
            {
                if (absolute.Scheme == Uri.UriSchemeHttp || absolute.Scheme == Uri.UriSchemeHttps)
                {
                    return absolute;
                }
                if (absolute.Scheme == Uri.UriSchemeFile)
                {
                    // Normalize forward slashes (e.g. "D:/data/a.tif") to Windows backslashes so
                    // ArcGIS Pro LayerFactory.CreateLayer recognizes local raster/vector paths.
                    return new Uri(Path.GetFullPath(absolute.LocalPath));
                }
            }
            return new Uri(Path.GetFullPath(dataPath));
        }

        /// <summary>Caption of the active pane, read on the UI thread with a short timeout.</summary>
        private static string? ActiveViewCaption()
        {
            try
            {
                var application = ProApp.Current;
                if (application == null)
                {
                    return null;
                }
                var operation = application.Dispatcher.InvokeAsync(new Func<string?>(() => ProApp.Panes.ActivePane?.Caption));
                return operation.Task.Wait(PaneTimeout) ? operation.Task.Result : null;
            }
            catch (Exception ex)
            {
                BridgeLog.Error("active view could not be read", ex);
                return null;
            }
        }

        /// <summary>File version of the running ArcGISPro.exe (the add-in host), e.g. 3.7.0.1901.</summary>
        internal static string ProVersion
        {
            get
            {
                if (_proVersion != null)
                {
                    return _proVersion;
                }
                var version = "unknown";
                try
                {
                    var host = Process.GetCurrentProcess().MainModule;
                    var fileVersion = host?.FileVersionInfo.ProductVersion;
                    if (!string.IsNullOrWhiteSpace(fileVersion))
                    {
                        version = fileVersion.Trim();
                    }
                    else
                    {
                        var entryVersion = Assembly.GetEntryAssembly()?.GetName().Version;
                        if (entryVersion != null && entryVersion.Major > 0)
                        {
                            version = entryVersion.ToString(3);
                        }
                    }
                }
                catch (Exception ex)
                {
                    BridgeLog.Error("Pro version could not be read", ex);
                }
                _proVersion = version;
                return version;
            }
        }
    }
}
